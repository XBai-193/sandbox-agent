"""会话的懒租借：建会话不碰容器、上传不阻塞、重租后重放。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.ingest import StagedFile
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


def test_drop_upload_removes_container_copy_and_stops_replay(
    settings: Settings,
    lease_pool: LeasePool,
    opened: list[FakeContainerSession],
    tmp_path: Path,
) -> None:
    """移除文件既要删容器里的副本，也不能在重租后被重放回来。"""
    session = Session.create(settings, pool=lease_pool)
    try:
        source = _write(tmp_path, "a.csv", "x\n1\n")
        session.upload(source)
        assert "a.csv" in session.uploads

        assert session.drop_upload("a.csv") is True
        assert "a.csv" not in session.uploads
        assert any(cmd == "rm -f /sandbox/data/a.csv" for cmd in opened[-1].commands)

        # 宿主 data/ 里的副本必须留着：同一份数据被别的会话共享
        assert source.exists()

        session.release()
        session.ensure_runtime()
        assert [dst for _src, dst in opened[-1].copied] == []

        # 已经不在清单里，再删是 False 而不是抛错
        assert session.drop_upload("a.csv") is False
    finally:
        session.close()


def test_missing_host_upload_does_not_block_runtime(
    settings: Settings,
    lease_pool: LeasePool,
    opened: list[FakeContainerSession],
) -> None:
    """宿主副本丢失只让登记失效，不影响容器租借与后续分析。"""
    session = Session.create(settings, pool=lease_pool)
    gone = settings.data_dir / "gone.csv"
    session.uploads["gone.csv"] = StagedFile(
        host_path=gone,
        name="gone.csv",
        size_bytes=3,
        sha256="0" * 64,
        suffix=".csv",
    )
    try:
        assert session.ensure_runtime() is True
        assert session.runtime.attached is True
        assert [dst for _src, dst in opened[-1].copied] == []
        assert session.runtime.missing_uploads == frozenset({"gone.csv"})
        assert session.attachment_note() == ""
    finally:
        session.close()


def test_reupload_replaces_missing_entry(
    settings: Settings,
    lease_pool: LeasePool,
    opened: list[FakeContainerSession],
    tmp_path: Path,
) -> None:
    """同名文件重新上传后，失效条目应被可用副本替换，而不是留下两个 chip。"""
    session = Session.create(settings, pool=lease_pool)
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    session.uploads["a.csv"] = StagedFile(
        host_path=settings.data_dir / "a.csv",
        name="a.csv",
        size_bytes=0,
        sha256="",
        suffix=".csv",
    )
    try:
        staged = session.upload(_write(tmp_path, "a.csv", "x\n1\n"))
        assert staged.name == "a.csv"
        assert list(session.uploads) == ["a.csv"]
        assert session.uploads["a.csv"].available is True
        assert "a.csv" in session.attachment_note()
    finally:
        session.close()
