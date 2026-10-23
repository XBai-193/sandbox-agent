"""会话的懒租借：建会话不碰容器、上传不阻塞、重租后重放。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.session import Session
from tests.fakes import FakeContainerSession, FakePool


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


def _write(tmp_path: Path, name: str, body: str) -> Path:
    target = tmp_path / name
    target.write_text(body, encoding="utf-8")
    return target


def test_create_only_registers(settings: Settings, lease_pool: LeasePool, fake_pool: FakePool) -> None:
    session = Session.create(settings, pool=lease_pool)
    try:
        assert session.runtime.attached is False
        assert fake_pool.busy == []
        assert session.directory.exists()
    finally:
        session.close()


def test_upload_succeeds_when_pool_is_full(
    settings: Settings, lease_pool: LeasePool, fake_pool: FakePool, tmp_path: Path
) -> None:
    session = Session.create(settings, pool=lease_pool)
    fake_pool.capacity = 0  # 池里一个容器都没有
    try:
        source = _write(tmp_path, "a.csv", "x\n1\n")
        staged = session.upload(source)
        assert staged.name == "a.csv"
        assert "a.csv" in session.uploads
        assert session.runtime.attached is False
    finally:
        session.close()


def test_pending_uploads_are_replayed_on_attach(
    settings: Settings,
    lease_pool: LeasePool,
    fake_pool: FakePool,
    opened: list[FakeContainerSession],
    tmp_path: Path,
) -> None:
    session = Session.create(settings, pool=lease_pool)
    fake_pool.capacity = 0  # 先让池满，文件只落盘
    try:
        session.upload(_write(tmp_path, "a.csv", "x\n1\n"))
        assert opened == []

        fake_pool.capacity = 1  # 有了空位
        assert session.ensure_runtime() is True
        remote = [dst for _src, dst in opened[-1].copied]
        assert "/sandbox/data/a.csv" in remote
    finally:
        session.close()


def test_release_keeps_history_and_files(
    settings: Settings, lease_pool: LeasePool, opened: list, tmp_path: Path
) -> None:
    session = Session.create(settings, pool=lease_pool)
    try:
        session.upload(_write(tmp_path, "a.csv", "x\n1\n"))
        assert session.runtime.attached is True
        first = session.runtime.stats["lease"]["container"]

        session.release()
        assert session.runtime.attached is False
        assert session.directory.exists()
        assert "a.csv" in session.uploads

        # 重新租到容器后，文件仍然会被重放
        session.ensure_runtime()
        remote = [dst for _src, dst in opened[-1].copied]
        assert "/sandbox/data/a.csv" in remote
        assert session.runtime.stats["lease"]["container"] is not None
        assert first is not None
    finally:
        session.close()
