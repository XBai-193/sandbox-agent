"""产物回显的纯函数测试：不启动容器，只验证"哪些文件算本轮新增/更新"。"""

from __future__ import annotations

from pathlib import Path

from sandbox_agent.cli import _changed_artifacts


def test_detects_new_and_updated_files(tmp_path: Path) -> None:
    kept = tmp_path / "old.png"
    kept.write_bytes(b"x")
    before = {kept: 1.0}

    fresh = tmp_path / "new.csv"
    fresh.write_bytes(b"a,b\n1,2\n")
    after = {kept: 1.0, fresh: 2.0}

    assert _changed_artifacts(before, after) == [fresh]


def test_same_artifact_is_not_repeated(tmp_path: Path) -> None:
    path = tmp_path / "chart.png"
    path.write_bytes(b"x")
    assert _changed_artifacts({path: 10.0}, {path: 10.0}) == []


def test_rewritten_artifact_is_reported_again(tmp_path: Path) -> None:
    """同名覆盖（matplotlib 重画）必须再次提示，否则用户以为没更新。"""
    path = tmp_path / "chart.png"
    path.write_bytes(b"x")
    assert _changed_artifacts({path: 10.0}, {path: 11.0}) == [path]


def test_empty_snapshots_are_safe(tmp_path: Path) -> None:
    assert _changed_artifacts({}, {}) == []
