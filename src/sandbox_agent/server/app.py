"""HTTP 层：给前端用的 REST + SSE 接口。

为什么是 SSE 而不是 WebSocket：这里只有"服务端单向推事件"，
SSE 走普通 HTTP、能穿透大多数代理、前端用 fetch 流解析即可，运维成本最低。
"""

from __future__ import annotations

import argparse
import ast
import json
import logging
import os
import queue
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from fastapi import FastAPI, File, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.callbacks import BaseCallbackHandler
from pydantic import BaseModel, Field

from ..audit import audit_event
from ..config import Settings, load_settings
from ..ingest import ALLOWED_SUFFIXES, UploadRejected, safe_name
from ..logging_setup import setup_logging
from ..paths import (
    data_root,
    legacy_flat_session_dirs,
)
from ..runner import execute_turn
from ..sandbox.pool import LeasePool, WaitInfo
from ..sandbox.runtime import artifact_kind
from .auth import (
    AUTH_COOKIE,
    PUBLIC_PATHS,
    USERNAME_RE,
    LoginThrottle,
    dummy_hash,
    hash_password,
    issue_token,
    load_or_create_secret,
    make_user_store,
    read_token,
    verify_password,
)
from .history import make_history_store
from .instances import (
    CONTAINER_FILTER_LABEL,
    CleanupReport,
    InstanceRegistry,
    ReconcileState,
    reconcile_containers,
)
from .manager import SessionCapacityError, SessionManager, WebSession
from .metrics import CONTENT_TYPE as METRICS_CONTENT_TYPE
from .metrics import render_prometheus
from .migrate import migrate_flat_sessions

logger = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]
WEB_DIST = ROOT / "web" / "dist"


class MessageIn(BaseModel):
    content: str = Field(min_length=1, max_length=8000)


class RegisterIn(BaseModel):
    # 用户名与 auth.USERNAME_RE 同源：要进 cookie 载荷与 PG 主键，收紧字符集
    username: str = Field(min_length=2, max_length=32, pattern=USERNAME_RE.pattern)
    password: str = Field(min_length=8, max_length=128)


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class ToolStream(BaseCallbackHandler):
    """把工具调用转成 SSE 事件；不打印、不阻塞。

    事件带上 ``id``（LangGraph 的 run_id）：模型可能并行调用多个工具，
    只靠"最后一个运行中的步骤"匹配会串位。

    只推**模型直接调用**的工具。``ch_*`` 内部还会调 MCP 原生工具
    （``execute_sql`` / ``search_objects``），LangChain 的回调会沿父子 run 冒泡：
    不拦住的话，前端每条 ``ch_*`` 后面都会多挂一张卡片，标题是工具名、内容是
    网关原始 JSON（还因为不含"成功"被判成红色失败），既重复又撑爆布局。
    """

    def __init__(self, emit: Any) -> None:
        self._emit = emit
        # 记录 run 树：父 run 在 _tool_runs 里说明这是工具内部发起的子调用
        self._tool_runs: set[str] = set()
        self._visible: set[str] = set()

    def _nested(self, kwargs: dict[str, Any]) -> bool:
        parent = kwargs.get("parent_run_id")
        return parent is not None and str(parent) in self._tool_runs

    def on_tool_start(self, serialized: dict[str, Any], input_str: Any, **kwargs: Any) -> None:
        name = (serialized or {}).get("name", "tool")
        run_id = str(kwargs.get("run_id") or name)
        self._tool_runs.add(run_id)
        if self._nested(kwargs):
            return
        self._visible.add(run_id)
        # LangChain 的 input_str 是 Python repr（单引号），kwargs["inputs"] 才是干净的 dict
        args = _parse_tool_args(kwargs.get("inputs") or input_str)
        payload: dict[str, Any] = {"id": run_id, "name": name}
        if name == "run_python":
            payload["code"] = str(args.get("code") or "")[:12000]
            payload["purpose"] = str(args.get("purpose") or "")[:200]
        elif name.startswith("ch_"):
            # SQL 要可见，否则用户只看到"成功 · 返回 1 行"，不知道查了什么
            payload["sql"] = str(args.get("sql") or "")[:4000]
            payload["purpose"] = str(args.get("purpose") or "")[:200]
            if args.get("database"):
                payload["target"] = str(args.get("database"))[:120]
            if args.get("name"):
                payload["target"] = str(args.get("name"))[:120]
        elif name == "run_skill_script":
            # 用户要看懂"跑了哪个技能的哪个脚本"，否则只看到工具名等于看了个寂寞
            payload["target"] = f"{args.get('skill') or '?'}/{args.get('script') or '?'}"[:200]
            payload["purpose"] = str(args.get("args") or "")[:200]
        elif name == "read_file":
            payload["target"] = str(args.get("file_path") or "")[:200]
        elif args.get("filename"):
            payload["target"] = str(args.get("filename"))[:200]
        logger.info("调用工具 %s%s", name, f" · {payload.get('purpose')}" if payload.get("purpose") else "")
        self._emit("tool_start", payload)

    def on_tool_end(self, output: Any, **kwargs: Any) -> None:
        run_id = str(kwargs.get("run_id") or "")
        self._tool_runs.discard(run_id)
        if run_id not in self._visible:
            return
        self._visible.discard(run_id)
        text = getattr(output, "content", output)
        text = str(text or "").strip()
        summary = text.splitlines()[0] if text else "（无返回）"
        logger.info("工具返回 · %s", summary[:100])
        self._emit(
            "tool_end",
            {
                "id": str(kwargs.get("run_id") or ""),
                "summary": summary[:180],
                # 完整输出要给到前端：只发首行的话，用户看不到表格，也回溯不了
                # 上一次查询返回了什么。12000 覆盖 run_python 的 8000 字符上限，
                # 避免前端看到的比模型看到的还少。
                "output": text[:12000],
                "ok": "成功" in summary,
            },
        )


def _parse_tool_args(raw: Any) -> dict[str, Any]:
    """兼容三种形态：dict、JSON 字符串、Python repr 字符串。"""
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        parsed: Any = json.loads(raw)
    except json.JSONDecodeError:
        try:
            parsed = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            return {}
    return parsed if isinstance(parsed, dict) else {}


class TokenStream(BaseCallbackHandler):
    """模型流式输出：答案逐 token 推，工具参数按"当前已生成的代码"整段推。

    工具参数是**不完整 JSON**（`{"code": "import pandas`），直接发原文前端没法看，
    所以这里边累积边把 ``code`` 字段解码出一个前缀；每次发完整前缀（幂等 set），
    避免前后端做增量拼接时错位。
    """

    def __init__(self, emit: Any) -> None:
        self._emit = emit
        self._buffers: dict[int, str] = {}

    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], **kwargs: Any) -> None:
        """每次模型调用都重置缓冲：工具调用的 index 每次从 0 重新编号。

        不重置的话，上一次调用被截断留下的半截工具参数会拼到下一次的 code 预览上
        （自动续写触发时必然发生），前端会看到一段缝合怪代码。
        """
        self._buffers.clear()

    def on_llm_new_token(self, token: str, **kwargs: Any) -> None:
        if token:
            self._emit("token", {"text": token})

        # 回调给的是 ChatGenerationChunk，tool_call_chunks / reasoning 都在它的 .message 上
        generation = kwargs.get("chunk")
        message = getattr(generation, "message", generation)

        # 思考内容：模型子类把网关的 delta.reasoning 提升到了 additional_kwargs（见 agent.py）。
        # 只发事件、不进正文——正文仍以 token/message 事件为准，避免思考混进交付内容
        reasoning = (getattr(message, "additional_kwargs", None) or {}).get("reasoning_content")
        if reasoning:
            self._emit("reasoning", {"text": reasoning})

        for piece in getattr(message, "tool_call_chunks", None) or []:
            index = int(piece.get("index") or 0)
            fragment = piece.get("args") or ""
            if not fragment:
                continue
            buffer = self._buffers.get(index, "") + fragment
            self._buffers[index] = buffer
            code = decode_partial_json_field(buffer, "code")
            if code:
                self._emit("code", {"index": index, "code": code[:12000]})


def decode_partial_json_field(raw: str, key: str) -> str:
    """从不完整的 JSON 文本里，尽力解码出某个字符串字段的当前值。"""
    marker = raw.find(f'"{key}"')
    if marker < 0:
        return ""
    colon = raw.find(":", marker + len(key) + 2)
    if colon < 0:
        return ""
    pos = colon + 1
    while pos < len(raw) and raw[pos] in " \t\r\n":
        pos += 1
    if pos >= len(raw) or raw[pos] != '"':
        return ""
    pos += 1

    out: list[str] = []
    escaped = False
    while pos < len(raw):
        char = raw[pos]
        if escaped:
            escaped = False
            if char == "n":
                out.append("\n")
            elif char == "t":
                out.append("\t")
            elif char == "r":
                out.append("\r")
            elif char == "u":
                hex4 = raw[pos + 1 : pos + 5]
                if len(hex4) < 4:
                    break
                try:
                    out.append(chr(int(hex4, 16)))
                except ValueError:
                    break
                pos += 4
            elif char in '"\\/':
                out.append(char)
            else:
                out.append(char)
        elif char == "\\":
            escaped = True
        elif char == '"':
            break
        else:
            out.append(char)
        pos += 1
    return "".join(out)


def create_app(
    settings: Settings | None = None,
    agent_factory: Any | None = None,
    pool: LeasePool | None = None,
    backend: Any | None = None,
    instance_id: str | None = None,
    reconcile_state: ReconcileState | None = None,
    shutdown_hooks: Sequence[Callable[[], None]] | None = None,
) -> FastAPI:
    """``agent_factory`` / ``pool`` / ``backend`` 用于测试注入；生产走默认实现。

    ``backend`` 是 ``PgBackend``（连接池 + checkpointer）。启用 PostgreSQL 时在这里构造：
    checkpointer 必须传给 ``SessionManager`` 才能让每个会话共用一份历史，
    建表失败要当场抛（配置/权限问题不该拖到第一个请求才 500）。
    """
    settings = settings or load_settings()
    settings.ensure_dirs()
    if backend is None and settings.pg_enabled:
        from .history.pg import build_pg_backend

        backend = build_pg_backend(settings)
    # 实例 id 同时用于容器标签（幽灵容器对账）与 workspace/.instances 心跳文件；
    # 由 main() 与 InstanceRegistry 共享同一个值（ADR-029）
    lease_pool = (
        pool
        if pool is not None
        else (LeasePool(settings, instance_id=instance_id) if settings.pool_enabled else None)
    )
    tracer_factory: Any | None = None
    if backend is not None and settings.trace_backend in {"pg", "both"}:
        from ..trace import FanoutTracer, Tracer
        from .history.pg_trace import PgTracer

        def tracer_factory(session_id: str, directory: Path) -> Any:
            pg_sink = PgTracer(backend.pool, session_id)
            if settings.trace_backend == "pg":
                return pg_sink
            # 迁移期双写：两边条数对得上再切 pg（trace_backend 是唯一允许 both 的字段）
            return FanoutTracer(Tracer(directory / "trace.jsonl", session_id), pg_sink)

    manager = SessionManager(
        settings,
        agent_factory=agent_factory,
        pool=lease_pool,
        store_=make_history_store(settings, pool=getattr(backend, "pool", None)),
        checkpointer=getattr(backend, "checkpointer", None),
        tracer_factory=tracer_factory,
    )
    # 账号存储与历史存储同一套双后端约定；PG 启用时复用同一个连接池
    user_store = make_user_store(settings, pool=getattr(backend, "pool", None))
    # 登录关闭时不碰 secret 文件、也不包 middleware：单用户/CI 路径零变化。
    # 开启时 secret 缺失会自动生成并固化到 workspace/.auth_secret（重启不掉登录态）
    auth_secret = load_or_create_secret(settings) if settings.auth_enabled else b""
    login_throttle = LoginThrottle(
        max_failures=settings.login_max_failures,
        window_s=float(settings.login_window_s),
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> Iterator[None]:
        # 预热放后台：Docker 没起来也不能卡住 HTTP 启动
        if lease_pool is not None:
            threading.Thread(target=lease_pool.start, name="pool-start", daemon=True).start()
        yield
        # 顺序：先停在飞的轮次与会话（persist 要用池），再关池，最后关容器池。
        # 反过来会让 finally 里的 persist 撞上 PoolClosed，而它的 except 会吞成一条 warning
        manager.close_all()
        if backend is not None:
            backend.close()
        if lease_pool is not None:
            lease_pool.close()
        # 多 worker 部署时每个进程都要注销自己的心跳（ADR-035）；失败只记日志，不影响退出
        for hook in shutdown_hooks or ():
            try:
                hook()
            except Exception:  # noqa: BLE001
                logger.warning("关停钩子执行失败", exc_info=True)

    app = FastAPI(
        title="sandbox-agent",
        version="0.1.0",
        lifespan=lifespan,
        docs_url="/api/docs",
        openapi_url="/api/openapi.json",
    )
    # 对账累计结果：main() 的启动对账与心跳线程都会写，/api/metrics 读（ADR-031）
    reconcile_state = reconcile_state or ReconcileState()
    app.state.reconcile_state = reconcile_state

    if settings.auth_enabled:

        @app.middleware("http")
        async def require_login(request: Request, call_next: Any) -> Any:
            """登录门禁：/api/* 需要有效 cookie；SPA 外壳与白名单路径放行。

            非 /api/* 必须公开——否则未登录用户连登录页所在的 index.html 都加载不出来。
            """
            path = request.url.path
            if path in PUBLIC_PATHS or not path.startswith("/api/"):
                return await call_next(request)
            user = read_token(request.cookies.get(AUTH_COOKIE), auth_secret)
            if user is None:
                return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
            request.state.user = user
            return await call_next(request)

    def current_user(request: Request) -> str | None:
        """登录未启用时恒为 None（middleware 不注册，request.state 上没有 user）。"""
        return getattr(request.state, "user", None)

    def ensure_owner(request: Request, session_id: str) -> None:
        """auth 开启时校验会话归属；别人的会话按不存在处理，不泄露存在性（ADR-024）。"""
        user = current_user(request)
        if user is None:
            return
        owner = manager.owner_of(session_id)
        if owner is not None and owner != user:
            raise HTTPException(404, "会话不存在或已过期")

    def resolve(session_id: str) -> WebSession:
        try:
            return manager.get(session_id)
        except KeyError as exc:
            raise HTTPException(404, "会话不存在或已过期") from exc

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        """探针端点：只回存活状态。

        2026-11 之前这里回模型名、端点、has_key、会话数与池指标——等于把部署
        细节公开给任何能访问端口的人。细节挪到 /api/health/detail（登录开启时
        需要有效 cookie），见 ADR-029。
        """
        return {"status": "ok"}

    @app.get("/api/health/detail")
    def health_detail() -> dict[str, Any]:
        """运维/调试用的完整状态；登录开启时 middleware 会要求 cookie。"""
        return {
            "status": "ok",
            "model": settings.model,
            "base_url": settings.model_base_url,
            "has_key": settings.resolve_api_key() is not None,
            "sessions": manager.count,
            "max_sessions": settings.max_sessions,
            "max_sessions_per_user": settings.max_sessions_per_user,
            "running_turns": manager.running_turns(),
            "pool": manager.pool_stats(),
            "pool_counters": manager.pool_metrics(),
            "reconcile": reconcile_state.snapshot(),
            "workers": settings.workers,
        }

    @app.get("/api/metrics")
    def metrics() -> Response:
        """Prometheus 文本格式指标；登录开启时 middleware 会要求 cookie（ADR-030）。"""
        body = render_prometheus(
            pool_stats=manager.pool_stats(),
            pool_metrics=manager.pool_metrics(),
            sessions=manager.count,
            max_sessions=settings.max_sessions,
            max_sessions_per_user=settings.max_sessions_per_user,
            turns=manager.running_turns(),
            reconcile=reconcile_state.snapshot(),
            workers=settings.workers,
        )
        return Response(content=body, media_type=METRICS_CONTENT_TYPE)

    # ------------------------------------------------------------------ 登录
    @app.get("/api/auth/me")
    def auth_me(request: Request) -> dict[str, Any]:
        """前端启动时先问这个：禁用 → 直接进主界面；启用且未登录 → 渲染登录页。"""
        if not settings.auth_enabled:
            return {"enabled": False, "username": None, "register_open": False}
        return {
            "enabled": True,
            "username": read_token(request.cookies.get(AUTH_COOKIE), auth_secret),
            "register_open": settings.auth_allow_registration,
        }

    @app.post("/api/auth/register")
    def auth_register(payload: RegisterIn) -> dict[str, Any]:
        if not settings.auth_enabled:
            raise HTTPException(400, "登录未启用")
        if not settings.auth_allow_registration:
            raise HTTPException(403, "注册已关闭，请联系管理员")
        if not user_store.create(payload.username, hash_password(payload.password)):
            raise HTTPException(409, "用户名已被占用")
        logger.info("新用户注册：%s", payload.username)
        return {"ok": True, "username": payload.username}

    @app.post("/api/auth/login")
    def auth_login(payload: LoginIn, response: Response, request: Request) -> dict[str, str]:
        if not settings.auth_enabled:
            raise HTTPException(400, "登录未启用")
        # 按 用户名+客户端IP 记失败：只认 TCP 对端地址，不信 X-Forwarded-For
        # （否则攻击者伪造头就能绕过退避）；反代场景的全局限速交给网关
        client_host = request.client.host if request.client is not None else "unknown"
        throttle_key = f"{payload.username}|{client_host}"
        retry_after = login_throttle.retry_after(throttle_key)
        if retry_after is not None:
            logger.warning("登录退避中：%s（客户端 %s）", payload.username, client_host)
            raise HTTPException(
                429,
                "登录失败次数过多，请稍后再试",
                headers={"Retry-After": str(int(retry_after))},
            )
        stored = user_store.get_hash(payload.username)
        if stored is None:
            # 不存在的用户名也跑一次等价哈希：否则响应耗时会泄露"这个名字存在吗"
            verify_password(payload.password, dummy_hash())
            login_throttle.record_failure(throttle_key)
            raise HTTPException(401, "用户名或密码错误")
        if not verify_password(payload.password, stored):
            login_throttle.record_failure(throttle_key)
            raise HTTPException(401, "用户名或密码错误")
        login_throttle.reset(throttle_key)
        ttl = settings.auth_token_ttl_hours * 3600
        response.set_cookie(
            AUTH_COOKIE,
            issue_token(payload.username, auth_secret, ttl),
            max_age=ttl,
            httponly=True,
            # 同源 SPA + Lax：跨站 POST 不带 cookie，等价于免费的 CSRF 防护
            samesite="lax",
            secure=settings.auth_cookie_secure,
            path="/",
        )
        logger.info("用户登录：%s", payload.username)
        return {"username": payload.username}

    @app.post("/api/auth/logout")
    def auth_logout(response: Response) -> dict[str, bool]:
        # 幂等：本来就没登录时也返回 ok，前端登出流程不用分支
        response.delete_cookie(AUTH_COOKIE, path="/")
        return {"ok": True}

    @app.post("/api/sessions")
    def create_session(request: Request) -> dict[str, Any]:
        if settings.resolve_api_key() is None:
            raise HTTPException(400, "未配置模型 API Key，请检查 .env")
        try:
            web_session = manager.create(owner=current_user(request))
        except SessionCapacityError as exc:
            raise HTTPException(429, str(exc)) from exc
        return _session_info(web_session)

    def _session_info(web_session: WebSession) -> dict[str, Any]:
        return {
            "id": web_session.id,
            "model": settings.model,
            "image": settings.image,
            "timeout_s": settings.cell_timeout_s,
            "queue_timeout_s": settings.pool_acquire_timeout_s,
        }
    @app.get("/api/sessions")
    def list_sessions(request: Request) -> dict[str, Any]:
        """左侧栏的会话列表：落盘的 + 正在内存里的，按最近活动倒序（登录后按归属过滤）。"""
        return {"sessions": manager.list_sessions(owner=current_user(request))}

    @app.post("/api/sessions/{session_id}/open")
    def open_session(session_id: str, request: Request) -> dict[str, Any]:
        """打开历史会话：已在内存直接用，否则按 workspace 目录重建（含历史与文件）。"""
        ensure_owner(request, session_id)
        if settings.resolve_api_key() is None:
            raise HTTPException(400, "未配置模型 API Key，请检查 .env")
        try:
            web_session = manager.open_existing(session_id)
        except KeyError as exc:
            raise HTTPException(404, "会话不存在或已被删除") from exc
        except SessionCapacityError as exc:
            raise HTTPException(429, str(exc)) from exc
        return _session_info(web_session)

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str, request: Request) -> dict[str, Any]:
        """删除会话：先删存储与 thread，再删目录（产物与轨迹一起没）。"""
        ensure_owner(request, session_id)
        try:
            web_session = manager.get(session_id)
        except KeyError:
            web_session = None
        if web_session is not None and not web_session.lock.acquire(blocking=False):
            raise HTTPException(409, "这一轮还没跑完，稍后再删")
        if web_session is not None:
            web_session.lock.release()
        existed, files = manager.delete(session_id)
        if not existed:
            # 存储里没有就到此为止，不回删同名目录：PG 迁移期 workspace/ 里可能留着
            # 老会话目录，靠"猜一个 id 发 DELETE"就能删掉它们（与归属校验的 404 语义一致）
            raise HTTPException(404, "会话不存在")
        # 会话目录可能在旧平铺位置，也可能在用户桶里；同名 id 只有一个真实目录，
        # 两处都清掉，避免留下能"点开就 404"的空壳（ADR-032）
        candidates = [settings.workspace_dir / session_id]
        candidates += [entry / session_id for entry in settings.workspace_dir.iterdir() if entry.is_dir()]
        for directory in candidates:
            if directory.is_dir():
                # 先 DB 后文件：文件删不掉只会留垃圾，反过来会留下指向不存在目录的会话行
                shutil.rmtree(directory, ignore_errors=True)
        return {"ok": True, "files": [{"name": name, "sha256": digest} for name, digest in files]}

    @app.get("/api/sessions/{session_id}/transcript")
    def get_transcript(session_id: str, request: Request) -> dict[str, Any]:
        """把历史渲染成"问答 + 工具步骤"，用于切换会话时回看。"""
        ensure_owner(request, session_id)
        record = manager.transcript(session_id)
        if record is None:
            raise HTTPException(404, "会话不存在")
        return {"id": record.id, "title": record.title, "messages": record.messages}

    @app.get("/api/sessions/{session_id}/files")
    def list_files(session_id: str, request: Request) -> dict[str, Any]:
        ensure_owner(request, session_id)
        web_session = resolve(session_id)
        files = [
            {
                "name": item.name,
                "size": item.size_bytes,
                "size_human": item.size_human,
                # 宿主耐久副本是否存在；容器副本丢了会在下次使用时自动重放
                "available": item.available,
            }
            for item in web_session.session.uploads.values()
        ]
        return {"files": files, "artifacts": _list_artifacts(web_session, session_id)}

    @app.post("/api/sessions/{session_id}/files")
    def upload_file(
        session_id: str,
        request: Request,
        file: Annotated[UploadFile, File()],
    ) -> dict[str, Any]:
        ensure_owner(request, session_id)
        web_session = resolve(session_id)
        name = safe_name(file.filename or "data")
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise HTTPException(400, f"不支持的文件类型 {suffix or '(无扩展名)'}")

        limit = settings.max_upload_mb * 1024 * 1024
        # 临时件进该用户的上传桶，避免不同用户在同名临时目录上互相看见（ADR-032）
        bucket = data_root(settings, web_session.owner)
        bucket.mkdir(parents=True, exist_ok=True)
        temp_dir = Path(tempfile.mkdtemp(prefix="upload-", dir=bucket))
        target = temp_dir / name
        size = 0
        try:
            with target.open("wb") as writer:
                while chunk := file.file.read(1024 * 1024):
                    size += len(chunk)
                    if size > limit:
                        raise HTTPException(413, f"文件超过 {settings.max_upload_mb} MB")
                    writer.write(chunk)
            with web_session.lock:
                staged = web_session.session.upload(target)
                manager.persist(web_session)  # 文件清单要进 state.json，重启后还能恢复
        except UploadRejected as exc:
            raise HTTPException(400, str(exc)) from exc
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        return {"name": staged.name, "size": staged.size_bytes, "size_human": staged.size_human}

    @app.delete("/api/sessions/{session_id}/files/{name}")
    def delete_file(session_id: str, name: str, request: Request) -> dict[str, bool]:
        """把文件从会话里移除（不删宿主 data/ 里的副本，见 ADR-021）。"""
        ensure_owner(request, session_id)
        web_session = resolve(session_id)
        # 与提问同一把锁：正在跑的一轮里删文件会让模型读到半新半旧的数据集
        if not web_session.lock.acquire(blocking=False):
            raise HTTPException(409, "上一条还在处理中，请稍候")
        try:
            removed = web_session.session.drop_upload(name)
            if removed:
                manager.persist(web_session)
        finally:
            web_session.lock.release()
        if not removed:
            raise HTTPException(404, "文件不存在（可能已被移除）")
        return {"ok": True}

    @app.get("/api/sessions/{session_id}/artifacts/{name:path}")
    def get_artifact(session_id: str, name: str, request: Request) -> FileResponse:
        ensure_owner(request, session_id)
        web_session = resolve(session_id)
        root = (web_session.session.directory / "artifacts").resolve()
        target = (root / name).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            raise HTTPException(404, "产物不存在")
        if target.suffix.lower() in {".html", ".htm"}:
            # 产物内容来自模型/技能脚本，同源按 text/html 下发等于给了它一段可执行脚本
            # （读同源接口、带上用户的会话）。强制下载 + nosniff，双击打开时按本地文件处理。
            return FileResponse(
                target,
                media_type="application/octet-stream",
                filename=target.name,
                headers={
                    "Content-Disposition": f'attachment; filename="{target.name}"',
                    "X-Content-Type-Options": "nosniff",
                    "Content-Security-Policy": "sandbox",
                },
            )
        return FileResponse(target)

    @app.post("/api/sessions/{session_id}/messages")
    def post_message(session_id: str, payload: MessageIn, request: Request) -> StreamingResponse:
        ensure_owner(request, session_id)
        web_session = resolve(session_id)
        if not web_session.lock.acquire(blocking=False):
            raise HTTPException(409, "上一条还在处理中，请稍候")
        owner = web_session.owner
        if not manager.try_begin_turn(owner):
            # 单用户多标签页刷轮次会占容器：按账号挡住（ADR-029）
            web_session.lock.release()
            raise HTTPException(
                429,
                "同时进行的任务数已达上限，请等上一轮结束后再试",
                headers={"Retry-After": "5"},
            )

        events: queue.Queue[tuple[str, dict[str, Any]] | None] = queue.Queue()

        def emit(event: str, data: dict[str, Any]) -> None:
            events.put((event, data))

        sent: set[str] = set()

        def emit_artifact(name: str, size: int) -> None:
            """产物事件只发一次：执行中即时推，轮末补发剩余（按 name 去重）。"""
            if name in sent:
                return
            sent.add(name)
            kind = artifact_kind(name)
            if kind == "chart":
                logger.info("图表已就绪 %s（%.1f KB）", name, size / 1024)
            emit(
                "artifact",
                {
                    "name": name,
                    "url": f"/api/sessions/{session_id}/artifacts/{quote(name)}",
                    "size": size,
                    "kind": kind,
                },
            )

        def work() -> None:
            runtime = web_session.session.runtime
            preview = payload.content.strip().replace("\n", " ")[:60]
            logger.info("会话 %s 收到提问：%s", session_id, preview)
            # 边算边推：图一落盘就能看见，不必等整轮结束
            runtime.on_artifact = lambda item: emit_artifact(item.name, item.size_bytes)
            fresh: list = []  # 本轮新增消息：落盘要用，异常分支也要能拿到
            display = ""  # 落地版的回答正文（占位符已回填）：刷新回看要用，不能存原文

            def on_wait(info: WaitInfo) -> None:
                # 池满排队：让前端知道"在等，不是卡死"
                emit(
                    "queued",
                    {
                        "waited_s": info.waited_s,
                        "timeout_s": info.timeout_s,
                        "in_use": info.in_use,
                        "idle": info.idle,
                        "max": info.max_size,
                    },
                )

            try:
                outcome = execute_turn(
                    web_session.session,
                    web_session.agent,
                    payload.content,
                    callbacks=[ToolStream(emit), TokenStream(emit)],
                    on_wait=on_wait,
                )
                fresh = outcome.messages
                display = outcome.answer
                artifacts_root = web_session.session.directory / "artifacts"
                for path in outcome.artifacts:
                    emit_artifact(path.relative_to(artifacts_root).as_posix(), path.stat().st_size)
                if outcome.incomplete:
                    # 撞步数上限：产物已经推给前端了，这里只补一条"没跑完"的说明。
                    # 与 error 分开是刻意的——网关 401 是失败，长任务撞预算只是未完成
                    logger.warning(
                        "本轮未完成（%s）· %d 次执行 · %d 个产物 · %.1fs",
                        outcome.incomplete_reason,
                        outcome.executions,
                        len(outcome.artifacts),
                        outcome.elapsed_s,
                    )
                    emit(
                        "partial",
                        {
                            "content": outcome.answer,
                            "reason": outcome.incomplete_reason,
                            "executions": outcome.executions,
                            "files": len(outcome.artifacts),
                            "hint": outcome.hint or "",
                        },
                    )
                elif outcome.error:
                    logger.error("本轮失败：%s", outcome.error)
                    emit("error", {"message": outcome.error, "hint": outcome.hint or ""})
                else:
                    logger.info(
                        "本轮完成 · %d 次执行%s · %.1fs · 回答 %d 字",
                        outcome.executions,
                        f" · 自动续写 {outcome.continues} 次" if outcome.continues else "",
                        outcome.elapsed_s,
                        len(outcome.answer),
                    )
                    emit("message", {"content": outcome.answer})
                emit("done", {"executions": outcome.executions, "elapsed_s": outcome.elapsed_s})
            except Exception as exc:
                logger.exception("本轮异常")
                emit("error", {"message": f"{type(exc).__name__}: {exc}", "hint": ""})
            finally:
                runtime.on_artifact = None
                try:
                    web_session.touch()
                    # 历史落盘：重启后这一轮还能被回看，也能接着追问
                    manager.persist(web_session, new_messages=fresh, display=display)
                finally:
                    # 配额与锁必须无条件释放：persist 失败也不能把会话卡在 409
                    manager.end_turn(owner)
                    events.put(None)
                    web_session.lock.release()

        def stream() -> Iterator[str]:
            threading.Thread(target=work, name=f"turn-{session_id}", daemon=True).start()
            while True:
                try:
                    item = events.get(timeout=15)
                except queue.Empty:
                    yield ": ping\n\n"  # 心跳：模型思考时别让代理以为连接死了
                    continue
                if item is None:
                    break
                event, data = item
                yield f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    if WEB_DIST.exists():
        app.mount("/", StaticFiles(directory=WEB_DIST, html=True), name="ui")
    else:

        @app.get("/")
        def missing_ui() -> HTMLResponse:
            return HTMLResponse(
                "<h3>前端尚未构建</h3>"
                "<pre>cd web\nnpm install\nnpm run build</pre>"
                "<p>或者开发模式：<code>npm run dev</code>（http://127.0.0.1:5173）</p>"
            )

    return app


def _list_artifacts(web_session: WebSession, session_id: str) -> list[dict[str, Any]]:
    root = web_session.session.directory / "artifacts"
    if not root.exists():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        items.append(
            {
                "name": relative,
                "size": path.stat().st_size,
                "url": f"/api/sessions/{session_id}/artifacts/{quote(relative)}",
                "kind": artifact_kind(relative),
            }
        )
    return items


def _docker_client() -> Any:
    import docker

    return docker.from_env()


def _sandbox_containers() -> list[Any]:
    return _docker_client().containers.list(
        all=True, filters={"label": CONTAINER_FILTER_LABEL}
    )


def cleanup_containers(
    settings: Settings,
    *,
    client: Any | None = None,
    live_ids: set[str] | None = None,
    dry_run: bool = False,
) -> CleanupReport:
    """回收"死实例"残留的沙箱容器；``dry_run`` 只统计不删除（ADR-029）。

    只删心跳过期实例的容器与无标签旧容器，绝不碰活实例的池——同机跑多个
    sandbox-agent-web 时，旧版"全量 remove(force=True)"会误杀别人的容器。
    """
    return reconcile_containers(
        client or _docker_client(),
        live_ids=live_ids if live_ids is not None else InstanceRegistry(settings.workspace_dir).live_ids(),
        dry_run=dry_run,
    )


def _record_reconcile(reconcile_state: ReconcileState, report: CleanupReport, origin: str) -> None:
    """把对账结果计入指标并留审计日志（ADR-029/031/034）。"""
    reconcile_state.record(report)
    if report.removed or report.failed:
        logger.info(
            "%s对账审计：%s（累计回收 死实例 %d / 无标签 %d，失败 %d）",
            origin,
            report.summary(),
            report.removed_dead,
            report.removed_unlabeled,
            report.failed,
        )
        audit_event(
            "reconciled",
            origin=origin,
            total=report.total,
            kept_live=report.kept_live,
            removed_dead=report.removed_dead,
            removed_unlabeled=report.removed_unlabeled,
            failed=report.failed,
            dry_run=report.dry_run,
        )


def _make_reconcile_once(
    registry: InstanceRegistry, reconcile_state: ReconcileState
) -> Callable[[], None]:
    def _reconcile_once() -> None:
        report = reconcile_containers(
            _docker_client(), live_ids=registry.live_ids(), dry_run=False
        )
        _record_reconcile(reconcile_state, report, "周期")

    return _reconcile_once


def _build_registry(settings: Settings, port: int) -> InstanceRegistry | None:
    """登记本进程实例并做一次启动对账；Docker 不可用则返回 None（ADR-029/035）。

    每个 worker 进程各调一次：instance 标签、心跳文件、池容器都按进程区分，
    对账时互相"看得见但不动手"——这就是多 worker 下不漏删、不误删的前提。
    """
    if not _docker_available():
        logger.warning("Docker 不可用：跳过实例登记与幽灵容器对账")
        return None
    registry = InstanceRegistry(settings.workspace_dir, port=port)
    try:
        registry.register()
    except OSError:
        logger.warning("写实例心跳失败，本次跳过幽灵容器对账", exc_info=True)
        return None
    return registry


def build_app() -> FastAPI:
    """uvicorn ``--workers N`` 的工厂函数：每个 worker 进程各建一份 app/池/心跳。

    多进程模式下 uvicorn 要求传 import string 而不是 app 对象，所以 CLI 参数
    （端口、日志级别/文件）由 ``main()`` 写进环境变量带过来（ADR-035）。
    """
    settings = load_settings()
    port = int(os.environ.get("SANDBOX_AGENT_RUNTIME_PORT", "8000"))
    setup_logging(
        os.environ.get("SANDBOX_AGENT_RUNTIME_LOG_LEVEL", "info"),
        os.environ.get("SANDBOX_AGENT_RUNTIME_LOG_FILE") or None,
    )
    logger.info(
        "worker 启动 pid=%d ｜ 每进程池 max=%d（总配额 %d / %d workers）",
        os.getpid(),
        max(1, -(-settings.pool_size // max(1, settings.workers))) if settings.pool_enabled else 0,
        settings.pool_size,
        settings.workers,
    )
    register = _build_registry(settings, port)
    reconcile_state = ReconcileState()
    hooks: list[Callable[[], None]] = []
    if register is not None:
        try:
            startup_report = reconcile_containers(
                _docker_client(), live_ids=register.live_ids(), dry_run=False
            )
            _record_reconcile(reconcile_state, startup_report, "启动")
        except Exception:  # noqa: BLE001 - 对账失败不该拦住服务启动
            logger.warning("启动对账失败", exc_info=True)
        register.start(reconcile=_make_reconcile_once(register, reconcile_state))
        hooks.append(register.unregister)
    app = create_app(
        settings,
        instance_id=register.instance_id if register is not None else None,
        reconcile_state=reconcile_state,
        shutdown_hooks=hooks,
    )
    return app


def main() -> None:
    parser = argparse.ArgumentParser(prog="sandbox-agent-web", description="sandbox-agent 的 Web 界面")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument(
        "--workers",
        type=int,
        default=None,
        help="Web 进程数（默认读 SANDBOX_AGENT_WORKERS=1）；>1 时每进程池容量按 WORKERS 均分（ADR-035）",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="日志级别（默认 info：会话、每次执行、图表都会打一行）",
    )
    parser.add_argument(
        "--log-file",
        default="workspace/agent.log",
        help="日志文件路径；传空字符串则只输出到控制台",
    )
    parser.add_argument("--access-log", action="store_true", help="额外打印每条 HTTP 请求")
    parser.add_argument(
        "--cleanup",
        action="store_true",
        help="回收死实例残留的沙箱容器后退出（默认只预演，加 --yes 才删）",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="配合 --cleanup / --migrate-owners：真正执行；不带时只预演",
    )
    parser.add_argument(
        "--migrate-owners",
        action="store_true",
        help="把旧平铺的 workspace/<sid> 会话目录搬进 workspace/<owner>/（默认预演，ADR-032）",
    )
    args = parser.parse_args()

    settings = Settings()
    if args.workers is not None:
        settings = settings.model_copy(update={"workers": args.workers})
    workers = max(1, settings.workers)
    per_worker = max(1, -(-settings.pool_size // workers))

    if args.migrate_owners:
        report = migrate_flat_sessions(settings, dry_run=not args.yes)
        print(report.summary())
        for _key, source, target in report.moved:
            print(
                f"{'搬运' if args.yes else '可搬运'} {source.name} → "
                f"{target.relative_to(settings.workspace_dir)}"
            )
        for _key, source, target in report.conflicts:
            print(f"跳过 {source.name}：目标已存在 {target.relative_to(settings.workspace_dir)}")
        if not args.yes and report.moved:
            print("以上为预演；确认后加 --yes 真正搬运")
        return

    if args.cleanup:
        report = cleanup_containers(settings, dry_run=not args.yes)
        print(report.summary())
        if not args.yes and report.removed:
            print("以上为预演；确认后加 --yes 真正删除")
        return

    setup_logging(args.log_level, args.log_file or None, access_log=args.access_log)

    logger.info("Agent 服务启动 → http://%s:%d", args.host, args.port)
    logger.info("模型 %s @ %s", settings.model, settings.model_base_url or "默认端点")
    if settings.pool_enabled:
        logger.info(
            "容器池 size=%d prewarm=%d workers=%d（每进程 max=%d）排队上限=%ds 空闲回收=%ds",
            settings.pool_size,
            settings.pool_prewarm,
            workers,
            per_worker,
            settings.pool_acquire_timeout_s,
            settings.lease_idle_ttl_s,
        )
    else:
        logger.info("容器池已关闭（POOL_ENABLED=0）：回到一会话一容器")
    if settings.auth_enabled:
        logger.info(
            "登录已启用：注册%s ｜ 账号存储 %s",
            "开放" if settings.auth_allow_registration else "关闭",
            "PostgreSQL users 表" if settings.pg_enabled else "workspace/.users.json",
        )
    else:
        logger.info("登录未启用（SANDBOX_AGENT_AUTH_ENABLED=1 可开启多用户与会话隔离）")
    logger.info(
        "工作目录 %s ｜ 日志 %s",
        settings.workspace_dir.resolve(),
        Path(args.log_file).resolve() if args.log_file else "仅控制台",
    )
    legacy_sessions = legacy_flat_session_dirs(settings.workspace_dir)
    if legacy_sessions:
        logger.warning(
            "有 %d 个会话目录仍在旧平铺布局（workspace/<sid>），多用户下目录名互可见；"
            "运行 `sandbox-agent-web --migrate-owners` 预演并迁移（ADR-032）",
            len(legacy_sessions),
        )

    # 先建对账状态：启动对账与心跳线程都会往里记，/api/metrics 读它
    reconcile_state = ReconcileState()

    # 多 worker：uvicorn 要求 import string，参数经环境变量带给每个 worker（ADR-035）。
    # 每个 worker 在 build_app() 里各建一份池 + 实例心跳；对账靠共享的 .instances 目录
    # 互相识别，不会把别的 worker 的活容器当幽灵删掉。
    import uvicorn

    if workers > 1:
        # worker 进程重新读 env 构造 Settings；不显式带上 WORKERS，每个 worker
        # 会按默认 1 建池，总容量翻成 workers×POOL_SIZE（ADR-035）。
        os.environ["SANDBOX_AGENT_WORKERS"] = str(workers)
        os.environ["SANDBOX_AGENT_RUNTIME_PORT"] = str(args.port)
        os.environ["SANDBOX_AGENT_RUNTIME_LOG_LEVEL"] = args.log_level
        os.environ["SANDBOX_AGENT_RUNTIME_LOG_FILE"] = args.log_file
        logger.info("以 %d 个 worker 启动（每进程池 max=%d）", workers, per_worker)
        uvicorn.run(
            "sandbox_agent.server.app:build_app",
            factory=True,
            host=args.host,
            port=args.port,
            workers=workers,
            log_level=args.log_level,
            log_config=None,
            access_log=args.access_log,
        )
        return

    # 实例登记 + 幽灵容器对账：容器标签里的 instance 与 workspace/.instances 心跳
    # 必须同一个 id，否则对账分不清"我的残留"和"别人的活容器"（ADR-029）
    registry = _build_registry(settings, args.port)
    hooks: list[Callable[[], None]] = []
    if registry is not None:
        try:
            startup_report = reconcile_containers(
                _docker_client(), live_ids=registry.live_ids(), dry_run=False
            )
            _record_reconcile(reconcile_state, startup_report, "启动")
        except Exception:  # noqa: BLE001 - 对账失败不该拦住服务启动
            logger.warning("启动对账失败", exc_info=True)
        registry.start(reconcile=_make_reconcile_once(registry, reconcile_state))
        hooks.append(registry.unregister)

    application = create_app(
        settings,
        instance_id=registry.instance_id if registry else None,
        reconcile_state=reconcile_state,
        shutdown_hooks=hooks,
    )

    try:
        uvicorn.run(
            application,
            host=args.host,
            port=args.port,
            log_level=args.log_level,
            log_config=None,  # 用我们自己的 handler，避免 uvicorn 覆盖格式
            access_log=args.access_log,
        )
    finally:
        if registry is not None:
            registry.unregister()


def _docker_available() -> bool:
    try:
        import docker

        docker.from_env().ping()
        return True
    except Exception:  # noqa: BLE001
        return False


if __name__ == "__main__":
    main()
