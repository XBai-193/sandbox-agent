"""会话管理器：只登记、容量 429、压力归还只挑空闲会话。"""

from __future__ import annotations

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.server.manager import SessionCapacityError, SessionManager
from tests.fakes import FakeContainerSession, FakePool


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=2)


@pytest.fixture
def lease_pool(settings: Settings, fake_pool: FakePool) -> LeasePool:
    pool = LeasePool(settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0}), pool=fake_pool)
    pool.start()
    yield pool
    pool.close()


@pytest.fixture(autouse=True)
def _stub_kernel(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "sandbox_agent.sandbox.runtime.open_clean_session",
        lambda settings, container_id, *, reset=True: FakeContainerSession(container_id),
    )


@pytest.fixture
def manager(settings: Settings, lease_pool: LeasePool) -> SessionManager:
    instance = SessionManager(settings, agent_factory=lambda session: None, pool=lease_pool)
    yield instance
    instance.close_all()


def test_create_does_not_take_a_container(
    manager: SessionManager, fake_pool: FakePool
) -> None:
    manager.create()
    assert manager.count == 1
    assert fake_pool.busy == []
    assert manager.pool_stats()["in_use"] == 0


def test_capacity_limit_raises(settings: Settings, fake_pool: FakePool) -> None:
    small = settings.model_copy(update={"max_sessions": 2})
    pool = LeasePool(small.model_copy(update={"pool_size": 2}), pool=fake_pool)
    pool.start()
    manager = SessionManager(small, agent_factory=lambda session: None, pool=pool)
    try:
        manager.create()
        manager.create()
        with pytest.raises(SessionCapacityError):
            manager.create()
    finally:
        manager.close_all()
        pool.close()


def test_drop_returns_the_container(manager: SessionManager, fake_pool: FakePool) -> None:
    web = manager.create()
    web.session.ensure_runtime()
    assert len(fake_pool.busy) == 1

    assert manager.drop(web.id) is True
    # 默认一次性使用：关闭会话即销毁容器
    assert len(fake_pool.destroyed) == 1
    assert fake_pool.busy == []


def test_pressure_skips_busy_sessions(manager: SessionManager, fake_pool: FakePool) -> None:
    older = manager.create()
    newer = manager.create()
    older.session.ensure_runtime()
    newer.session.ensure_runtime()

    # older 正在执行：它的锁被占用，回收必须跳过
    older.lock.acquire()
    try:
        assert manager.release_oldest_lease() is True
    finally:
        older.lock.release()

    assert len(fake_pool.destroyed) == 1
    assert newer.session.runtime.attached is False


def test_close_all_returns_every_container(manager: SessionManager, fake_pool: FakePool) -> None:
    for _ in range(2):
        manager.create().session.ensure_runtime()
    assert len(fake_pool.busy) == 2

    manager.close_all()
    assert fake_pool.busy == []
    assert len(fake_pool.destroyed) == 2
