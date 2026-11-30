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

import ast
import hashlib
import logging
import os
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

from .. import audit
from ..charts import ChartMeta, ChartSpecError, load_chart
from ..config import Settings
from ..ingest import StagedFile
from ..trace import TraceSink
from .docker_env import ensure_docker_endpoint
from .kernel import _EMIT_BOOTSTRAP, CleanKernelSession, open_clean_session
from .policy import Finding, scan_code
from .pool import Lease, LeasePool, LeaseTimeout, PoolUnavailable, runtime_configs
from .transfer import TransferError

logger = logging.getLogger(__name__)

DATA_DIR = "/sandbox/data"
WORK_DIR = "/sandbox/work"
OUT_DIR = "/sandbox/out"
# 技能脚本单独放一处：它不是用户数据，换租后要按宿主版本整棵覆盖回容器
SKILLS_DIR = "/sandbox/skills"
# 退出码语义（与 shell 惯例对齐，便于模型理解）
EXIT_OK = 0
EXIT_TIMEOUT = 124
EXIT_SANDBOX_DOWN = 125
EXIT_BLOCKED = 126

# 执行结果的单一状态枚举（规范 §8）。工具回显、trace、审计共用这一条判定，
# 不各自发明映射表：模型看到"资源不足"和运维看到 resource_limit 必须是同一件事。
STATUS_SUCCESS = "success"
STATUS_ERROR = "error"
STATUS_TIMEOUT = "timeout"
STATUS_RESOURCE_LIMIT = "resource_limit"

# 用户代码撞上容器资源上限时，Python 侧报错文本的长相（exit_code 未必能区分：
# MemoryError 是异常、OOM kill 是 137、磁盘满/文件过大是 OSError 的 errno 文案）。
_RESOURCE_LIMIT_MARKERS = (
    "MemoryError",
    "Killed",
    "Out of memory",
    "No space left on device",
    "File too large",
    "Read-only file system",
    "Too many open files",
)


def _file_digest(path: Path) -> str:
    """产物的内容摘要（sha256 前 16 位）；文件缺失返回空串，不让审计因为产物丢了失败。"""
    try:
        hasher = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1 << 20):
                hasher.update(chunk)
        return hasher.hexdigest()[:16]
    except OSError:
        return ""



IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".svg"}


# 容器侧 emit() 打印的登记行；宿主据此拿到"名字 → 值"的确定映射
EMIT_PREFIX = "@@EMIT@@"
_EMIT_LINE = re.compile(rf"^{EMIT_PREFIX} (?P<key>.+?)\t(?P<value>.*)$")


def parse_emits(stdout: str) -> list[tuple[str, Any]]:
    """解析 emit() 的输出行。字面量还原类型，失败就保留原字符串。

    为什么用 stdout 而不是让容器写文件：这是最小改动——不用挂载、不用新目录约定，
    也不依赖模型知道文件路径；而且 emit 的行本来就会出现在模型看到的回显里，
    一条通道两个用途（给模型看、给宿主解析）。
    """
    found: list[tuple[str, Any]] = []
    for line in (stdout or "").splitlines():
        match = _EMIT_LINE.match(line)
        if not match:
            continue
        raw = match.group("value")
        try:
            value: Any = ast.literal_eval(raw)
        except (ValueError, SyntaxError):
            value = raw
        found.append((match.group("key"), value))
    return found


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

    @property
    def digest(self) -> str:
        return _file_digest(self.local_path)

    def as_output(self) -> dict[str, Any]:
        """规范 §8 的 outputs 条目：名字、字节数、内容摘要。"""
        return {"name": self.name, "size": self.size_bytes, "digest": self.digest}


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
    # 模型用 emit() 显式登记的计算结果：(名字, 值)。值由容器里的代码算出，不是模型手写
    emits: list[tuple[str, Any]] = field(default_factory=list)
    note: str | None = None

    @property
    def ok(self) -> bool:
        return self.exit_code == EXIT_OK

    @property
    def status(self) -> str:
        """规范 §8 的四值状态；超时优先于一切，其次成功，再判断是否为资源上限。"""
        if self.timed_out:
            return STATUS_TIMEOUT
        if self.exit_code == EXIT_OK:
            return STATUS_SUCCESS
        if self.exit_code == 137 or any(marker in self.stderr for marker in _RESOURCE_LIMIT_MARKERS):
            return STATUS_RESOURCE_LIMIT
        return STATUS_ERROR

    @property
    def duration_s(self) -> float:
        return round(self.duration_ms / 1000.0, 3)

    @property
    def error(self) -> str | None:
        """失败时的错误摘要（最后一行 stderr，截断）；成功或纯超时为 None。"""
        if self.status in (STATUS_SUCCESS,):
            return None
        text = (self.stderr or "").strip()
        if not text:
            return None
        return text.splitlines()[-1][:300]

    @property
    def outputs(self) -> list[dict[str, Any]]:
        return [artifact.as_output() for artifact in self.artifacts]

    def as_record(self, *, include_output: bool = False, max_chars: int = 4000) -> dict[str, Any]:
        """规范 §8 的单一结果结构。

        stdout/stderr 正文默认不放进结构记录：模型面由 ``render_result`` 的文本协议
        承载、复现面由 trace 的 payload 承载，再复制一份只会让审计日志翻倍。
        需要全量的调用方显式传 ``include_output=True``。
        """
        record: dict[str, Any] = {
            "status": self.status,
            "exit_code": self.exit_code,
            "duration_s": self.duration_s,
            "outputs": self.outputs,
            "error": self.error,
        }
        if include_output:
            record["stdout"] = self.stdout[:max_chars]
            record["stderr"] = self.stderr[:max_chars]
        return record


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


def _clip_head(text: str, limit: int) -> tuple[str, bool]:
    """保留开头，返回 (文本, 是否被截断)。用于代码正文——前几十行足以还原意图。"""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _clip_tail(text: str, limit: int) -> tuple[str, bool]:
    """保留结尾。stdout 的关键数字与 traceback 的关键行都在末尾。"""
    if limit <= 0:
        return "", bool(text)
    if len(text) <= limit:
        return text, False
    return text[-limit:], True


class SandboxRuntime:
    """持有单个会话的沙箱租约。非线程安全的部分已用锁串行化。

    ``pool=None`` 时是"自己拥有容器"的旧模式（CLI 走这条），生命周期与以前一致；
    传入 ``LeasePool`` 时容器从池里租，``close()`` 只归还、不销毁。
    """

    def __init__(
        self,
        settings: Settings,
        workspace_dir: Path,
        tracer: TraceSink,
        *,
        pool: LeasePool | None = None,
    ) -> None:
        self._settings = settings
        self._workspace = workspace_dir
        self._artifacts_dir = workspace_dir / "artifacts"
        self._tracer = tracer
        self._pool = pool
        self._lease: Lease | None = None
        self._session_id = workspace_dir.name
        self._upload_source: dict[str, StagedFile] | None = None
        # 第一次租借不算"变量丢失"，之后每次换代都要告诉模型
        self._ever_leased = False
        self._lease_rotated = False

        self._lock = threading.RLock()
        self._session: InteractiveSandboxSession | None = None
        self._uploaded: dict[str, Path] = {}
        # 宿主副本已丢失的登记文件：不挡执行，但要让 /files 与模型知道它们不可用
        self._missing_uploads: set[str] = set()
        # 容器内的技能文件副本：remote → (size, mtime)。值变了才重拷，也是"被篡改"的判据
        self._skill_files: dict[str, tuple[int, float]] = {}
        self._seen_artifacts: dict[str, tuple[int, float]] = {}
        self._exec_seq = 0
        # 已经注入过 emit() 的那个内核对象；换了内核（重建/重租）就要重新注入
        self._emit_bound_to: object | None = None
        # 本轮登记过的结果：名字 → 值。由 execute_turn 在每轮开始时清空
        self.emits: dict[str, Any] = {}
        self._hard_failures = 0
        self._recoveries = 0
        # 超时后强制换内核的次数（不重建容器）：变量已丢但文件还在
        self._kernel_resets = 0
        self._started_at: float | None = None
        # 产物落盘后的即时回调（Web 层用来边算边推图）；CLI 留空即为无操作
        self.on_artifact: Callable[[Artifact], None] | None = None
        self._last_uptime = 0

    # ------------------------------------------------------------------ 生命周期
    def _runtime_configs(self) -> dict[str, Any]:
        """交给 Docker SDK 的硬约束。与池容器使用同一份定义，避免两处漂移。"""
        return runtime_configs(self._settings)

    def bind_upload_source(self, uploads: dict[str, StagedFile]) -> None:
        """绑定会话的上传清单（唯一事实源），租到容器后据此全量重放。"""
        self._upload_source = uploads

    @property
    def attached(self) -> bool:
        """当前是否真的挂着一个可用容器。

        池模式下不能只看 ``_session``：watchdog / 外部 ``docker rm`` 可能已经销毁
        容器，而运行时手里还留着旧指针。租约不再有效就视为未附着，让上层重新租。
        """
        if self._session is None:
            return False
        if self._pool is None:
            return True
        return self._pool.is_live(self._lease)

    def ensure_attached(
        self,
        *,
        timeout_s: float | None = None,
        on_wait: Callable[[Any], None] | None = None,
    ) -> None:
        with self._lock:
            if self.attached:
                self._touch_lease_unlocked()
                return
            if self._session is not None or self._lease is not None:
                # 容器已被回收但指针还在：先清干净，否则会在死容器上继续执行
                self._detach_unlocked(discard=True)
            if self._pool is None:
                self._start_unlocked()
                return
            self._attach_unlocked(timeout_s=timeout_s, on_wait=on_wait)

    def _attach_unlocked(
        self,
        *,
        timeout_s: float | None = None,
        on_wait: Callable[[Any], None] | None = None,
    ) -> None:
        """从池里租一个容器，挂上干净内核，并重放已登记的文件。"""
        assert self._pool is not None
        started = time.perf_counter()
        try:
            lease = self._pool.acquire(self._session_id, timeout_s=timeout_s, on_wait=on_wait)
        except LeaseTimeout:
            raise  # 排队超时要让上层区分"池满"与"池坏了"
        except PoolUnavailable as exc:
            raise SandboxUnavailable(str(exc)) from exc

        self._lease = lease
        self._session = None
        try:
            # 全新容器（一次性模式下总是如此）无需清理；复用容器才重启 + 清目录
            self._session = open_clean_session(self._settings, lease.container_id, reset=lease.reused)
            # 下面几项是"容器作用域"状态：换了容器必须清零，否则会串文件、串产物、漏回传
            self._uploaded.clear()
            self._missing_uploads.clear()
            self._skill_files.clear()
            self._seen_artifacts.clear()
            self._ensure_dirs()
            self._replay_uploads()
        except Exception as exc:
            # 任何一步失败都不能留下"已附着但目录没建/文件没重放"的半状态
            self._lease_rotated = False
            self._detach_unlocked(discard=True)
            self._tracer.event("sandbox_attach_failed", container=lease.short_id, error=repr(exc))
            raise SandboxUnavailable(f"沙箱容器不可用：{_redact(str(exc))}") from exc

        self._lease_rotated = self._ever_leased
        self._ever_leased = True
        self._hard_failures = 0
        self._started_at = time.time()
        elapsed = round((time.perf_counter() - started) * 1000)
        self._tracer.event("lease_acquired", container=lease.short_id, duration_ms=elapsed)
        logger.info("会话 %s 已挂上容器 %s（%d ms）", self._session_id, lease.short_id, elapsed)

    def start(self) -> None:
        with self._lock:
            if self._pool is not None:
                if not self.attached:
                    if self._session is not None or self._lease is not None:
                        self._detach_unlocked(discard=True)
                    self._attach_unlocked()
                return
            self._start_unlocked()

    def _start_unlocked(self) -> None:
        if self._session is not None:
            return
        ensure_docker_endpoint()
        started = time.perf_counter()
        # 用 CleanKernelSession 而不是上游类：上游的 `_upload_runner_script` 走
        # put_archive，`read_only` 根文件系统下会因"没有可写层"直接 400
        # （ADR-033）；本类的覆写版本走 exec，新容器不需要 reset。
        session = CleanKernelSession(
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
        session._reset_on_open = False  # type: ignore[attr-defined] - 新容器没有上一租户状态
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
        self._session.execute_command(
            f"mkdir -p {DATA_DIR} {WORK_DIR} {OUT_DIR} {SKILLS_DIR}"
        )

    def close(self) -> None:
        with self._lock:
            self._detach_unlocked(discard=False)

    def _detach_unlocked(self, *, discard: bool) -> None:
        """断开内核并归还容器。销毁权属于池，运行时不删容器。"""
        session, lease = self._session, self._lease
        if session is None and lease is None:
            return
        self._session = None
        self._lease = None
        try:
            if session is not None:
                session.close()  # 交互层 close 会先 SIGTERM runner，再只断开连接
        except Exception:  # noqa: BLE001 - 关闭阶段不应再抛错影响退出
            logger.debug("关闭沙箱会话时出错", exc_info=True)
        finally:
            self._tracer.event("sandbox_close", executions=self._exec_seq, recoveries=self._recoveries)
            if self._started_at:
                self._last_uptime = int(time.time() - self._started_at)
            self._started_at = None
            self._uploaded.clear()
            self._missing_uploads.clear()
            self._skill_files.clear()
            self._seen_artifacts.clear()
        if lease is not None and self._pool is not None:
            if discard or lease.dead:
                self._pool.discard(lease)
            else:
                self._pool.release(lease)

    def release_lease(self) -> None:
        """空闲归还：会话对象保留，下一轮再租。"""
        self.close()

    def reset(self) -> None:
        """显式重建：内存状态清空，已上传文件自动重放。"""
        with self._lock:
            if self._pool is not None:
                self._detach_unlocked(discard=True)
                self.ensure_attached()
                return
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
            expected = self._copy_upload(host_path, remote)
            self._tracer.event("upload", filename=name, remote=remote, size=expected, sha256=sha256[:16])
            return RemoteFile(name=name, remote_path=remote, size_bytes=expected, sha256=sha256)

    def _copy_upload(self, host_path: Path, remote: str) -> int:
        """拷贝 + 字节数校验 + 记账。调用方必须持有锁且已有会话。"""
        assert self._session is not None
        try:
            self._copy_to_runtime(host_path, remote)
            stat = self._session.execute_command(f"stat -c %s {shlex.quote(remote)}")
        except (SandboxError, DockerException, TransferError) as exc:
            raise SandboxUnavailable(f"上传失败：{exc}") from exc

        actual = int((stat.stdout or "0").strip() or 0)
        expected = host_path.stat().st_size
        if actual != expected:
            msg = f"上传校验失败：期望 {expected} 字节，容器内实际 {actual} 字节"
            raise SandboxUnavailable(msg)
        self._uploaded[remote] = host_path
        return expected

    def _copy_to_runtime(self, host_path: Path, remote: str) -> None:
        """把宿主文件写进容器：走 exec 的 stdin，不依赖可写层。

        早先的做法是 ``put_archive`` + 层内中转目录，有两个硬限制：归档 API 看不见 tmpfs
        挂载点，且 ``read_only`` 根文件系统下没有可写层可中转。改成由容器用户执行
        ``cat > 远程路径`` 后从 stdin 喂字节后，两个限制一起消失，落盘属主就是容器用户，
        也不再需要 chmod 宿主文件（ADR-033）。
        """
        assert self._session is not None
        self._session.write_file(remote, host_path)

    def _read_container_file(self, remote: str, local: Path) -> None:
        """把容器里的文件读回宿主：走 exec 的 stdout，不依赖可写层。

        读到的字节先写同名 ``.part`` 再 ``os.replace`` 原子替换，避免半截文件被并发读到
        （产物推送与列表可能同时发生）。``read_only`` 根文件系统下同样可用（ADR-033）。
        """
        assert self._session is not None
        data = self._session.read_file(remote)
        part = local.with_name(local.name + ".part")
        part.write_bytes(data)
        os.replace(part, local)

    def sync_uploads(self, uploads: dict[str, StagedFile] | None = None) -> list[str]:
        """把会话登记过、但还没进容器的文件补齐（幂等）。

        宿主副本已丢失的登记项只记账、不拷贝：``/files`` 会把它标成不可用，
        由用户在界面上重新上传；这里不能因为一个旧登记就让整轮起不来。
        """
        source = uploads if uploads is not None else (self._upload_source or {})
        with self._lock:
            self._require_session()
            synced: list[str] = []
            for name, staged in source.items():
                remote = f"{DATA_DIR}/{name}"
                if remote in self._uploaded:
                    continue
                if not staged.host_path.is_file():
                    self._missing_uploads.add(name)
                    self._tracer.event("replay_missing", name=name)
                    continue
                try:
                    self._copy_upload(staged.host_path, remote)
                except FileNotFoundError:
                    # 检查与拷贝之间宿主副本被清理：按“已丢失”处理，不挡这一轮
                    self._missing_uploads.add(name)
                    self._tracer.event("replay_missing", name=name)
                    continue
                except SandboxUnavailable:
                    raise
                self._missing_uploads.discard(name)
                synced.append(name)
            if synced:
                self._tracer.event("upload_replay", files=synced)
            return synced

    def remove_upload(self, name: str) -> None:
        """把已上传文件从容器里删掉。

        宿主 ``data/`` 里的副本**不动**：它按「文件名 + 内容哈希」跨会话去重复用
        （见 ``ingest.stage_file``），删掉会连带毁掉别的会话正在用的同一份数据。
        这里只保证「本会话容器里不再有它」，下一轮重租也不会再拷回去。
        """
        remote = f"{DATA_DIR}/{name}"
        with self._lock:
            # 先销账再删文件：顺序反过来的话，删的过程中换租会被 sync_uploads 重新拷回
            self._uploaded.pop(remote, None)
            if not self.attached:
                return  # 没租到容器，本来就没有副本
            self._touch_lease_unlocked()
            try:
                self._session.execute_command(f"rm -f {shlex.quote(remote)}")  # type: ignore[union-attr]
            except (SandboxError, DockerException) as exc:
                raise SandboxUnavailable(f"移除文件失败：{exc}") from exc
            self._tracer.event("upload_removed", filename=name, remote=remote)

    def sync_skills(self, skills: list[Any] | None = None) -> list[str]:
        """把技能脚本与参考文件重放进容器（幂等）。

        容器内的 ``/sandbox/skills`` 一律当作「可丢弃的缓存」：换租会丢、复用模式下
        上一个租户还可能改它。所以判据是 (size, mtime) 指纹，不一致就按宿主版本覆盖回去。
        """
        if not self._settings.skills_enabled:
            return []
        if skills is None:
            from ..skills import scan_skills

            skills = scan_skills(self._settings)
        if not skills:
            return []

        with self._lock:
            if not self.attached:
                return []
            self._touch_lease_unlocked()
            pending: list[tuple[Path, str, tuple[int, float]]] = []
            for skill in skills:
                for sub in ("scripts", "references"):
                    base = skill.root / sub
                    if not base.is_dir():
                        continue
                    for host in sorted(base.rglob("*")):
                        if not host.is_file():
                            continue
                        # 跳过宿主测试/运行产生的缓存；它们既不是技能源码，也可能导致容器里
                        # 出现与源文件不一致的旧字节码。
                        if "__pycache__" in host.parts or host.suffix == ".pyc":
                            continue
                        relative = host.relative_to(skill.root).as_posix()
                        remote = f"{SKILLS_DIR}/{skill.name}/{relative}"
                        stat = host.stat()
                        fingerprint = (stat.st_size, stat.st_mtime)
                        if self._skill_files.get(remote) == fingerprint:
                            continue
                        pending.append((host, remote, fingerprint))
            if not pending:
                return []

            # 容器里的子目录不会自动出现（put_archive 只认已存在的父目录），先一次性建齐：
            # 少了这一步，拷贝会 404，模型看到的是"脚本不存在"，然后开始瞎猜路径。
            directories = sorted({remote.rsplit("/", 1)[0] for _, remote, _ in pending})
            try:
                self._session.execute_command("mkdir -p " + " ".join(shlex.quote(item) for item in directories))
            except Exception as exc:  # noqa: BLE001
                logger.warning("创建技能目录失败：%s", exc)
                self._tracer.event("skill_mkdir_failed", error=repr(exc))
                return []

            synced: list[str] = []
            for host, remote, fingerprint in pending:
                try:
                    self._copy_to_runtime(host, remote)
                except Exception as exc:  # noqa: BLE001 - 单个文件失败不该让整轮不可用
                    logger.warning("同步技能文件失败 %s: %s", remote, exc)
                    self._tracer.event("skill_sync_failed", remote=remote, error=repr(exc))
                    continue
                self._skill_files[remote] = fingerprint
                synced.append(remote)
            if synced:
                self._tracer.event("skill_sync", files=synced)
            return synced

    def _replay_skills(self) -> None:
        """换租/重建后重放技能。失败只告警：模型仍能读技能正文，只是暂时跑不了脚本。"""
        try:
            self.sync_skills()
        except SandboxUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("重放技能失败：%s", exc)
            self._tracer.event("skill_replay_failed", error=repr(exc))

    def _replay_uploads(self) -> None:
        """租到新容器后重放文件；失败要显式记录，不能假装数据还在。"""
        assert self._session is not None
        if self._upload_source is None:
            for remote, host in list(self._uploaded.items()):
                try:
                    self._copy_to_runtime(host, remote)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("重放上传文件失败 %s: %s", remote, exc)
                    self._tracer.event("replay_failed", remote=remote, error=repr(exc))
        else:
            for name, staged in list(self._upload_source.items()):
                remote = f"{DATA_DIR}/{name}"
                if not staged.host_path.is_file():
                    # 宿主副本已丢：容器里补不回来，交给 /files 标记“需要重新上传”
                    self._missing_uploads.add(name)
                    self._tracer.event("replay_missing", name=name)
                    continue
                try:
                    self._copy_to_runtime(staged.host_path, remote)
                    self._uploaded[remote] = staged.host_path
                    self._missing_uploads.discard(name)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("重放上传文件失败 %s: %s", remote, exc)
                    self._tracer.event("replay_failed", remote=remote, error=repr(exc))
        # 技能文件与上传文件同属"换容器就必须补回来"的东西，跟着这里一起重放
        self._replay_skills()

    def list_files(self) -> str:
        """列出容器内文件；遇到容器失效时自愈并重试一次。

        这条路径没有 ``execute`` 那样的外层重试：容器如果在 ``ensure_runtime``
        之后、工具调用之前被回收，必须在这里自己发现并换租，否则
        ``docker.errors.NotFound`` 会一路冒到 ToolNode 把整轮打断。
        """
        with self._lock:
            try:
                return self._list_files_unlocked()
            except (SandboxUnavailable, SandboxError, DockerException) as exc:
                logger.warning("读取沙箱文件列表失败，尝试重建容器：%s", exc)
                if not self._recover():
                    raise SandboxUnavailable(f"读取沙箱文件列表失败：{_redact(str(exc))}") from exc
                try:
                    return self._list_files_unlocked()
                except (SandboxUnavailable, SandboxError, DockerException) as retry_exc:
                    raise SandboxUnavailable(
                        f"读取沙箱文件列表失败：{_redact(str(retry_exc))}"
                    ) from retry_exc

    def _list_files_unlocked(self) -> str:
        self._require_session()
        # 注意：llm-sandbox 的 execute_command 不做 shell 解析，管道/重定向都会被当成参数，
        # 所以这里只用 find 的 -printf，排序放到 Python 侧做。
        cmd = f"find {DATA_DIR} {WORK_DIR} {OUT_DIR} -type f -printf '%p\\t%s\\t%TY-%Tm-%Td %TH:%TM\\n'"
        result = self._session.execute_command(cmd)  # type: ignore[union-attr]
        lines = sorted((result.stdout or "").strip().splitlines())
        return "\n".join(lines)

    @property
    def missing_uploads(self) -> frozenset[str]:
        """宿主副本已丢失、当前无法重放到容器的登记文件名。"""
        with self._lock:
            return frozenset(self._missing_uploads)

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
                result = ExecResult(
                    exec_id=exec_id,
                    exit_code=EXIT_BLOCKED,
                    stdout="",
                    stderr=scan.as_feedback(),
                    duration_ms=0,
                    blocked=True,
                    findings=scan.findings,
                )
                self._audit_exec(result, purpose)
                return result

            try:
                self._require_session()
            except SandboxUnavailable:
                recovered = self._recover()
                if not recovered:
                    result = ExecResult(
                        exec_id=exec_id,
                        exit_code=EXIT_SANDBOX_DOWN,
                        stdout="",
                        stderr="沙箱当前不可用，且自动重建失败。请检查 Docker 是否运行、镜像是否存在。",
                        duration_ms=0,
                    )
                    self._audit_exec(result, purpose)
                    return result

            # 注入耗时不计入 cell_timeout：它是内核初始化，不是用户代码
            self._ensure_emit()
            started = time.perf_counter()
            recovered = False
            try:
                output = self._session.run(code, timeout=self._settings.cell_timeout_s)  # type: ignore[union-attr]
                duration = int((time.perf_counter() - started) * 1000)
                self._hard_failures = 0
                for key, value in parse_emits(output.stdout or ""):
                    self.emits[key] = value
                report = self._sync_artifacts()
                result = ExecResult(
                    exec_id=exec_id,
                    exit_code=output.exit_code,
                    stdout=output.stdout or "",
                    stderr=output.stderr or "",
                    duration_ms=duration,
                    findings=scan.warnings,
                    emits=parse_emits(output.stdout or ""),
                    artifacts=report.artifacts,
                    charts=report.charts,
                    chart_errors=report.errors,
                )
                self._log_exec(result, code, purpose)
                return self._apply_lease_note(result)

            except SandboxTimeoutError as exc:
                duration = int((time.perf_counter() - started) * 1000)
                self._hard_failures += 1
                kernel_reset = self._reset_kernel_if_stuck()
                healthy = self._probe()
                recovered = False
                if not healthy:
                    recovered = self._recover()
                if kernel_reset:
                    self._kernel_resets += 1
                self._tracer.event(
                    "exec_timeout",
                    exec_id=exec_id,
                    purpose=purpose,
                    status=STATUS_TIMEOUT,
                    duration_ms=duration,
                    duration_s=round(duration / 1000.0, 3),
                    recovered=recovered,
                    kernel_reset=kernel_reset,
                )
                stderr_lines = [
                    f"执行超时（>{self._settings.cell_timeout_s}s），内核已发送中断并收割了残留子进程。",
                ]
                if kernel_reset:
                    stderr_lines.append(
                        "内核在中断后仍无响应，已强制重启内核：之前的 Python 变量全部丢失，文件与产物仍在。"
                    )
                stderr_lines.append(f"原始异常：{exc}")
                stderr_lines.append("建议：先对数据采样（如 df.head(1000)）或用 groupby 聚合，避免全量逐行循环。")
                result = ExecResult(
                    exec_id=exec_id,
                    exit_code=EXIT_TIMEOUT,
                    stdout="",
                    stderr="\n".join(stderr_lines),
                    duration_ms=duration,
                    timed_out=True,
                    recovered=recovered or kernel_reset,
                    note=None
                    if kernel_reset
                    else ("超时后内核可能残留未完成状态，必要时用更小的数据集重试。" if healthy else None),
                )
                self._audit_exec(result, purpose)
                return result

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
                result = ExecResult(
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
                self._audit_exec(result, purpose)
                return result

    def _ensure_emit(self) -> None:
        """把 emit() 注入内核，每个内核一次。

        必须在**首次真正执行时**做，不能在 ``open()`` 之后立刻做：那时 runner 还没开始轮询
        命令目录，写入的 cell 会被静默丢弃（实测返回 exit=0 但什么都没执行）。
        用内核对象的身份做标记，重建或重租之后自动重新注入。
        """
        if self._session is None or self._emit_bound_to is self._session:
            return
        try:
            self._session.run(_EMIT_BOOTSTRAP)
            self._emit_bound_to = self._session
        except Exception as exc:  # noqa: BLE001 - 注入失败只降级，不阻塞执行
            logger.warning("emit 注入失败（本轮按无 emit 处理）：%s", exc)

    def _touch_lease_unlocked(self) -> None:
        """刷新租约心跳：所有碰容器的操作都算“还在用”，避免被 watchdog 误杀。"""
        if self._pool is not None and self._lease is not None and self._session is not None:
            self._pool.touch(self._lease)

    def _require_session(self) -> None:
        if self._pool is not None and self._session is not None and not self.attached:
            # 容器已被 watchdog / 外部删除：先清掉悬空指针，让调用方走重建路径
            self._detach_unlocked(discard=True)
            raise SandboxUnavailable("沙箱租约已失效（容器可能已被回收），需要重新获取容器")
        if self._session is None:
            if self._pool is not None:
                # 池模式下绝不隐式建容器：否则会绕过池，池容量与回收全部失效
                raise SandboxUnavailable("沙箱租约已释放，需要重新获取容器")
            self._start_unlocked()
        self._touch_lease_unlocked()
        if self._hard_failures >= 2:
            raise SandboxUnavailable("连续失败次数过多")

    def _apply_lease_note(self, result: ExecResult) -> ExecResult:
        """租约换代后的第一次执行，明确告诉模型变量已不在。"""
        if not self._lease_rotated:
            return result
        self._lease_rotated = False
        message = (
            "本轮已重新分配沙箱容器（上一个已归还池），之前的 Python 变量已丢失；"
            "已上传文件已自动重放，请重新从 /sandbox/data 读取，不要假设旧变量仍存在。"
        )
        result.note = f"{result.note}\n{message}" if result.note else message
        return result

    def _reset_kernel_if_stuck(self, *, probe_timeout_s: float = 3.0) -> bool:
        """超时后确认内核还能不能干活；卡死就换内核，而不是重建整个容器。

        SIGINT 只能打断纯 Python 代码：``subprocess.run(["sleep", 300])``、
        C 扩展里的死循环都收不到，runner 会一直忙在超时那一轮里，之后所有
        ``run()`` 继续排队超时。这里用一次最小执行探活；失败就让内核层重置
        （约 0.2s，变量丢失但文件都在）。重置也失败返回 False，由调用方兜底
        走 ``_recover()``（重建容器）。
        """
        if self._session is None:
            return False
        probe = None
        try:
            probe = self._session.run("pass", timeout=probe_timeout_s)
        except Exception as exc:  # noqa: BLE001 - 探活超时/异常都按不可用处理
            logger.warning("超时后探活内核失败：%s", _redact(str(exc), 120))
        if probe is not None and probe.exit_code == 0:
            return False
        reset = getattr(self._session, "reset_kernel", None)
        if reset is None:  # pragma: no cover - 非 CleanKernelSession 不该出现
            return False
        try:
            ok = bool(reset())
        except Exception as exc:  # noqa: BLE001
            logger.warning("重置内核失败：%s", exc)
            return False
        if ok:
            # 新内核的命名空间是空的：emit() 必须重新注入
            self._emit_bound_to = None
        return ok

    def _probe(self) -> bool:
        """轻量探活：内核是否还能响应。"""
        try:
            result = self._session.execute_command("echo alive")  # type: ignore[union-attr]
            return "alive" in (result.stdout or "")
        except Exception:  # noqa: BLE001
            return False

    def _recover(self) -> bool:
        """丢弃当前容器并换一个新的，然后重放文件。失败返回 False，由调用方降级。"""
        self._tracer.event("sandbox_recover_start")
        try:
            if self._pool is not None:
                self._detach_unlocked(discard=True)
                self._attach_unlocked(timeout_s=0)  # 自愈不排队：拿不到就诚实报错
            else:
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
        fields: dict[str, Any] = {
            "exec_id": result.exec_id,
            "purpose": purpose,
            "status": result.status,
            "exit_code": result.exit_code,
            "duration_ms": result.duration_ms,
            "duration_s": result.duration_s,
            "code_sha": hashlib.sha256(code.encode("utf-8")).hexdigest()[:16],
            "code_chars": len(code),
            "stdout_chars": len(result.stdout),
            "stderr_chars": len(result.stderr),
            "outputs": result.outputs,
            "artifacts": [a.name for a in result.artifacts],
            "emits": [key for key, _ in result.emits],
            "warnings": [f.rule for f in result.findings],
        }
        if result.error:
            fields["error"] = result.error
        # 代码正文与 stdout 是"事后能复现"的唯一依据；哈希只能证明同一份代码，证明不了它算了什么。
        # 开关默认开，因为关掉之后轨迹就退化成计数器，评估与复核都无从谈起。
        if self._settings.trace_payload:
            code_text, code_cut = _clip_head(code, self._settings.trace_code_chars)
            stdout_text, stdout_cut = _clip_tail(result.stdout, self._settings.trace_stdout_chars)
            fields["code"] = code_text
            fields["code_truncated"] = code_cut
            fields["stdout_tail"] = stdout_text
            fields["stdout_truncated"] = stdout_cut
        self._tracer.event("exec", **fields)
        self._audit_exec(result, purpose)

    def _audit_exec(self, result: ExecResult, purpose: str) -> None:
        """执行类审计：只记状态与计量，不记代码与输出正文（正文在 trace 里）。"""
        audit.audit_event(
            "executed",
            session_id=self._session_id,
            exec_id=result.exec_id,
            status=result.status,
            exit_code=result.exit_code,
            duration_s=result.duration_s,
            outputs=[a.name for a in result.artifacts],
            purpose=purpose[:120],
            recovered=result.recovered,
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
                self._read_container_file(remote, local)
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
        lease = self._lease
        return {
            "executions": self._exec_seq,
            "recoveries": self._recoveries,
            "kernel_resets": self._kernel_resets,
            "uptime_s": uptime,
            "running": self.attached,
            "skills": len(self._skill_files),
            "lease": None
            if lease is None
            else {
                "token": lease.token[:8],
                "container": lease.short_id,
                "held_s": int(time.time() - lease.acquired_at),
            },
        }


class SandboxUnavailable(RuntimeError):
    """容器不可用（Docker 未启动、镜像缺失、会话崩溃）。"""
