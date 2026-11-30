"""会话对象：把配置、沙箱、上传文件、轨迹绑定在一起。

一个 Session = 一次对话 = 一份历史 + 一份文件清单 + 一个可选的容器租约。
池化后容器不再是会话的"财产"：``create()`` 只登记，首次执行或上传时才
``ensure_runtime()`` 去池里租一个；``release()`` 归还容器但保留对话与文件。
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage

from . import audit
from .config import Settings
from .ingest import StagedFile, safe_name, stage_file
from .paths import data_root, session_dir_for
from .sandbox.pool import LeasePool, LeaseTimeout
from .sandbox.runtime import SandboxRuntime, SandboxUnavailable
from .trace import Tracer, TraceSink

logger = logging.getLogger(__name__)


@dataclass
class Session:
    settings: Settings
    session_id: str
    directory: Path
    tracer: TraceSink
    runtime: SandboxRuntime
    pool: LeasePool | None = None
    # 会话归属：宿主目录（workspace/ 与 data/）按它分桶；登录关闭时是 None
    owner: str | None = None
    uploads: dict[str, StagedFile] = field(default_factory=dict)
    # 已经 pin 过的技能：同一会话不重复注入正文，否则历史会被技能全文撑爆
    pinned_skills: set[str] = field(default_factory=set)
    # 与 checkpointer 对齐的 thread 标识：历史不再常驻内存，由这个 id 指向
    thread_id: str = ""
    # 失败/中断的轮次里没能落进 thread 的提问 id：下一轮开头顺手删掉，
    # 避免"半截问题"留在上下文里（删除前必须先与当前 state 的 id 求交，见 ADR-023）
    pending_removal_ids: list[str] = field(default_factory=list)
    # 老会话首次对话的播种来源（从历史库读最近 N 轮），用一次即置空
    seed_messages_fn: Callable[[], list[BaseMessage]] | None = None
    # 轮次序号：exec 事件只在本轮内唯一，靠它才能把 turn 与它产生的 exec 串起来
    turn_seq: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)

    @classmethod
    def create(
        cls,
        settings: Settings,
        session_id: str | None = None,
        *,
        pool: LeasePool | None = None,
        owner: str | None = None,
        turn_seq: int = 0,
        files: list[dict[str, Any]] | None = None,
        tracer: TraceSink | None = None,
    ) -> Session:
        """``pool=None`` 时保持旧语义（立即建容器，CLI 走这条）；否则只登记，等首次使用再租。

        ``session_id`` + ``turn_seq`` + ``files`` 用于**恢复**一个落盘会话：目录已存在时
        ``mkdir(exist_ok=True)`` 直接复用，轮次接着旧的编号往下走。
        ``owner`` 决定宿主目录分桶（``workspace/<owner>/<sid>``、``data/<owner>/``）；
        恢复旧平铺会话时 ``session_dir_for`` 会找回原目录，不强制搬家（ADR-032）。
        ``tracer`` 可注入 PG 实现；不传则写 ``workspace/<id>/trace.jsonl``。
        """
        settings.ensure_dirs()
        sid = session_id or f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        directory = session_dir_for(settings, sid, owner)
        directory.mkdir(parents=True, exist_ok=True)
        sink = tracer if tracer is not None else Tracer(directory / "trace.jsonl", sid)
        runtime = SandboxRuntime(settings, directory, sink, pool=pool)
        session = cls(
            settings=settings,
            session_id=sid,
            directory=directory,
            tracer=sink,
            runtime=runtime,
            pool=pool,
            owner=owner,
        )
        session.turn_seq = turn_seq
        session.thread_id = sid
        session.restore_uploads(files or [])
        runtime.bind_upload_source(session.uploads)
        if pool is None:
            try:
                runtime.start()
            except SandboxUnavailable:
                sink.close()
                raise
        sink.event(
            "session_start",
            model=settings.model,
            image=settings.image,
            pooled=pool is not None,
            restored=bool(session_id),
        )
        audit.audit_event(
            "session.created",
            session_id=sid,
            owner=owner,
            restored=bool(session_id),
            pooled=pool is not None,
            workspace=str(directory),
        )
        return session

    # ------------------------------------------------------------------ 容器
    def ensure_runtime(
        self,
        *,
        wait: bool = True,
        timeout_s: float | None = None,
        on_wait: Callable[[Any], None] | None = None,
    ) -> bool:
        """确保有可用容器；池满时按 ``wait`` 决定排队还是直接放弃。"""
        if self.runtime.attached:
            return True
        if self.pool is None:
            self.runtime.start()
            return True
        try:
            # wait=False 时不排队：上传路径不能因为池满而阻塞
            self.runtime.ensure_attached(timeout_s=timeout_s if wait else 0, on_wait=on_wait)
        except LeaseTimeout:
            if wait:
                raise
            return False
        except SandboxUnavailable:
            if wait:
                raise
            logger.warning("会话 %s 暂时没有可用容器，稍后重试", self.session_id)
            return False
        self.runtime.sync_uploads(self.uploads)
        return True

    def release(self) -> None:
        """归还容器但保留会话：目录、历史、上传清单都还在，下次执行重新租。"""
        self.runtime.release_lease()
        self.tracer.event("session_release", **self.runtime.stats)

    # ------------------------------------------------------------------ 文件
    def restore_uploads(self, items: list[dict[str, Any]]) -> None:
        """恢复落盘的文件清单。

        宿主副本缺失时**仍保留登记**（只标记为不可用）：界面据此提示“已丢失，
        请重新上传”，提示词与容器重放则会跳过它。直接丢弃登记会让用户以为
        会话从来没传过这个文件。
        """
        for item in items:
            name = str(item.get("name") or "")
            if not name or name in self.uploads:
                continue
            host = data_root(self.settings, self.owner) / name
            if not host.is_file():
                # 旧布局（data/<name> 平铺）还能读，别把老会话的文件判成丢失
                legacy = self.settings.data_dir / name
                if legacy.is_file():
                    host = legacy
                else:
                    logger.warning("会话 %s 的文件已不在 data/，标记为不可用：%s", self.session_id, name)
            self.uploads[name] = StagedFile(
                host_path=host,
                name=name,
                size_bytes=int(item.get("size") or (host.stat().st_size if host.is_file() else 0)),
                sha256=str(item.get("sha256") or ""),
                suffix=host.suffix.lower(),
            )

    def upload(self, source: Path) -> StagedFile:
        """落盘 → 校验 → 登记。容器缺席时不阻塞，等租到容器再统一重放。"""
        staged = stage_file(source, data_root(self.settings, self.owner), self.settings.max_upload_mb)
        # 同名旧登记已失效时先摘掉：否则重传后会留下一个永远读不到的 chip
        base = safe_name(source.name)
        stale = self.uploads.get(base)
        if staged.name != base and stale is not None and not stale.available:
            del self.uploads[base]
        self.uploads[staged.name] = staged
        self.tracer.event("file_staged", name=staged.name, size=staged.size_bytes, sha256=staged.sha256[:16])
        if self.runtime.attached:
            self.runtime.sync_uploads(self.uploads)
        elif self.pool is not None:
            # 池满不该影响上传成功，排队留给首次提问
            self.ensure_runtime(wait=False)
        return staged

    def drop_upload(self, name: str) -> bool:
        """从会话里移除一个已上传文件；返回是否真的删掉了。

        只解除登记，不删宿主 ``data/`` 里的副本——那份文件按内容哈希被多个会话共享。
        容器不可用时不算失败：下次重租按 ``uploads`` 重放，文件自然不会再出现。
        """
        if name not in self.uploads:
            return False
        try:
            self.runtime.remove_upload(name)
        except SandboxUnavailable:
            logger.warning("会话 %s 移除文件时沙箱不可用：%s", self.session_id, name)
        del self.uploads[name]
        self.tracer.event("file_dropped", name=name)
        return True

    def register_exported(self, staged: StagedFile) -> None:
        """把程序生成的产物（如 ClickHouse 导出的 parquet）登记并送进沙箱。

        与 ``upload()`` 的区别：那份文件不在 ``data_dir`` 里、也不该跨会话共享，
        所以跳过 ``stage_file`` 的拷贝与去重，直接在会话目录内就地登记。
        """
        self.uploads[staged.name] = staged
        self.tracer.event(
            "file_staged",
            name=staged.name,
            size=staged.size_bytes,
            sha256=staged.sha256[:16],
            origin="export",
        )
        if self.runtime.attached:
            self.runtime.sync_uploads(self.uploads)
        elif self.pool is not None:
            self.ensure_runtime(wait=False)

    def attachment_note(self) -> str:
        """给下一轮用户消息附加的文件清单（模型据此知道有哪些数据可用）。

        只列宿主副本还在的文件：失效条目仍留在 ``uploads`` 里供界面提示重传，
        但不能告诉模型“这个文件可用”，否则它会去读一个注定失败的路径。
        """
        available = {name: item for name, item in self.uploads.items() if item.available}
        if not available:
            return ""
        items = "、".join(f"{name}（{item.size_human}）" for name, item in available.items())
        return f"【可用数据文件】{items}\n"

    def seed_messages(self) -> list[BaseMessage]:
        """老会话第一次提问时的上下文播种：只给一次，失败重试不会重复注入。"""
        if self.seed_messages_fn is None:
            return []
        source, self.seed_messages_fn = self.seed_messages_fn, None
        try:
            return list(source())
        except Exception:  # noqa: BLE001 - 播种失败就当新会话，不能挡住这一轮
            logger.warning("会话 %s 的历史播种失败，按新会话继续", self.session_id, exc_info=True)
            return []

    # ------------------------------------------------------------------ 观测
    @property
    def stats(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "workspace": str(self.directory),
            "trace": str(self.tracer.path),
            "uploads": len(self.uploads),
            **self.runtime.stats,
        }

    def close(self) -> None:
        if self._closed:  # 幂等：管理器淘汰与进程退出可能都会调一次
            return
        self._closed = True
        stats = self.runtime.stats
        self.runtime.close()
        self.tracer.event("session_end", **self.runtime.stats)
        self.tracer.close()
        audit.audit_event(
            "session.destroyed",
            session_id=self.session_id,
            owner=self.owner,
            executions=stats.get("executions"),
            recoveries=stats.get("recoveries"),
            uploads=len(self.uploads),
        )

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def new_session_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
