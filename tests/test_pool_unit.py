"""池的单测：租约语义不依赖 Docker。

两种模式都要覆盖：
- 默认一次性使用：归还即销毁，下一个会话拿到新容器；
- 复用模式：归还回池，重租同一容器（运行时负责重启 + 清目录）。
"""

from __future__ import annotations

import time

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import CONTAINER_USER, LeasePool, LeaseTimeout, runtime_configs
from tests.fakes import FakePool


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=1)


def _pool(settings: Settings, fake: FakePool, **updates: object) -> LeasePool:
    base: dict[str, object] = {"pool_size": 1, "pool_prewarm": 0}
    base.update(updates)
    pool = LeasePool(settings.model_copy(update=base), pool=fake)
    pool.start()
    return pool


def test_default_mode_destroys_on_release(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool, pool_reuse_containers=False)
    try:
        lease = pool.acquire("s1")
        assert lease.reused is False
        pool.release(lease)

        assert [item.container_id for item in fake_pool.destroyed] == [lease.container_id]
        assert pool.stats()["total"] == 0
        assert pool.stats()["idle"] == 0

        # 下一个会话拿到的是全新容器，不可能看到上一个人的可写层
        again = pool.acquire("s2")
        assert again.container_id != lease.container_id
        pool.release(again)
    finally:
        pool.close()


def test_reuse_mode_returns_container_to_idle(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool, pool_reuse_containers=True)
    try:
        lease = pool.acquire("s1")
        pool.release(lease)
        assert pool.stats()["idle"] == 1

        again = pool.acquire("s2")
        assert again.container_id == lease.container_id
        assert again.reused is True  # use_count 已经大于 1
        pool.release(again)
    finally:
        pool.close()


def test_release_is_idempotent(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool, pool_reuse_containers=True)
    try:
        lease = pool.acquire("s1")
        pool.release(lease)
        pool.release(lease)  # 重复归还不应把同一容器再塞回空闲表
        assert pool.stats()["idle"] == 1
        assert pool.stats()["in_use"] == 0
    finally:
        pool.close()


def test_discard_destroys_instead_of_recycling(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool, pool_reuse_containers=True)
    try:
        lease = pool.acquire("s1")
        pool.discard(lease)
        assert [item.container_id for item in fake_pool.destroyed] == [lease.container_id]
        assert pool.stats()["total"] == 0
    finally:
        pool.close()


def test_queue_waits_then_times_out(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool)
    try:
        held = pool.acquire("s1")
        notices = []
        started = time.monotonic()
        with pytest.raises(LeaseTimeout):
            pool.acquire("s2", timeout_s=0.4, on_wait=notices.append)
        waited = time.monotonic() - started
        assert 0.3 <= waited < 3
        assert notices, "排队期间应至少回调一次进度"
        assert notices[0].in_use == 1
        pool.release(held)
    finally:
        pool.close()


def test_pressure_hook_is_called_when_full(settings: Settings) -> None:
    fake = FakePool(capacity=1)
    pool = _pool(settings, fake)
    calls: list[int] = []
    pool.set_pressure_hook(lambda: calls.append(1) or False)
    try:
        held = pool.acquire("s1")
        with pytest.raises(LeaseTimeout):
            pool.acquire("s2", timeout_s=0.35)
        assert calls, "池满时应触发压力回收"
        pool.release(held)
    finally:
        pool.close()


def test_stats_exposes_lease_counters(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool)
    try:
        lease = pool.acquire("s1")
        pool.touch(lease)
        stats = pool.stats()
        assert stats["ready"] is True
        assert stats["max"] == 1
        assert stats["leases"] == 1
        assert stats["waiting"] == 0
    finally:
        pool.close()


def test_is_live_follows_lease_table(settings: Settings, fake_pool: FakePool) -> None:
    """运行时用 is_live 判断容器是否还归自己；归还后必须为假。"""
    pool = _pool(settings, fake_pool, pool_reuse_containers=True)
    try:
        lease = pool.acquire("s1")
        assert pool.is_live(lease) is True

        pool.release(lease)
        assert pool.is_live(lease) is False
        assert pool.is_live(None) is False
    finally:
        pool.close()


def test_reap_stale_marks_dead_and_destroys(settings: Settings, fake_pool: FakePool) -> None:
    """watchdog 只摘租约不回调运行时，所以必须把 lease.dead 置上供 attached 判断。"""
    pool = _pool(settings, fake_pool, pool_reuse_containers=True)
    try:
        lease = pool.acquire("s1")
        threshold = max(settings.lease_idle_ttl_s, settings.cell_timeout_s * 3)

        assert pool.reap_stale(now=lease.last_active + threshold + 1) == 1
        assert lease.dead is True
        assert pool.is_live(lease) is False
        assert [item.container_id for item in fake_pool.destroyed] == [lease.container_id]
    finally:
        pool.close()


def test_version_guard_rejects_incompatible_upstream(settings: Settings) -> None:
    class Broken:
        pass

    pool = LeasePool(settings, pool=Broken())
    pool.start()  # 启动不致命：服务仍要能起来
    assert pool.stats()["ready"] is False
    with pytest.raises(Exception) as excinfo:
        pool.acquire("s1", timeout_s=0)
    assert "不兼容" in str(excinfo.value)


def test_runtime_configs_runs_as_non_root(settings: Settings) -> None:
    """容器内用户必须是镜像里的非 root 账号。

    上游建容器时硬编码 ``"user": "root"``，我们靠 ``runtime_configs`` 覆盖；
    这条断言是配置快照——删掉 ``user`` 或把 ``DAC_OVERRIDE`` 加回来都会当场红。
    """
    cfg = runtime_configs(settings, pooled=True, instance_id="abc123")
    assert cfg["user"] == CONTAINER_USER == "sandbox"
    assert cfg["cap_drop"] == ["ALL"]
    assert "DAC_OVERRIDE" not in cfg.get("cap_add", [])
    assert cfg["security_opt"] == ["no-new-privileges:true"]
    assert cfg["network_mode"] == settings.network_mode
    assert cfg["mem_limit"] == settings.mem_limit
    assert cfg["pids_limit"] == settings.pids_limit
    assert cfg["labels"]["sandbox-agent.instance"] == "abc123"


def test_close_marks_pool_closed(settings: Settings, fake_pool: FakePool) -> None:
    pool = _pool(settings, fake_pool)
    pool.close()
    assert fake_pool.closed is True
    assert pool.stats()["ready"] is False


class _FakeContainer:
    def __init__(self, name: str) -> None:
        self.name = name
        self.removed = False

    def remove(self, force: bool = False) -> None:
        self.removed = force


class _FakeContainers:
    def __init__(self, items: list[_FakeContainer]) -> None:
        self.items = items
        self.filters: list[dict] = []

    def list(self, all: bool = False, filters: dict | None = None) -> list[_FakeContainer]:
        self.filters.append(filters or {})
        return self.items


class _FakeClient:
    def __init__(self, items: list[_FakeContainer]) -> None:
        self.containers = _FakeContainers(items)


def test_close_sweeps_orphans_of_this_instance(settings: Settings, fake_pool: FakePool) -> None:
    """上游偶尔会丢容器引用；退出时按实例标签兜底清扫，且不误伤别的进程。"""
    orphans = [_FakeContainer("a"), _FakeContainer("b")]
    client = _FakeClient(orphans)
    pool = LeasePool(settings.model_copy(update={"pool_size": 1}), pool=fake_pool, client=client)
    pool.start()
    pool.close()

    assert all(item.removed for item in orphans)
    label = client.containers.filters[-1]["label"]
    assert label.startswith("sandbox-agent.instance=")
