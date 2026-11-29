"""宿主目录按用户分桶（ADR-032 / 规范 §7.1）：路径、隔离、旧布局兼容、迁移。

这些用例不碰 Docker：``Session`` 用假 runtime / 假池构造，只验证"文件落在哪个目录、
哪些目录被当成会话、旧平铺还能不能读"。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sandbox_agent import paths
from sandbox_agent.config import Settings
from sandbox_agent.paths import (
    data_root,
    find_session_dir,
    iter_data_files,
    iter_session_dirs,
    owner_key,
    workspace_root,
)
from sandbox_agent.server import store
from sandbox_agent.server.migrate import migrate_flat_sessions
from sandbox_agent.session import Session


def _session(settings: Settings, session_id: str, owner: str | None) -> Session:
    """构造一个不租容器的 Session（假的 runtime/pool，只测宿主侧行为）。"""
    directory = paths.session_dir_for(settings, session_id, owner)
    directory.mkdir(parents=True, exist_ok=True)
    runtime = SimpleNamespace(attached=False, sync_uploads=lambda uploads: None)
    tracer = SimpleNamespace(event=lambda *a, **k: None, close=lambda: None)
    return Session(
        settings=settings,
        session_id=session_id,
        directory=directory,
        tracer=tracer,  # type: ignore[arg-type]
        runtime=runtime,  # type: ignore[arg-type]
        pool=None,
        owner=owner,
    )


def _write(tmp_path: Path, name: str, content: str) -> Path:
    source = tmp_path / name
    source.write_text(content, encoding="utf-8")
    return source


def test_owner_key_is_stable_and_path_safe() -> None:
    assert owner_key(None) == "local"
    assert owner_key("") == "local"
    assert owner_key("alice") == owner_key("alice")
    assert owner_key("alice") != owner_key("bob")
    # 目录名不能带路径成分，也不能只剩点点
    evil = owner_key("../../etc/passwd")
    assert "/" not in evil and "\\" not in evil
    assert not evil.startswith(".")
    assert ".." not in evil


def test_uploads_are_bucketed_per_owner(settings: Settings, tmp_path: Path) -> None:
    """两个用户上传同名文件：宿主副本各进各的桶，互不可见。"""
    source = _write(tmp_path, "orders.csv", "a,b\n1,2\n")
    alice = _session(settings, "20260101-120000-aa11", "alice")
    bob = _session(settings, "20260101-120000-bb22", "bob")

    staged_alice = alice.upload(source)
    staged_bob = bob.upload(source)

    assert staged_alice.host_path.parent == data_root(settings, "alice")
    assert staged_bob.host_path.parent == data_root(settings, "bob")
    assert staged_alice.host_path != staged_bob.host_path
    assert staged_alice.available and staged_bob.available
    # 会话清单只含自己的文件
    assert list(alice.uploads) == ["orders.csv"]
    assert list(bob.uploads) == ["orders.csv"]


def test_restore_uploads_reads_legacy_flat_copy(settings: Settings) -> None:
    """旧会话的文件还躺在 data/<name>（平铺），恢复时不能判成丢失。"""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    legacy = settings.data_dir / "legacy.csv"
    legacy.write_text("x\n1\n", encoding="utf-8")

    session = _session(settings, "20260101-120000-aa11", "alice")
    session.restore_uploads([{"name": "legacy.csv", "size": 4, "sha256": "0" * 64}])

    staged = session.uploads["legacy.csv"]
    assert staged.host_path == legacy
    assert staged.available is True


def test_new_session_lands_in_owner_bucket_and_is_found_again(
    settings: Settings,
    tmp_path: Path,
) -> None:
    settings.skills_dir = tmp_path / "skills"
    session = Session.create(settings, pool=SimpleNamespace(), owner="alice")
    try:
        expected = workspace_root(settings, "alice") / session.session_id
        assert session.directory == expected
        assert expected.is_dir()
        # 恢复时按 sid 找回同一个目录（即使调用方没带 owner）
        assert find_session_dir(settings.workspace_dir, session.session_id) == expected
    finally:
        session.close()


def test_iterators_cover_legacy_and_bucketed_layouts(settings: Settings) -> None:
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    flat = settings.workspace_dir / "20260101-120000-aa11"
    store.write_state(flat, title="旧会话", turns=1, files=[], messages=[])
    nested = workspace_root(settings, "bob") / "20260101-120000-bb22"
    store.write_state(nested, title="新会话", turns=1, files=[], messages=[])

    found = {directory.name for directory in iter_session_dirs(settings.workspace_dir)}
    assert found == {"20260101-120000-aa11", "20260101-120000-bb22"}

    settings.data_dir.mkdir(parents=True, exist_ok=True)
    (settings.data_dir / "flat.csv").write_text("x\n1\n", encoding="utf-8")
    bucket = data_root(settings, "bob")
    bucket.mkdir(parents=True, exist_ok=True)
    (bucket / "bucketed.csv").write_text("x\n1\n", encoding="utf-8")
    assert {path.name for path in iter_data_files(settings.data_dir)} == {"flat.csv", "bucketed.csv"}

    records = store.list_records(settings.workspace_dir, set())
    assert {item["id"] for item in records} == {"20260101-120000-aa11", "20260101-120000-bb22"}


def test_migrate_flat_sessions_dry_run_then_apply(settings: Settings) -> None:
    settings.workspace_dir.mkdir(parents=True, exist_ok=True)
    legacy = settings.workspace_dir / "20260101-120000-aa11"
    store.write_state(legacy, title="老会话", turns=2, files=[], messages=[])
    store.write_state(legacy, owner="alice")

    preview = migrate_flat_sessions(settings, dry_run=True)
    assert preview.total == 1 and len(preview.moved) == 1
    assert "预演" in preview.summary()
    assert legacy.exists(), "预演不能真搬"

    applied = migrate_flat_sessions(settings, dry_run=False)
    assert applied.total == 1 and len(applied.moved) == 1
    assert not legacy.exists()
    moved = workspace_root(settings, "alice") / "20260101-120000-aa11"
    assert moved.is_dir()
    assert find_session_dir(settings.workspace_dir, "20260101-120000-aa11") == moved
    # 再跑一次没有可搬的了（幂等）
    assert migrate_flat_sessions(settings, dry_run=False).total == 0
