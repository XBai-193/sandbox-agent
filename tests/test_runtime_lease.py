"""运行时租约模式：重放、状态清零、归还与自愈。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.sandbox.runtime import SandboxRuntime, SandboxUnavailable
from sandbox_agent.trace import Tracer
from tests.fakes import FakeContainerSession, FakePool, staged


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=1)


@pytest.fixture
def lease_pool(settings: Settings, fake_pool: FakePool) -> LeasePool:
    pool = LeasePool(settings.model_copy(update={"pool_size": 1, "pool_prewarm": 0}), pool=fake_pool)
    pool.start()
    yield pool
    pool.close()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[FakeContainerSession]:
    sessions: list[FakeContainerSession] = []

    def fake_open(
        settings: Settings, container_id: str, *, reset: bool = True
    ) -> FakeContainerSession:
        session = FakeContainerSession(container_id)
        session.reset = reset
        sessions.append(session)
        return session

    monkeypatch.setattr("sandbox_agent.sandbox.runtime.open_clean_session", fake_open)
    return sessions


@pytest.fixture
def runtime(settings: Settings, lease_pool: LeasePool, opened: list, tmp_path: Path):
    tracer = Tracer(tmp_path / "trace.jsonl", tmp_path.name)
    instance = SandboxRuntime(settings, tmp_path, tracer, pool=lease_pool)
    yield instance
    instance.close()
    tracer.close()


def _upload_file(tmp_path: Path) -> tuple[Path, dict]:
    source = tmp_path / "orders.csv"
    source.write_text("区域,销售额\n华东,300\n", encoding="utf-8")
    return source, {"orders.csv": staged("orders.csv", source)}


def test_attach_replays_registered_uploads(runtime: SandboxRuntime, opened: list, tmp_path: Path) -> None:
    source, uploads = _upload_file(tmp_path)
    runtime.bind_upload_source(uploads)

    runtime.ensure_attached()

    assert opened[0].copied == [(str(source), "/sandbox/data/orders.csv")]
    assert runtime.stats["lease"] is not None
    assert runtime.stats["running"] is True


def test_container_scoped_state_is_cleared_on_reattach(
    runtime: SandboxRuntime, tmp_path: Path
) -> None:
    runtime.ensure_attached()
    runtime._seen_artifacts["old.png"] = (1, 1.0)
    runtime._uploaded["/sandbox/data/old.csv"] = tmp_path / "old.csv"

    runtime.close()
    runtime.ensure_attached()

    assert runtime._seen_artifacts == {}
    assert runtime._uploaded == {}


def test_execute_without_lease_is_refused(runtime: SandboxRuntime, tmp_path: Path) -> None:
    """池模式下绝不能偷偷建容器。"""
    source = tmp_path / "x.csv"
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(SandboxUnavailable):
        runtime.upload(source)
    assert runtime.attached is False


def test_sync_uploads_is_idempotent(runtime: SandboxRuntime, tmp_path: Path) -> None:
    runtime.ensure_attached()
    _source, uploads = _upload_file(tmp_path)

    assert runtime.sync_uploads(uploads) == ["orders.csv"]
    assert runtime.sync_uploads(uploads) == []


def test_close_releases_and_recover_discards(
    runtime: SandboxRuntime, fake_pool: FakePool
) -> None:
    runtime.ensure_attached()
    first = runtime.stats["lease"]["container"]
    runtime.close()
    # 默认一次性使用：关闭即销毁，绝不留给下一个会话
    assert len(fake_pool.destroyed) == 1
    assert fake_pool.destroyed[0].container_id.startswith(first)

    runtime.ensure_attached()
    assert runtime._recover() is True
    assert len(fake_pool.destroyed) == 2  # 自愈也丢弃坏容器
    assert runtime._recoveries == 1


def test_execution_ids_stay_monotonic_across_leases(runtime: SandboxRuntime) -> None:
    runtime.ensure_attached()
    first = runtime.execute("print(1)")
    assert first.exec_id == 1
    assert first.note is None

    runtime.close()
    runtime.ensure_attached()
    second = runtime.execute("print(2)")

    assert second.exec_id == 2
    assert second.note is not None
    assert "重新分配" in second.note
