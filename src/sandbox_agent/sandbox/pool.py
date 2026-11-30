"""容器池与会话租约。

分层职责：

- ``llm_sandbox.pool`` 负责**容器**的创建、预热、健康检查与回收；
- 这一层负责**租约**：谁在用哪个容器、排队多久、什么时候归还、脏容器怎么销毁；
- 内核的干净与否则交给 ``kernel.CleanKernelSession``。

池里只放容器、不放 session——``InteractiveSandboxSession`` 与容器是一对一绑定的，
每次租借现场新建一个会话对象，租借结束就 ``close()``（只断开，不删容器）。
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from docker.errors import NotFound
from docker.types import Ulimit
from llm_sandbox.const import SandboxBackend
from llm_sandbox.pool import (
    ExhaustionStrategy,
    PoolClosedError,
    PoolConfig,
    PoolExhaustedError,
    create_pool_manager,
)

from ..config import Settings
from .docker_env import ensure_docker_endpoint

logger = logging.getLogger(__name__)

# 本方案依赖的上游私有成员（0.3.46）。升级 llm-sandbox 后必须重新校验。
_REQUIRED_PRIVATE = ("_destroy_container", "_lock", "_pool")

# 排队轮询间隔：比 Condition.wait 多花一点 CPU，换来"每请求超时 + 进度回调 + 压力回收"
_POLL_INTERVAL_S = 0.2
_NOTICE_INTERVAL_S = 2.0
_PRESSURE_INTERVAL_S = 1.0
_WATCHDOG_INTERVAL_S = 15.0
# 每轮重试销毁多少容器：失败时容器仍在宿主上，一次全试会拖慢看门狗
_DESTROY_RETRY_BATCH = 8


class PoolUnavailable(RuntimeError):
    """池不可用（Docker 未启动、版本不兼容、正在关闭）。"""


class LeaseTimeout(PoolUnavailable):
    """排队超时：池满且等待超过上限。"""


#: 容器内的执行用户。镜像 ``docker/Dockerfile`` 里 useradd 出来的账号（uid 1000）。
#: 上游 llm-sandbox 建容器时硬编码 ``"user": "root"``，紧接着 ``container_config.update(runtime_configs)``，
#: 所以这里传的值会覆盖它——不需要改上游源码，也不需要子类化。
CONTAINER_USER = "sandbox"


def _memory_tmpfs(settings: Settings) -> dict[str, str]:
    """把 ``/sandbox/{data,work,out}`` 挂成有容量上限的 tmpfs。

    容器的可写层本身没有配额：一段 ``df.to_csv("/sandbox/work/x.csv")`` 或一次把
    目录复制两遍就能把宿主磁盘写满，而磁盘耗尽会同时影响同机所有租户。tmpfs 的容量
    在这里由配置派生，写超就 ENOSPC——代价是这些目录计入 cgroup 内存（``mem_limit``
    默认因此抬到 3g），并且容器 restart 后内容清空（与 reset 语义一致）。

    ``data`` 的容量跟上传配额联动，避免合法上传被挡在门外；``mode=1777`` 是必要的：
    tmpfs 的挂载点会覆盖镜像里那几个目录的属主/权限，不给写位 uid 1000 就没法写。
    """
    data_mb = max(settings.tmpfs_data_mb, 2 * settings.max_upload_mb)
    flags = "rw,nosuid,nodev,mode=1777"
    aux_mb = settings.tmpfs_aux_mb
    return {
        "/tmp": "rw,nosuid,size=128m",
        "/sandbox/data": f"{flags},size={data_mb}m",
        "/sandbox/work": f"{flags},size={settings.tmpfs_work_mb}m",
        "/sandbox/out": f"{flags},size={settings.tmpfs_out_mb}m",
        # 根文件系统只读后（ADR-033），所有"运行时需要写"的位置都得是 tmpfs：
        # 内核通道、状态、技能、matplotlib/pip 缓存、home，都是容器用户要写的。
        "/sandbox/state": f"{flags},size={aux_mb}m",
        "/sandbox/skills": f"{flags},size={aux_mb}m",
        "/sandbox/.interactive": f"{flags},size={aux_mb}m",
        "/sandbox/.cache": f"{flags},size={aux_mb}m",
        "/sandbox/.sandbox-pip-cache": f"{flags},size=32m",
        "/home/sandbox": f"{flags},size={aux_mb}m",
    }


def _ulimits(settings: Settings) -> list[Ulimit]:
    """``fsize`` 兜住「一个文件写爆磁盘」，``nofile`` 兜住句柄泄漏。

    这两个值都不受 tmpfs 容量保护（``/tmp``、可写层仍是自由空间），所以单列。
    """
    fsize = settings.fsize_limit_mb * 1024 * 1024
    return [
        Ulimit(name="fsize", soft=fsize, hard=fsize),
        Ulimit(name="nofile", soft=settings.nofile_limit, hard=settings.nofile_limit),
    ]


def runtime_configs(
    settings: Settings,
    *,
    pooled: bool = False,
    instance_id: str | None = None,
) -> dict[str, Any]:
    """交给 Docker SDK 的硬约束。这是真正的隔离边界，池容器与会话容器必须一致。

    关于执行身份：上游把容器用户硬编码为 root，这里覆盖成镜像里的非 root 账号。
    切到 uid 1000 后 ``cap_drop: ALL`` 就够用了，不再需要 ``DAC_OVERRIDE`` 去绕过
    属主为 uid 1000 的目录权限位（ADR-005 的前提随之失效，见 ADR-027）。
    配套改动：上传文件放宽到 0644、runner 脚本由容器用户自己写（见 runtime/kernel）。

    关于资源：内存/PID 之外补齐 CPU、swap 与磁盘三维（ADR-028）。
    ``memswap_limit`` 与 ``mem_limit`` 同额，否则 OOM 会推迟到 swap 耗尽之后；
    ``/sandbox/{data,work,out}`` 用 tmpfs 限容，超限在容器内就是 ENOSPC。

    关于可写性：根文件系统只读，可写处只有 tl;dr 的 tmpfs（业务目录 + 内核通道 +
    缓存 + home）。文件进出容器因此改为 exec 流式传输，见 ADR-033。
    """
    labels = {"sandbox-agent": "runtime"}
    if pooled:
        labels["sandbox-agent.pool"] = "1"
    if instance_id:
        # 每个进程一个实例号：退出时按它清扫本进程创建的容器，不会误伤同机其他实例
        labels["sandbox-agent.instance"] = instance_id
    return {
        "user": CONTAINER_USER,
        "network_mode": settings.network_mode,
        "mem_limit": settings.mem_limit,
        # swap 与内存同额＝实际禁用 swap：容量判断要封顶，不能靠换页把超卖拖成宿主抖动
        "memswap_limit": settings.mem_limit,
        "nano_cpus": int(settings.cpu_limit * 1_000_000_000),
        "pids_limit": settings.pids_limit,
        "ulimits": _ulimits(settings),
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        # 根文件系统只读：唯一可写处是上面列出的 tmpfs。文件进出容器走 exec 的
        # stdin/stdout（ADR-033），不再依赖可写层或 Docker 归档 API。
        "read_only": settings.read_only_rootfs,
        "tmpfs": _memory_tmpfs(settings),
        "init": True,
        "labels": labels,
    }


@dataclass(slots=True)
class WaitInfo:
    """排队进度，用于 SSE 推给前端。"""

    waited_s: float
    timeout_s: float
    in_use: int
    idle: int
    total: int
    max_size: int


@dataclass(slots=True)
class Lease:
    """一次容器租借。会话粘着它，直到空闲归还或池压力回收。"""

    token: str
    container_id: str
    session_id: str
    pooled: Any
    acquired_at: float
    last_active: float
    use_count: int = 0
    dead: bool = False
    reused: bool = False

    def touch(self) -> None:
        self.last_active = time.time()

    @property
    def short_id(self) -> str:
        return self.container_id[:12]


class LeasePool:
    """把上游容器池包成"按会话租借"的接口。"""

    def __init__(
        self,
        settings: Settings,
        *,
        pool: Any | None = None,
        client: Any | None = None,
        instance_id: str | None = None,
    ) -> None:
        self._settings = settings
        self._pool = pool
        self._client = client
        # 实例 id 由 Web 进程传入（与心跳登记同一个），CLI/测试不传时自己生成；
        # 容器标签用它做"幽灵容器"对账的归属键（ADR-029）
        self._instance_id = instance_id or uuid.uuid4().hex[:12]
        self._lock = threading.Lock()
        self._create_lock = threading.Lock()
        self._live: dict[str, Lease] = {}
        self._waiting = 0
        self._closed = False
        self._started = False
        self._pressure: Callable[[], bool] | None = None
        self._watchdog: threading.Thread | None = None
        self._shutdown = threading.Event()
        # 累计计数器（ADR-030）：进程内、只增不减，重启清零；出口是 /api/metrics。
        # 销毁失败会同时进 _destroy_retry，由看门狗/对账周期重试，而不是只 force 一次。
        self._metrics_lock = threading.Lock()
        self._counters: dict[str, int] = {
            "acquire_total": 0,
            "acquire_timeout_total": 0,
            "release_total": 0,
            "reaped_total": 0,
            "destroy_failed_total": 0,
        }
        self._destroy_retry: dict[str, Lease] = {}
        self._last_destroy_error: str | None = None

    # ------------------------------------------------------------------ 生命周期
    def start(self) -> None:
        """建池并启动后台线程。失败只记日志，不阻断服务启动。"""
        with self._lock:
            if self._started or self._closed:
                return
            self._started = True
        try:
            self._ensure_pool()
        except Exception as exc:  # noqa: BLE001 - Docker 没起来也要能开服务
            logger.error("容器池启动失败：%s", exc)
            with self._lock:
                self._started = False
            return
        self._watchdog = threading.Thread(target=self._watchdog_loop, name="lease-watchdog", daemon=True)
        self._watchdog.start()
        logger.info(
            "容器池已就绪（size=%d，prewarm=%d，标签 sandbox-agent.pool=1）",
            self._settings.pool_size,
            self._settings.pool_prewarm,
        )

    def close(self) -> None:
        """关闭池：销毁全部容器（含在执行中的）。必须放在停流量之后调用。"""
        with self._lock:
            self._closed = True
            self._started = False
            pool, self._pool = self._pool, None
            self._live.clear()
        self._shutdown.set()
        if pool is not None:
            try:
                pool.close()
            except Exception:  # noqa: BLE001
                logger.warning("关闭容器池时出错", exc_info=True)
        # 兜底：上游在并发边界上偶尔会丢引用，按实例标签再扫一遍，确保不留容器
        self.retry_destroy_pending()
        self._sweep_orphans()

    def _sweep_orphans(self) -> None:
        """删除本进程创建、但已不在池记录里的容器。"""
        client = self._client
        if client is None:
            return
        try:
            leftovers = client.containers.list(
                all=True, filters={"label": f"sandbox-agent.instance={self._instance_id}"}
            )
        except Exception:  # noqa: BLE001 - Docker 已停也不该影响退出
            logger.debug("清扫遗留容器失败", exc_info=True)
            return
        for container in leftovers:
            try:
                container.remove(force=True)
            except Exception:  # noqa: BLE001
                self._bump("destroy_failed_total")
                logger.warning(
                    "删除遗留容器失败 %s（已计入 destroy_failed_total）",
                    getattr(container, "id", "?"),
                    exc_info=True,
                )
        if leftovers:
            logger.info("退出清扫：删除本进程遗留容器 %d 个", len(leftovers))

    def _ensure_pool(self) -> Any:
        with self._create_lock:
            if self._closed:
                raise PoolUnavailable("容器池已关闭")
            if self._pool is None:
                ensure_docker_endpoint()
                import docker

                client = self._client or docker.from_env()
                self._client = client
                logger.info(
                    "容器池：workers=%d，本进程 max=%d prewarm=%d（总配额 POOL_SIZE=%d，ADR-035）",
                    max(1, self._settings.workers),
                    self._max_per_worker(),
                    self._prewarm_per_worker(),
                    self._settings.pool_size,
                )
                self._pool = create_pool_manager(
                    client=client,
                    backend=SandboxBackend.DOCKER,
                    config=self._pool_config(),
                    lang="python",
                    image=self._settings.image,
                    runtime_configs=runtime_configs(
                        self._settings, pooled=True, instance_id=self._instance_id
                    ),
                    keep_template=True,  # 别在归还时把镜像删掉
                    verbose=False,
                    skip_environment_setup=True,  # 镜像已含 venv 与全部依赖
                    execution_timeout=self._settings.cell_timeout_s,
                )
            self._check_upstream(self._pool)
            return self._pool

    def _max_per_worker(self) -> int:
        """每进程的池容量：``--workers N`` 时按 WORKERS 均分，总容量≈POOL_SIZE（ADR-035）。"""
        workers = max(1, self._settings.workers)
        # ceil(pool_size / workers)，保证「12/5」不会变成每个 worker 只有 2 个（合计 10）
        return max(1, -(-self._settings.pool_size // workers))

    def _prewarm_per_worker(self) -> int:
        return min(self._settings.pool_prewarm, self._max_per_worker())

    def _pool_config(self) -> PoolConfig:
        max_size = self._max_per_worker()
        prewarm = self._prewarm_per_worker()
        return PoolConfig(
            max_pool_size=max_size,
            min_pool_size=prewarm,
            # 长驻池：上游默认空闲 5 分钟 / 存活 1 小时就会销毁容器，必须关掉
            idle_timeout=None,
            max_container_lifetime=None,
            # 每次租借都会重启 + 清目录；这里再兜一层：复用 N 次后换新容器，
            # 因为 venv 必须保留（离线装不回来），只有换容器能清掉写进 venv 的东西。
            max_container_uses=self._settings.pool_reuse_limit,
            health_check_interval=60.0,
            # 排队自己实现：需要"每请求超时 + 进度回调 + 压力回收"，上游 WAIT 只有一个全局超时
            exhaustion_strategy=ExhaustionStrategy.FAIL_FAST,
            enable_prewarming=prewarm > 0,
        )

    @staticmethod
    def _check_upstream(pool: Any) -> None:
        missing = [name for name in _REQUIRED_PRIVATE if not hasattr(pool, name)]
        if missing:
            raise PoolUnavailable(
                f"llm-sandbox 版本不兼容：缺少 {', '.join(missing)}；本方案基于 0.3.46"
            )

    # ------------------------------------------------------------------ 租借
    def acquire(
        self,
        session_id: str,
        *,
        timeout_s: float | None = None,
        on_wait: Callable[[WaitInfo], None] | None = None,
    ) -> Lease:
        """取一个容器；池满时轮询等待，超时抛 ``LeaseTimeout``。"""
        pool = self._ensure_pool()
        timeout = self._settings.pool_acquire_timeout_s if timeout_s is None else timeout_s
        started = time.monotonic()
        last_notice = last_pressure = -1e9
        with self._lock:
            self._waiting += 1
        try:
            while True:
                try:
                    pooled = pool.acquire()
                except PoolExhaustedError as exc:
                    waited = time.monotonic() - started
                    if on_wait is not None and waited - last_notice >= _NOTICE_INTERVAL_S:
                        last_notice = waited
                        on_wait(self.wait_info(waited, timeout))
                    if self._pressure is not None and waited - last_pressure >= _PRESSURE_INTERVAL_S:
                        last_pressure = waited
                        try:
                            self._pressure()
                        except Exception:  # noqa: BLE001 - 回收失败不能打断等待
                            logger.warning("池压力回收失败", exc_info=True)
                    if waited >= timeout:
                        info = self.wait_info(waited, timeout)
                        self._bump("acquire_timeout_total")
                        raise LeaseTimeout(
                            f"沙箱池已满（{info.in_use}/{info.max_size} 在占用），"
                            f"排队 {timeout:.0f}s 仍未获得容器，请稍后重试"
                        ) from exc
                    time.sleep(_POLL_INTERVAL_S)
                    continue
                except PoolClosedError as exc:
                    raise PoolUnavailable("容器池正在关闭") from exc
                except LeaseTimeout:
                    raise
                except Exception as exc:
                    raise PoolUnavailable(f"申请容器失败：{type(exc).__name__}: {exc}") from exc

                lease = Lease(
                    token=uuid.uuid4().hex,
                    container_id=str(pooled.container_id),
                    session_id=session_id,
                    pooled=pooled,
                    acquired_at=time.time(),
                    last_active=time.time(),
                    reused=getattr(pooled, "use_count", 1) > 1,
                )
                with self._lock:
                    self._live[lease.token] = lease
                self._bump("acquire_total")
                snapshot = self.stats()
                logger.info(
                    "会话 %s 租到容器 %s（占用 %d/%d）",
                    session_id,
                    lease.short_id,
                    snapshot.get("in_use", 0),
                    snapshot.get("max", 0),
                )
                return lease
        finally:
            with self._lock:
                self._waiting = max(0, self._waiting - 1)

    def release(self, lease: Lease, *, discard: bool = False) -> None:
        """归还容器；``discard=True`` 表示容器不可信，直接销毁、绝不回池。"""
        with self._lock:
            known = self._live.pop(lease.token, None)
        if known is None:  # 幂等：重复归还直接忽略
            return
        self._bump("release_total")
        lease.touch()
        # 默认一次性使用：可写层里可能有任何东西（venv、site-packages、/etc…），
        # 逐个清理永远清不干净，只有销毁才能保证下一个会话拿到"从镜像长出来"的容器。
        if discard or lease.dead or not self._settings.pool_reuse_containers:
            self._destroy(lease, dirty=discard or lease.dead)
            return
        pool = self._pool
        if pool is None or self._closed:
            self._destroy(lease)
            return
        try:
            pool.release(lease.pooled)
        except Exception as exc:  # noqa: BLE001
            logger.warning("归还容器 %s 失败，改为销毁：%s", lease.short_id, exc)
            self._destroy(lease)

    def discard(self, lease: Lease) -> None:
        self.release(lease, discard=True)

    def touch(self, lease: Lease) -> None:
        lease.use_count += 1
        lease.touch()

    def is_live(self, lease: Lease | None) -> bool:
        """租约是否仍然有效：未被 watchdog 标记死亡，且仍在池的租约表里。

        运行时的 ``attached`` 用它判断容器是否还归自己：watchdog 销毁容器后
        只会把 lease 从 ``_live`` 摘掉，不会回调运行时，所以不能只看
        ``_session is not None``。
        """
        if lease is None:
            return False
        with self._lock:
            return not lease.dead and self._live.get(lease.token) is lease

    def _destroy(self, lease: Lease, *, dirty: bool = False) -> bool:
        """销毁容器并返回是否成功；失败进重试队列（ADR-030）。

        销毁是"尽力而为"的：它发生在归还路径上，抛异常会把一次正常的轮次结束
        变成 500。所以失败不抛，而是计入 ``destroy_failed_total``、写一条 error
        日志、把容器放进 ``_destroy_retry``，等看门狗/对账下一轮再试——静默吞掉
        才是真问题（幽灵容器的来源）。
        """
        return self._try_destroy(lease, dirty=dirty)

    def _try_destroy(self, lease: Lease, *, dirty: bool = False) -> bool:
        pool = self._pool
        if pool is None:
            return True
        try:
            with pool._lock:
                pool._destroy_container(lease.pooled)
        except NotFound:
            # 容器已被 watchdog / 外部 docker rm 删掉：这不是错误，别再打整段 traceback
            logger.info("容器 %s 已不存在，无需销毁", lease.short_id)
            return True
        except Exception:  # noqa: BLE001
            logger.warning("销毁容器 %s 失败，尝试强制删除", lease.short_id, exc_info=True)
            try:
                lease.pooled.container.remove(force=True)
            except NotFound:
                logger.info("容器 %s 已不存在，无需强制删除", lease.short_id)
                return True
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
                with self._metrics_lock:
                    self._counters["destroy_failed_total"] += 1
                    self._destroy_retry[lease.container_id] = lease
                    self._last_destroy_error = error
                logger.error(
                    "容器 %s 无法销毁（%s），已进入重试队列，下次看门狗/对账会再试",
                    lease.short_id,
                    error,
                )
                return False
        if dirty:
            logger.warning("容器 %s 已销毁（脏租约）", lease.short_id)
        else:
            logger.debug("容器 %s 已销毁（一次性租约）", lease.short_id)
        return True

    def retry_destroy_pending(self) -> int:
        """重试销毁失败队列，返回本轮成功的数量（每轮最多 ``_DESTROY_RETRY_BATCH`` 个）。"""
        with self._metrics_lock:
            pending = list(self._destroy_retry.values())[:_DESTROY_RETRY_BATCH]
        succeeded = 0
        for lease in pending:
            if self._try_destroy(lease):
                with self._metrics_lock:
                    self._destroy_retry.pop(lease.container_id, None)
                succeeded += 1
        if succeeded:
            logger.info("重试销毁成功 %d 个容器", succeeded)
        return succeeded

    def set_pressure_hook(self, hook: Callable[[], bool] | None) -> None:
        """池满时的回收回调：让管理器归还一个空闲会话的容器。"""
        self._pressure = hook

    # ------------------------------------------------------------------ 观测
    def _bump(self, name: str, amount: int = 1) -> None:
        with self._metrics_lock:
            self._counters[name] = self._counters.get(name, 0) + amount

    def metrics(self) -> dict[str, Any]:
        """累计计数器快照（ADR-030）；池状态在 ``stats()`` 里，两者由 /api/metrics 合并。"""
        with self._metrics_lock:
            snapshot: dict[str, Any] = dict(self._counters)
            snapshot["destroy_retry_pending"] = len(self._destroy_retry)
            snapshot["last_destroy_error"] = self._last_destroy_error
        return snapshot

    def wait_info(self, waited_s: float, timeout_s: float) -> WaitInfo:
        stats = self.stats()
        return WaitInfo(
            waited_s=round(waited_s, 1),
            timeout_s=float(timeout_s),
            in_use=int(stats.get("in_use", 0)),
            idle=int(stats.get("idle", 0)),
            total=int(stats.get("total", 0)),
            max_size=int(stats.get("max", self._max_per_worker())),
        )

    def stats(self) -> dict[str, Any]:
        with self._lock:
            waiting = self._waiting
        base: dict[str, Any] = {
            "enabled": True,
            "ready": False,
            "max": self._max_per_worker(),
            "prewarm": self._prewarm_per_worker(),
            # 多 worker 部署时这两个字段说明"总配额被拆成了几份"（ADR-035）
            "workers": max(1, self._settings.workers),
            "configured_max": self._settings.pool_size,
            "total": 0,
            "in_use": 0,
            "idle": 0,
            "waiting": waiting,
            "leases": len(self._live),
        }
        pool = self._pool
        if pool is None:
            return base
        try:
            raw = pool.get_stats()
        except Exception:  # noqa: BLE001 - 指标失败不能影响接口
            return base
        counts = raw.get("state_counts") or {}
        base.update(
            ready=True,
            total=int(raw.get("total_size", 0)),
            in_use=int(counts.get("busy", 0)),
            idle=int(counts.get("idle", 0)),
        )
        return base

    # ------------------------------------------------------------------ 后台
    def reap_stale(self, *, now: float | None = None) -> int:
        """回收"拿着容器但长时间没有心跳"的租约，返回回收数量。

        心跳由运行时在所有容器操作上刷新（执行、列文件、同步上传…），所以这里
        只处理真正卡死的租约。抽成独立方法是为了让单测不需要真的等 10 分钟。
        """
        threshold = max(self._settings.lease_idle_ttl_s, self._settings.cell_timeout_s * 3)
        current = time.time() if now is None else now
        with self._lock:
            stale = [item for item in self._live.values() if current - item.last_active > threshold]
        for lease in stale:
            logger.warning(
                "租约 %s（容器 %s）超过 %ds 无心跳，强制回收",
                lease.token[:8],
                lease.short_id,
                threshold,
            )
            lease.dead = True
            self.release(lease, discard=True)
        if stale:
            self._bump("reaped_total", len(stale))
            # 顺手重试上一轮销毁失败的容器：被回收的容器同样可能删不掉
            self.retry_destroy_pending()
        return len(stale)

    def _watchdog_loop(self) -> None:
        """回收"拿着容器但长时间没有心跳"的租约（线程死亡 / 轮次卡死）。"""
        while not self._shutdown.wait(_WATCHDOG_INTERVAL_S):
            try:
                self.reap_stale()
                self.retry_destroy_pending()
            except Exception:  # noqa: BLE001 - 看门狗不能因为一次异常就退出
                logger.warning("看门狗巡检失败", exc_info=True)
