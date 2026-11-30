"""实例登记与幽灵容器对账（ADR-029）。

WEB 服务启动时在 ``workspace/.instances/<id>.json`` 写心跳；``--cleanup`` 与启动对账
只回收"心跳过期实例"的容器，避免同机另一个实例正在服务的容器被误删（差距分析 P0-5）。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

CONTAINER_FILTER_LABEL = "sandbox-agent=runtime"
INSTANCE_LABEL = "sandbox-agent.instance"
HEARTBEAT_INTERVAL_S = 30.0
# 心跳超过 3 个周期视为死实例：能容忍一次 GC 停顿，又不至于让残留容器活太久
STALE_AFTER_S = 3 * HEARTBEAT_INTERVAL_S
# 没有 instance 标签的只可能是旧版本残留；1h 内不动，避免误删"正在创建"的容器
UNLABELED_MAX_AGE_S = 3600.0
RECONCILE_INTERVAL_S = 300.0


@dataclass
class CleanupReport:
    """一次对账/清理的结果；CLI 输出与日志共用同一份结构。"""

    total: int = 0
    kept_live: int = 0
    removed_dead: int = 0
    removed_unlabeled: int = 0
    failed: int = 0
    dry_run: bool = False

    @property
    def removed(self) -> int:
        return self.removed_dead + self.removed_unlabeled

    def summary(self) -> str:
        head = "预演（未删除）" if self.dry_run else "已回收"
        return (
            f"{head}：共 {self.total} 个沙箱容器，保留活实例 {self.kept_live} 个，"
            f"死实例残留 {self.removed_dead} 个，无标签旧容器 {self.removed_unlabeled} 个，"
            f"失败 {self.failed} 个"
        )


class ReconcileState:
    """累计的对账结果，供 ``/api/metrics`` 与审计日志使用（ADR-031）。

    对账线程与 ``--cleanup`` 都可能写、HTTP 线程会读，所以内部加锁；重启清零
    （进程内计数器，与 ADR-030 的口径一致）。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rounds = 0
        self._removed_dead = 0
        self._removed_unlabeled = 0
        self._failed = 0
        self._last_removed = 0

    def record(self, report: CleanupReport) -> None:
        with self._lock:
            self._rounds += 1
            self._removed_dead += report.removed_dead
            self._removed_unlabeled += report.removed_unlabeled
            self._failed += report.failed
            self._last_removed = report.removed

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "rounds_total": self._rounds,
                "ghosts_reclaimed_dead": self._removed_dead,
                "ghosts_reclaimed_unlabeled": self._removed_unlabeled,
                "failed_total": self._failed,
                "last_removed": self._last_removed,
            }


class InstanceRegistry:
    """本进程的实例心跳。只读写 workspace 下的小文件，不依赖 Docker。"""

    def __init__(
        self,
        workspace_dir: Path,
        *,
        instance_id: str | None = None,
        port: int | None = None,
        pid: int | None = None,
        heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S,
        stale_after_s: float = STALE_AFTER_S,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.directory = Path(workspace_dir) / ".instances"
        self.instance_id = instance_id or uuid.uuid4().hex[:12]
        self.port = port
        self.pid = os.getpid() if pid is None else pid
        self._heartbeat_interval_s = heartbeat_interval_s
        self._stale_after_s = stale_after_s
        self._clock = clock
        self._started_at = clock()
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._reconcile: Callable[[], None] | None = None

    @property
    def record_path(self) -> Path:
        return self.directory / f"{self.instance_id}.json"

    def register(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        self.beat()

    def beat(self) -> None:
        payload = {
            "instance_id": self.instance_id,
            "pid": self.pid,
            "port": self.port,
            "started_at": self._started_at,
            "updated_at": self._clock(),
        }
        tmp = self.record_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.record_path)

    def unregister(self) -> None:
        self.stop()
        try:
            self.record_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            logger.warning("删除实例心跳失败：%s", self.record_path, exc_info=True)

    def start(self, reconcile: Callable[[], None] | None = None) -> None:
        """启动心跳线程；给了 ``reconcile`` 就每 ``RECONCILE_INTERVAL_S`` 顺带对账一次。"""
        if self._thread is not None:
            return
        self._reconcile = reconcile
        self._thread = threading.Thread(target=self._loop, name="instance-heartbeat", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        next_reconcile = self._clock() + RECONCILE_INTERVAL_S
        while not self._stop.wait(self._heartbeat_interval_s):
            try:
                self.beat()
            except Exception:  # noqa: BLE001 - 心跳失败不该带崩服务
                logger.warning("写实例心跳失败", exc_info=True)
            if self._reconcile is not None and self._clock() >= next_reconcile:
                next_reconcile = self._clock() + RECONCILE_INTERVAL_S
                try:
                    self._reconcile()
                except Exception:  # noqa: BLE001
                    logger.warning("周期对账失败", exc_info=True)

    def live_ids(self) -> set[str]:
        """心跳未过期的实例 id；POSIX 上 pid 已死的即使文件还在也不算活。"""
        alive: set[str] = set()
        now = self._clock()
        try:
            records = sorted(self.directory.glob("*.json"))
        except OSError:
            return alive
        for path in records:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            updated = float(payload.get("updated_at") or 0)
            if now - updated > self._stale_after_s:
                continue
            pid = payload.get("pid")
            if isinstance(pid, int) and pid > 0 and not _pid_alive(pid):
                continue
            alive.add(str(payload.get("instance_id") or path.stem))
        return alive


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        # Windows 的 os.kill(pid, 0) 会真的终止进程；这里只靠心跳时效判定
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _is_removal_conflict(exc: BaseException) -> bool:
    """多 worker 同时回收同一个容器时，Docker 返回 409 Conflict。

    该容器正被另一个进程删除，对本次回收而言与"已不存在"等价；不视为失败，
    否则每个 worker 的启动对账都会把彼此记成失败（ADR-035）。
    """
    if getattr(exc, "status_code", None) == 409:
        return True
    return "already in progress" in str(exc).lower()


def _created_epoch(container: Any) -> float | None:
    attrs = getattr(container, "attrs", None) or {}
    raw = attrs.get("Created")
    if not raw:
        return None
    text = str(raw).replace("Z", "+00:00")
    # Docker 的 Created 是纳秒精度 ISO，fromisoformat 只认到微秒
    if "." in text:
        head, _, tail = text.partition(".")
        frac, _, tz = tail.partition("+")
        text = f"{head}.{frac[:6]}+{tz}" if tz else f"{head}.{frac[:6]}"
    try:
        return datetime.fromisoformat(text).timestamp()
    except ValueError:
        return None


def reconcile_containers(
    client: Any,
    *,
    live_ids: set[str],
    dry_run: bool = False,
    unlabeled_max_age_s: float = UNLABELED_MAX_AGE_S,
    clock: Callable[[], float] = time.time,
) -> CleanupReport:
    """按"实例是否活着"回收沙箱容器；``dry_run`` 只统计不删除。

    - 活实例（心跳新鲜）的容器一律保留；
    - 死实例（有 instance 标签但没人认领）的容器回收；
    - 无 instance 标签的只在创建超过 ``unlabeled_max_age_s`` 后回收（旧版本残留）。
    """
    report = CleanupReport(dry_run=dry_run)
    try:
        containers = client.containers.list(all=True, filters={"label": CONTAINER_FILTER_LABEL})
    except Exception:  # noqa: BLE001 - Docker 没起来/权限不足时对账跳过
        logger.warning("列举沙箱容器失败，跳过本次对账", exc_info=True)
        return report

    now = clock()
    for container in containers:
        report.total += 1
        labels = getattr(container, "labels", None) or {}
        instance = labels.get(INSTANCE_LABEL)
        if instance and instance in live_ids:
            report.kept_live += 1
            continue
        if instance:
            category = "dead"
        else:
            created = _created_epoch(container)
            if created is None or now - created <= unlabeled_max_age_s:
                report.kept_live += 1  # 可能是别人正在建的新容器，不动
                continue
            category = "unlabeled"

        if not dry_run:
            try:
                container.remove(force=True)
            except Exception as exc:  # noqa: BLE001 - 单个失败不影响其余
                if type(exc).__name__ == "NotFound" or _is_removal_conflict(exc):
                    pass  # 已经不存在 / 别的 worker 正在删，等价于回收成功
                else:
                    report.failed += 1
                    logger.warning(
                        "回收容器 %s 失败", getattr(container, "short_id", "?"), exc_info=True
                    )
                    continue
        if category == "dead":
            report.removed_dead += 1
        else:
            report.removed_unlabeled += 1
    return report
