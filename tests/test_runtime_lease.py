"""运行时租约模式：重放、状态清零、归还与自愈。"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from docker.errors import NotFound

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


@pytest.mark.skipif(os.name == "nt", reason="Windows 的 chmod 只有只读位，测不了 0600→0644")
def test_upload_relaxes_host_permissions_for_container_user(
    runtime: SandboxRuntime, opened: list, tmp_path: Path
) -> None:
    """容器内是 uid 1000：宿主侧 0600 的暂存文件传进去读不到，上传前统一放宽到 0644。"""
    source, uploads = _upload_file(tmp_path)
    source.chmod(0o600)
    runtime.bind_upload_source(uploads)

    runtime.ensure_attached()

    assert source.stat().st_mode & 0o777 == 0o644
    assert opened[0].copied == [(str(source), "/sandbox/data/orders.csv")]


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


def test_dead_lease_is_detected_and_reattached(
    runtime: SandboxRuntime, opened: list[FakeContainerSession], tmp_path: Path
) -> None:
    """watchdog 销毁容器后只留下 lease.dead；运行时必须重新租并重放文件。"""
    source, uploads = _upload_file(tmp_path)
    runtime.bind_upload_source(uploads)
    runtime.ensure_attached()
    lease = runtime._lease
    assert lease is not None

    # 模拟 watchdog：先标记 dead，再从池里摘除并销毁
    lease.dead = True
    runtime._pool.release(lease, discard=True)  # type: ignore[union-attr]
    assert runtime.attached is False

    runtime.ensure_attached()

    assert runtime.attached is True
    assert len(opened) == 2
    assert (str(source), "/sandbox/data/orders.csv") in opened[1].copied


def test_list_files_recovers_from_missing_container(
    runtime: SandboxRuntime, opened: list[FakeContainerSession]
) -> None:
    """容器在 ensure_runtime 之后才消失时，list_files 要自愈并重试一次。"""
    runtime.ensure_attached()
    opened[0].error = NotFound(
        '404 Client Error for http+docker://localnpipe/v1.56/containers/abc/exec: '
        'Not Found ("No such container: abc")'
    )

    assert runtime.list_files() == ""
    assert runtime._recoveries == 1
    assert len(opened) == 2
    assert runtime.attached is True


def test_attach_setup_failure_discards_lease(
    runtime: SandboxRuntime,
    opened: list[FakeContainerSession],
    fake_pool: FakePool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """租到容器后 _ensure_dirs/_replay 失败，不能留下“已附着但不可用”的半状态。"""

    def failing_open(
        settings: Settings, container_id: str, *, reset: bool = True
    ) -> FakeContainerSession:
        session = FakeContainerSession(container_id)
        session.error = NotFound("No such container")
        opened.append(session)
        return session

    monkeypatch.setattr("sandbox_agent.sandbox.runtime.open_clean_session", failing_open)

    with pytest.raises(SandboxUnavailable):
        runtime.ensure_attached()

    assert runtime.attached is False
    assert len(fake_pool.destroyed) == 1


def test_missing_host_upload_is_skipped(runtime: SandboxRuntime, opened: list, tmp_path: Path) -> None:
    """宿主副本已丢：重放跳过、记入 missing_uploads，不能挡住整轮。"""
    missing = tmp_path / "gone.csv"
    runtime.bind_upload_source({"gone.csv": staged("gone.csv", missing)})

    runtime.ensure_attached()

    assert opened[0].copied == []
    assert runtime.missing_uploads == frozenset({"gone.csv"})
