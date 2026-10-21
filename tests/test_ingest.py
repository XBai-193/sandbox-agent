from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.ingest import UploadRejected, safe_name, stage_file


def _write(path: Path, content: bytes = b"a,b\n1,2\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def test_rejects_unknown_suffix(tmp_path: Path) -> None:
    source = _write(tmp_path / "notes.txt")
    with pytest.raises(UploadRejected, match="不支持的文件类型"):
        stage_file(source, tmp_path / "data", max_mb=10)


def test_rejects_empty_file(tmp_path: Path) -> None:
    source = _write(tmp_path / "empty.csv", b"")
    with pytest.raises(UploadRejected, match="文件为空"):
        stage_file(source, tmp_path / "data", max_mb=10)


def test_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(UploadRejected, match="文件不存在"):
        stage_file(tmp_path / "nope.csv", tmp_path / "data", max_mb=10)


def test_rejects_oversize(tmp_path: Path) -> None:
    source = _write(tmp_path / "big.csv", b"x" * 2048)
    with pytest.raises(UploadRejected, match="上限"):
        stage_file(source, tmp_path / "data", max_mb=0)


def test_safe_name_removes_traversal() -> None:
    assert safe_name("../../etc/passwd") == "passwd"
    cleaned = safe_name("销售 数据 (1).xlsx")
    assert cleaned.endswith(".xlsx") and " " not in cleaned and "(" not in cleaned
    assert safe_name("...") == "data"


def test_stage_copies_and_hashes(tmp_path: Path) -> None:
    source = _write(tmp_path / "in" / "sales.csv", b"a,b\n1,2\n")
    staged = stage_file(source, tmp_path / "data", max_mb=10)
    assert staged.name == "sales.csv"
    assert staged.host_path.read_bytes() == b"a,b\n1,2\n"
    assert staged.size_bytes == 8
    assert len(staged.sha256) == 64


def test_duplicate_names_do_not_overwrite(tmp_path: Path) -> None:
    first = _write(tmp_path / "a" / "sales.csv", b"v1")
    second = _write(tmp_path / "b" / "sales.csv", b"v2")
    data_dir = tmp_path / "data"
    staged_one = stage_file(first, data_dir, max_mb=10)
    staged_two = stage_file(second, data_dir, max_mb=10)
    assert staged_one.name == "sales.csv"
    assert staged_two.name == "sales_2.csv"
    assert (data_dir / "sales.csv").read_bytes() == b"v1"
    assert (data_dir / "sales_2.csv").read_bytes() == b"v2"


def test_same_content_is_reused(tmp_path: Path) -> None:
    """重复上传同一个文件（换目录但内容相同）应复用，而不是堆出 _2、_3。"""
    first = _write(tmp_path / "a" / "sales.csv", b"same,pbytes\n")
    second = _write(tmp_path / "b" / "sales.csv", b"same,pbytes\n")
    data_dir = tmp_path / "data"
    staged_one = stage_file(first, data_dir, max_mb=10)
    staged_two = stage_file(second, data_dir, max_mb=10)
    assert staged_one.name == staged_two.name == "sales.csv"
    assert staged_one.sha256 == staged_two.sha256
    assert [p.name for p in data_dir.iterdir()] == ["sales.csv"]
