"""实例心跳与幽灵容器对账（ADR-029）。

不碰 Docker：``client`` / ``container`` 都是假体，用注入的 ``clock`` 控制
"心跳是否过期"与"容器创建多久了"。
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from sandbox_agent.server.instances import (
    INSTANCE_LABEL,
    CleanupReport,
    InstanceRegistry,
    ReconcileState,
    reconcile_containers,
)


class NotFound(Exception):
    """冒充 docker.errors.NotFound：对账按类名判定。"""


class FakeContainer:
    def __init__(self, container_id: str, labels: dict[str, str], created: str | None = None) -> None:
        self.id = container_id
        self.short_id = container_id[:12]
        self.labels = labels
        self.attrs: dict[str, Any] = {"Created": created} if created is not None else {}
        self.removed = False

    def remove(self, force: bool = False) -> None:
        assert force is True, "回收必须带 force"
        self.removed = True


class FakeClient:
    def __init__(self, items: list[Any]) -> None:
        self._items = items
        self.containers = self

    def list(self, all: bool = True, filters: dict[str, str] | None = None) -> list[Any]:
        assert all is True
        assert filters == {"label": "sandbox-agent=runtime"}
        return list(self._items)


class BrokenClient:
    def __init__(self) -> None:
        self.containers = self

    def list(self, all: bool = True, filters: dict[str, str] | None = None) -> list[Any]:
        raise RuntimeError("docker 没起来")


# --------------------------------------------------------------------------- 心跳
def test_register_writes_heartbeat(tmp_path: Path) -> None:
    now = [1000.0]
    registry = InstanceRegistry(tmp_path, instance_id="aa", port=8000, clock=lambda: now[0])
    registry.register()
    record = json.loads(registry.record_path.read_text(encoding="utf-8"))
    assert record["instance_id"] == "aa"
    assert record["port"] == 8000
    assert record["pid"] > 0
    assert record["updated_at"] == 1000.0


def test_beat_refreshes_timestamp(tmp_path: Path) -> None:
    now = [1000.0]
    registry = InstanceRegistry(tmp_path, instance_id="aa", clock=lambda: now[0])
    registry.register()
    now[0] = 1030.0
    registry.beat()
    record = json.loads(registry.record_path.read_text(encoding="utf-8"))
    assert record["updated_at"] == 1030.0


def test_unregister_removes_record(tmp_path: Path) -> None:
    registry = InstanceRegistry(tmp_path, instance_id="aa")
    registry.register()
    assert registry.record_path.exists()
    registry.unregister()
    assert not registry.record_path.exists()
    # 幂等：再删一次不抛
    registry.unregister()


def test_live_ids_skips_stale_heartbeat(tmp_path: Path) -> None:
    now = [1000.0]
    clock = lambda: now[0]  # noqa: E731 - 测试里需要可变时钟
    fresh = InstanceRegistry(tmp_path, instance_id="fresh", clock=clock)
    stale = InstanceRegistry(tmp_path, instance_id="stale", clock=clock)
    fresh.register()
    stale.register()
    now[0] = 1120.0  # 超过 STALE_AFTER_S=90
    fresh.beat()
    assert fresh.live_ids() == {"fresh"}


def test_live_ids_skips_dead_pid_on_posix(tmp_path: Path) -> None:
    if os.name == "nt":
        pytest.skip("Windows 上 os.kill(pid, 0) 会终止进程，实例判定只看心跳时效")
    registry = InstanceRegistry(tmp_path, instance_id="dead", pid=999_999)
    registry.register()
    assert registry.live_ids() == set()


def test_live_ids_ignores_broken_json(tmp_path: Path) -> None:
    registry = InstanceRegistry(tmp_path, instance_id="aa")
    registry.register()
    (tmp_path / ".instances" / "broken.json").write_text("{not json", encoding="utf-8")
    assert registry.live_ids() == {"aa"}


# --------------------------------------------------------------------------- 对账
def _created(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


NOW = datetime(2026, 11, 30, tzinfo=UTC).timestamp()


def _container(container_id: str, instance: str | None = None, created: datetime | None = None) -> FakeContainer:
    labels = {INSTANCE_LABEL: instance} if instance is not None else {}
    return FakeContainer(container_id, labels, _created(created) if created else None)


def test_reconcile_keeps_live_and_removes_dead() -> None:
    live = _container("live-1", "alive")
    dead = _container("dead-1", "gone")
    report = reconcile_containers(FakeClient([live, dead]), live_ids={"alive"}, clock=lambda: NOW)
    assert (report.total, report.kept_live, report.removed_dead, report.failed) == (2, 1, 1, 0)
    assert live.removed is False
    assert dead.removed is True
    assert report.removed == 1


def test_reconcile_unlabeled_only_after_grace_period() -> None:
    old = _container("old-1", created=datetime(2020, 1, 1, tzinfo=UTC))
    fresh = _container("new-1", created=datetime(2026, 11, 29, 23, 59, tzinfo=UTC))
    report = reconcile_containers(FakeClient([old, fresh]), live_ids=set(), clock=lambda: NOW)
    assert old.removed is True
    assert fresh.removed is False
    assert report.removed_unlabeled == 1
    assert report.kept_live == 1


def test_reconcile_keeps_unlabeled_container_without_created() -> None:
    # 拿不到创建时间时保守保留：可能正在创建，误删会打断别人
    unknown = FakeContainer("unknown-1", {})
    report = reconcile_containers(FakeClient([unknown]), live_ids=set(), clock=lambda: NOW)
    assert unknown.removed is False
    assert report.kept_live == 1


def test_reconcile_dry_run_changes_nothing() -> None:
    dead = _container("dead-1", "gone")
    report = reconcile_containers(FakeClient([dead]), live_ids=set(), dry_run=True, clock=lambda: NOW)
    assert dead.removed is False
    assert report.dry_run is True
    assert report.removed_dead == 1
    assert "预演" in report.summary()


def test_reconcile_treats_not_found_as_success() -> None:
    class GoneContainer(FakeContainer):
        def remove(self, force: bool = False) -> None:
            raise NotFound("gone")

    gone = GoneContainer("gone-1", {INSTANCE_LABEL: "dead"})
    report = reconcile_containers(FakeClient([gone]), live_ids=set(), clock=lambda: NOW)
    assert report.removed_dead == 1
    assert report.failed == 0


def test_reconcile_counts_other_errors_as_failed() -> None:
    dead = _container("dead-1", "gone")

    def boom(force: bool = False) -> None:
        raise RuntimeError("device or resource busy")

    dead.remove = boom  # type: ignore[method-assign]
    report = reconcile_containers(FakeClient([dead]), live_ids=set(), clock=lambda: NOW)
    assert report.failed == 1
    assert report.removed_dead == 0


def test_reconcile_survives_docker_failure() -> None:
    report = reconcile_containers(BrokenClient(), live_ids=set(), clock=lambda: NOW)
    assert report.total == 0


def test_summary_mentions_counts() -> None:
    report = reconcile_containers(FakeClient([_container("d", "gone")]), live_ids=set(), clock=lambda: NOW)
    text = report.summary()
    assert "1 个沙箱容器" in text
    assert "死实例残留 1 个" in text


def test_reconcile_state_accumulates_rounds() -> None:
    """对账累计结果：多轮相加、last_removed 只记最近一轮（/api/metrics 用）。"""
    state = ReconcileState()
    state.record(CleanupReport(total=4, kept_live=1, removed_dead=2, removed_unlabeled=1, failed=1))
    state.record(CleanupReport(total=2, kept_live=2, removed_dead=0, removed_unlabeled=0))

    snapshot = state.snapshot()

    assert snapshot["rounds_total"] == 2
    assert snapshot["ghosts_reclaimed_dead"] == 2
    assert snapshot["ghosts_reclaimed_unlabeled"] == 1
    assert snapshot["failed_total"] == 1
    assert snapshot["last_removed"] == 0


def test_reconcile_state_is_safe_under_concurrency() -> None:
    """心跳线程与 HTTP 线程会同时读写；计数不能丢。"""
    import threading

    state = ReconcileState()
    report = CleanupReport(total=1, removed_dead=1)

    def worker() -> None:
        for _ in range(200):
            state.record(report)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    snapshot = state.snapshot()
    assert snapshot["rounds_total"] == 800
    assert snapshot["ghosts_reclaimed_dead"] == 800


class ConflictError(RuntimeError):
    """仿 docker.errors.APIError：多 worker 同时删同一容器时返回 409。"""

    status_code = 409


def test_reconcile_treats_removal_conflict_as_success() -> None:
    dead = _container("dead-2", "gone")

    def conflict(force: bool = False) -> None:
        raise ConflictError("removal of container dead-2 is already in progress")

    dead.remove = conflict  # type: ignore[method-assign]
    report = reconcile_containers(FakeClient([dead]), live_ids=set(), clock=lambda: NOW)
    assert report.removed_dead == 1
    assert report.failed == 0
