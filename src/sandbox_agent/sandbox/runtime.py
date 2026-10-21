"""沙箱运行时：一个会话一个容器，负责生命周期、文件搬运、执行与自愈。

三条设计原则：

1. **会话级复用，而不是每次调用新建容器**
   llm-sandbox 的普通 ``SandboxSession`` 每次 ``run()`` 都是新进程，变量不跨调用保留；
   数据追问场景要"上一轮算的 df 这一轮还能用"，所以这里用
   ``InteractiveSandboxSession``（常驻 IPython 内核），并把容器生命周期拉长到整个对话。

2. **失败必须可归因、可恢复**
   超时 / 容器失联 / 内核崩溃分别映射为不同 exit_code 与提示；
   会话不可用时自动重建并重放已上传文件，同时**明确告知模型"内存状态已丢失"**，
   避免它基于不存在的变量继续推理（这是最隐蔽的一类错误）。

3. **隔离由容器承担，代码审查只做早期拒绝**
   见 ``policy.py`` 与 README 的安全章节。
"""

from __future__ import annotations

import logging
import re
import shlex
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from docker.errors import DockerException
from llm_sandbox import InteractiveSandboxSession
from llm_sandbox.exceptions import ContainerError, SandboxError, SandboxTimeoutError

from ..charts import ChartMeta, ChartSpecError, load_chart
from ..config import Settings
from ..trace import Tracer
from .docker_env import ensure_docker_endpoint
from .policy import Finding, scan_code

logger = logging.getLogger(__name__)

DATA_DIR = "/sandbox/data"
WORK_DIR = "/sandbox/work"
OUT_DIR = "/sandbox/out"

# 退出码语义（与 shell 惯例对齐，便于模型理解）
EXIT_OK = 0
EXIT_TIMEOUT = 124
EXIT_SANDBOX_DOWN = 125
EXIT_BLOCKED = 126


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".svg"}


def artifact_kind(name: str) -> str:
    """按文件名判定产物类型：前端据此分流到图片 / 图表 / 下载。"""
    if name.endswith(".chart.json"):
        return "chart"
    if Path(name).suffix.lower() in IMAGE_SUFFIXES:
        return "image"
    return "file"


@dataclass(slots=True)
class Artifact:
    name: str
    remote_path: str
    local_path: Path
    size_bytes: int

    @property
    def suffix(self) -> str:
        return Path(self.name).suffix.lower()

    @property
    def kind(self) -> str:
        return artifact_kind(self.name)


@dataclass(slots=True)
class SyncReport:
    """一次产物同步的结果：成功拉取的、识别出的图表、被拒的原因。"""

    artifacts: list[Artifact] = field(default_factory=list)
    charts: list[ChartMeta] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass(slots=True)
class ExecResult:
    exec_id: int
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: int
    timed_out: bool = False
    blocked: bool = False
    recovered: bool = False
    findings: list[Finding] = field(default_factory=list)
    artifacts: list[Artifact] = field(default_factory=list)
    charts: list[ChartMeta] = field(default_factory=list)
    chart_errors: list[str] = field(default_factory=list)
    note: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_OK


@dataclass(frozen=True, slots=True)
class RemoteFile:
    name: str
    remote_path: str
    size_bytes: int
    sha256: str


_ENDPOINT_PATTERN = re.compile(r"(?:npipe|unix|tcp|ssh)://\S+")


def _redact(message: str, limit: int = 300) -> str:
    """异常信息里的 Docker 端点属于侦察信息，回显给模型前先抹掉。"""
    cleaned = _ENDPOINT_PATTERN.sub("<docker-endpoint>", message)
    return cleaned[:limit]


class SandboxRuntime:
    """持有单个 Docker 沙箱会话。非线程安全的部分已用锁串行化。"""

    def __init__(self, settings: Settings, workspace_dir: Path, tracer: Tracer) -> None:
        self._settings = settings
        self._workspace = workspace_dir
        self._artifacts_dir = workspace_dir / "artifacts"
        self._tracer = tracer

        self._lock = threading.RLock()
        self._session: InteractiveSandboxSession | None = None
        self._uploaded: dict[str, Path] = {}
        self._seen_artifacts: dict[str, tuple[int, float]] = {}
        self._exec_seq = 0
        self._hard_failures = 0
        self._recoveries = 0
        self._started_at: float | None = None
        # 产物落盘后的即时回调（Web 层用来边算边推图）；CLI 留空即为无操作
        self.on_artifact: Callable[[Artifact], None] | None = None
        self._last_uptime = 0

    # ------------------------------------------------------------------ 生命周期
    def _runtime_configs(self) -> dict[str, Any]:
        """交给 Docker SDK 的硬约束。这里是真正的隔离边界，不要随便放宽。

        关于 ``DAC_OVERRIDE``：llm-sandbox 的 Docker 后端把容器用户硬编码为 root
        （见其 ``docker.py`` 的 ``"user": "root"``），而镜像里的工作目录属于 uid 1000。
        丢弃全部 capability 后，root 也无法写入这些目录，交互式内核直接起不来。
        因此只加回 ``DAC_OVERRIDE`` 一项，其余能力仍全部丢弃——这与上游官方示例一致。
        """
        return {
            "network_mode": self._settings.network_mode,
            "mem_limit": self._settings.mem_limit,
            "pids_limit": self._settings.pids_limit,
            "cap_drop": ["ALL"],  # 丢弃 CHOWN/NET_RAW/SYS_ADMIN 等全部能力
            "cap_add": ["DAC_OVERRIDE"],  # 仅保留"绕过文件权限位"，见上方说明
            "security_opt": ["no-new-privileges:true"],  # 阻断 setuid 提权
            "tmpfs": {"/tmp": "rw,nosuid,size=128m"},  # 临时目录限容，防止写满磁盘
            "init": True,  # 由 tini 回收僵尸进程
            # 打标签：进程被强杀时容器会残留，靠它定位与回收
            "labels": {"sandbox-agent": "runtime"},
        }

    def start(self) -> None:
        with self._lock:
            self._start_unlocked()

    def _start_unlocked(self) -> None:
        if self._session is not None:
            return
        ensure_docker_endpoint()
        started = time.perf_counter()
        session = InteractiveSandboxSession(
            lang="python",
            image=self._settings.image,
            keep_template=True,  # 避免关闭会话时删除镜像、下次重新拉取
            verbose=False,
            timeout=self._settings.cell_timeout_s,
            session_timeout=self._settings.session_ttl_s,
            runtime_configs=self._runtime_configs(),
            # 镜像已预装全部依赖，跳过语言环境的联网安装步骤
            skip_environment_setup=True,
        )
        try:
            session.open()
        except (SandboxError, DockerException) as exc:
            self._tracer.event("sandbox_open_failed", error=repr(exc))
            raise SandboxUnavailable(str(exc)) from exc

        self._session = session
        self._started_at = time.time()
        self._ensure_dirs()
        elapsed = round((time.perf_counter() - started) * 1000)
        self._tracer.event("sandbox_open", image=self._settings.image, duration_ms=elapsed)
        logger.info("沙箱会话已启动（%s，%d ms）", self._settings.image, elapsed)

    def _ensure_dirs(self) -> None:
        assert self._session is not None
        self._session.execute_command(f"mkdir -p {DATA_DIR} {WORK_DIR} {OUT_DIR}")

    def close(self) -> None:
        with self._lock:
            if self._session is None:
                return
            try:
                self._session.close()
            except Exception:  # noqa: BLE001 - 关闭阶段不应再抛错影响退出
                logger.debug("关闭沙箱会话时出错", exc_info=True)
            finally:
                self._tracer.event("sandbox_close", executions=self._exec_seq, recoveries=self._recoveries)
                if self._started_at:
                    self._last_uptime = int(time.time() - self._started_at)
                self._session = None
                self._started_at = None

    def reset(self) -> None:
        """显式重建容器：内存状态清空，已上传文件自动重放。"""
        with self._lock:
            self.close()
            self._start_unlocked()
            self._replay_uploads()

    def __enter__(self) -> SandboxRuntime:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    # ------------------------------------------------------------------ 文件
    def upload(self, host_path: Path, remote_name: str | None = None, sha256: str = "") -> RemoteFile:
        """把本机文件放进容器并校验字节数（拷贝是 I/O，必须验证而不是假设成功）。"""
        with self._lock:
            self._require_session()
            name = remote_name or host_path.name
            remote = f"{DATA_DIR}/{name}"
            try:
                self._session.copy_to_runtime(str(host_path), remote)
                stat = self._session.execute_command(f"stat -c %s {shlex.quote(remote)}")
            except (SandboxError, DockerException) as exc:
                raise SandboxUnavailable(f"上传失败：{exc}") from exc

            actual = int((stat.stdout or "0").strip() or 0)
            expected = host_path.stat().st_size
            if actual != expected:
                msg = f"上传校验失败：期望 {expected} 字节，容器内实际 {actual} 字节"
                raise SandboxUnavailable(msg)

            self._uploaded[remote] = host_path
            self._tracer.event("upload", filename=name, remote=remote, size=expected, sha256=sha256[:16])
            return RemoteFile(name=name, remote_path=remote, size_bytes=expected, sha256=sha256)

    def _replay_uploads(self) -> None:
        """会话重建后重放文件；失败要显式记录，不能假装数据还在。"""
        for remote, host in list(self._uploaded.items()):
            try:
                self._session.copy_to_runtime(str(host), remote)  # type: ignore[union-attr]
            except Exception as exc:  # noqa: BLE001
                logger.warning("重放上传文件失败 %s: %s", remote, exc)
                self._tracer.event("replay_failed", remote=remote, error=repr(exc))

    def list_files(self) -> str:
        with self._lock:
            self._require_session()
            # 注意：llm-sandbox 的 execute_command 不做 shell 解析，管道/重定向都会被当成参数，
            # 所以这里只用 find 的 -printf，排序放到 Python 侧做。
            cmd = f"find {DATA_DIR} {WORK_DIR} {OUT_DIR} -type f -printf '%p\\t%s\\t%TY-%Tm-%Td %TH:%TM\\n'"
            result = self._session.execute_command(cmd)  # type: ignore[union-attr]
            lines = sorted((result.stdout or "").strip().splitlines())
            return "\n".join(lines)

    # ------------------------------------------------------------------ 执行
    def execute(self, code: str, purpose: str = "") -> ExecResult:
        with self._lock:
            self._exec_seq += 1
            exec_id = self._exec_seq
            scan = scan_code(code)

            if scan.blocked:
                self._tracer.event(
                    "exec_blocked",
                    exec_id=exec_id,
                    purpose=purpose,
                    rules=[f.rule for f in scan.findings if f.severity == "block"],
                )
                return ExecResult(
                    exec_id=exec_id,
                    exit_code=EXIT_BLOCKED,
                    stdout="",
                    stderr=scan.as_feedback(),
                    duration_ms=0,
                    blocked=True,
                    findings=scan.findings,
                )

            try:
                self._require_session()
            except SandboxUnavailable:
                recovered = self._recover()
                if not recovered:
                    return ExecResult(
                        exec_id=exec_id,
                        exit_code=EXIT_SANDBOX_DOWN,
                        stdout="",
                        stderr="沙箱当前不可用，且自动重建失败。请检查 Docker 是否运行、镜像是否存在。",
                        duration_ms=0,
                    )

            started = time.perf_counter()
            recovered = False
            try:
                output = self._session.run(code, timeout=self._settings.cell_timeout_s)  # type: ignore[union-attr]
                duration = int((time.perf_counter() - started) * 1000)
                self._hard_failures = 0
                report = self._sync_artifacts()
                result = ExecResult(
                    exec_id=exec_id,
                    exit_code=output.exit_code,
                    stdout=output.stdout or "",
                    stderr=output.stderr or "",
                    duration_ms=duration,
                    findings=scan.warnings,
                    artifacts=report.artifacts,
                    charts=report.charts,
                    chart_errors=report.errors,
                )
                self._log_exec(result, code, purpose)
                return result

            except SandboxTimeoutError as exc:
                duration = int((time.perf_counter() - started) * 1000)
                self._hard_failures += 1
                healthy = self._probe()
                if not healthy:
                    recovered = self._recover()
                self._tracer.event(
                    "exec_timeout", exec_id=exec_id, purpose=purpose, duration_ms=duration, recovered=recovered
                )
                return ExecResult(
                    exec_id=exec_id,
                    exit_code=EXIT_TIMEOUT,
                    stdout="",
                    stderr=(
                        f"执行超时（>{self._settings.cell_timeout_s}s），内核已发送中断。\n"
                        f"原始异常：{exc}\n"
                        "建议：先对数据采样（如 df.head(1000)）或用 groupby 聚合，避免全量逐行循环。"
                    ),
                    duration_ms=duration,
                    timed_out=True,
                    recovered=recovered,
                    note="超时后内核可能残留未完成状态，必要时用更小的数据集重试。" if healthy else None,
                )

            except (SandboxError, ContainerError, DockerException) as exc:
                duration = int((time.perf_counter() - started) * 1000)
                self._hard_failures += 1
                recovered = self._recover()
                self._tracer.event(
                    "exec_error",
                    exec_id=exec_id,
                    purpose=purpose,
                    duration_ms=duration,
                    error=type(exc).__name__,
                    recovered=recovered,
                )
                return ExecResult(
                    exec_id=exec_id,
                    exit_code=EXIT_SANDBOX_DOWN,
                    stdout="",
                    stderr=f"沙箱执行环境异常（{type(exc).__name__}）：{_redact(str(exc))}",
                    duration_ms=duration,
                    recovered=recovered,
                    note="容器已自动重建，之前的 Python 变量全部丢失；请重新从 /sandbox/data 读取文件。"
                    if recovered
                    else "容器重建失败，请检查 Docker 状态。",
                )

    def _require_session(self) -> None:
        if self._session is None:
            self._start_unlocked()
        if self._hard_failures >= 2:
            raise SandboxUnavailable("连续失败次数过多")

    def _probe(self) -> bool:
        """轻量探活：内核是否还能响应。"""
        try:
            result = self._session.execute_command("echo alive")  # type: ignore[union-attr]
            return "alive" in (result.stdout or "")
        except Exception:  # noqa: BLE001
            return False

    def _recover(self) -> bool:
        """关闭并重建容器，然后重放文件。失败返回 False，由调用方降级。"""
        self._tracer.event("sandbox_recover_start")
        try:
            self.close()
            self._start_unlocked()
            self._replay_uploads()
            self._hard_failures = 0
            self._recoveries += 1
            self._tracer.event("sandbox_recover_ok")
            return True
        except Exception as exc:  # noqa: BLE001
            logger.error("沙箱重建失败: %s", exc)
            self._tracer.event("sandbox_recover_failed", error=repr(exc))
            return False

    def _log_exec(self, result: ExecResult, code: str, purpose: str) -> None:
        import hashlib

        # 控制台一行摘要：排查时先看这里，细节再翻 trace.jsonl
        logger.info(
            "执行 #%d %s · %d ms · %d 字符%s%s",
            result.exec_id,
            "成功" if result.ok else f"失败(exit={result.exit_code})",
            result.duration_ms,
            len(code),
            f" · 产物 {len(result.artifacts)}" if result.artifacts else "",
            f" · {purpose[:40]}" if purpose else "",
        )
        self._tracer.event(
            "exec",
            exec_id=result.exec_id,
            purpose=purpose,
            exit_code=result.exit_code,
            duration_ms=result.duration_ms,
            code_sha=hashlib.sha256(code.encode("utf-8")).hexdigest()[:16],
            code_chars=len(code),
            stdout_chars=len(result.stdout),
            stderr_chars=len(result.stderr),
            artifacts=[a.name for a in result.artifacts],
            warnings=[f.rule for f in result.findings],
        )

    # ------------------------------------------------------------------ 产物
    def _sync_artifacts(self) -> SyncReport:
        """把 /sandbox/out 里新增或变化的文件拉回本机，供用户在编辑器里直接打开。

        ``.chart.json`` 走另一条路：内容由模型按受限 spec 写出，这里校验后**覆写为
        最终 ECharts option**；校验不过就删掉本地副本并把原因回显给模型，
        避免一张坏图污染界面又让模型以为画成了。
        """
        assert self._session is not None
        listing = self._session.execute_command(f"find {OUT_DIR} -type f -printf '%p\\t%s\\t%T@\\n'")
        report = SyncReport()
        size_limit = self._settings.max_artifact_mb * 1024 * 1024

        for line in (listing.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            remote, size_text, mtime_text = parts
            try:
                size, mtime = int(size_text), float(mtime_text)
            except ValueError:
                continue
            relative = Path(remote).relative_to(OUT_DIR).as_posix()
            fingerprint = (size, mtime)
            if self._seen_artifacts.get(relative) == fingerprint:
                continue

            if size > size_limit:
                # 记指纹，避免每次执行都重复尝试拉一个超大文件
                self._seen_artifacts[relative] = fingerprint
                report.errors.append(
                    f"{relative}：{size / 1024 / 1024:.1f} MB 超过 {self._settings.max_artifact_mb} MB 上限，未回传"
                )
                continue

            local = self._artifacts_dir / relative
            local.parent.mkdir(parents=True, exist_ok=True)
            try:
                self._session.copy_from_runtime(remote, str(local))
            except Exception as exc:  # noqa: BLE001 - 单个产物失败不应毁掉整次执行
                logger.warning("拉取产物失败 %s: %s", remote, exc)
                continue

            if relative.endswith(".chart.json"):
                if len(report.charts) >= self._settings.max_charts_per_exec:
                    self._seen_artifacts[relative] = fingerprint
                    local.unlink(missing_ok=True)
                    report.errors.append(
                        f"{relative}：单次执行最多 {self._settings.max_charts_per_exec} 张图，多余的已丢弃"
                    )
                    continue
                try:
                    _option, meta = load_chart(local)
                except ChartSpecError as exc:
                    self._seen_artifacts[relative] = fingerprint
                    local.unlink(missing_ok=True)
                    report.errors.append(f"{relative} 被拒绝 —— {exc.as_feedback()}")
                    self._tracer.event("chart_rejected", file=relative, reason=exc.as_feedback())
                    continue
                report.charts.append(meta)
                self._tracer.event("chart_built", file=relative, title=meta.title, points=meta.points)

            self._seen_artifacts[relative] = fingerprint
            artifact = Artifact(name=relative, remote_path=remote, local_path=local, size_bytes=local.stat().st_size)
            report.artifacts.append(artifact)
            if self.on_artifact is not None:
                try:
                    self.on_artifact(artifact)
                except Exception:  # noqa: BLE001 - 推送失败不能影响执行结果
                    logger.warning("产物事件推送失败 %s", relative, exc_info=True)

        if report.artifacts:
            self._tracer.event("artifacts", files=[a.name for a in report.artifacts])
        return report

    # ------------------------------------------------------------------ 观测
    @property
    def stats(self) -> dict[str, Any]:
        uptime = int(time.time() - self._started_at) if self._started_at else self._last_uptime
        return {
            "executions": self._exec_seq,
            "recoveries": self._recoveries,
            "uptime_s": uptime,
            "running": self._session is not None,
        }


class SandboxUnavailable(RuntimeError):
    """容器不可用（Docker 未启动、镜像缺失、会话崩溃）。"""
