"""上传文件落盘与校验。

职责边界：只做"把用户给的文件安全地放到 data/ 下并登记元数据"，
不解析内容（解析交给沙箱里的 pandas，保证分析口径一致）。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path

ALLOWED_SUFFIXES = frozenset({".csv", ".tsv", ".xlsx", ".xls", ".json", ".jsonl", ".parquet"})
_UNSAFE_CHARS = re.compile(r"[^\w\u4e00-\u9fff.\-]+")


class UploadRejected(ValueError):
    """文件不满足上传约束。异常文本会直接展示给用户。"""


@dataclass(frozen=True, slots=True)
class StagedFile:
    host_path: Path
    name: str
    size_bytes: int
    sha256: str
    suffix: str

    @property
    def size_human(self) -> str:
        return _human_size(self.size_bytes)

    @property
    def available(self) -> bool:
        """宿主耐久副本是否还在。

        容器副本是临时的：租约结束、watchdog 回收、外部 `docker rm` 都会让它消失，
        重新租到容器时会按这份宿主文件重放。因此“文件是否可用”以宿主为准。
        """
        return self.host_path.is_file()


def _human_size(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def safe_name(raw: str) -> str:
    """去掉路径成分与危险字符，避免用户用 ``../../etc/passwd`` 命名。"""
    base = Path(raw).name
    cleaned = _UNSAFE_CHARS.sub("_", base).strip("._") or "data"
    return cleaned[:120]


def stage_file(source: Path, data_dir: Path, max_mb: int) -> StagedFile:
    """校验并复制到 ``data_dir``，同名文件自动加序号，不覆盖已有数据。"""
    src = source.expanduser().resolve()
    if not src.is_file():
        msg = f"文件不存在或不是普通文件：{source}"
        raise UploadRejected(msg)

    suffix = src.suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        msg = f"不支持的文件类型 {suffix or '(无扩展名)'}；支持：{', '.join(sorted(ALLOWED_SUFFIXES))}"
        raise UploadRejected(msg)

    size = src.stat().st_size
    if size > max_mb * 1024 * 1024:
        msg = f"文件超过 {max_mb} MB 上限（当前 {_human_size(size)}）"
        raise UploadRejected(msg)
    if size == 0:
        msg = "文件为空（0 字节）"
        raise UploadRejected(msg)

    data_dir.mkdir(parents=True, exist_ok=True)
    name = safe_name(src.name)

    # 先算内容哈希：同名同内容直接复用，避免每跑一次演示就在 data/ 里多一个 _2、_3 副本。
    digest = hashlib.sha256()
    with src.open("rb") as reader:
        while chunk := reader.read(1024 * 1024):
            digest.update(chunk)
    hexdigest = digest.hexdigest()

    stem, dot, ext = name.rpartition(".")
    candidates = [data_dir / name] + [
        data_dir / (f"{stem}_{index}.{ext}" if dot else f"{name}_{index}") for index in range(2, 1000)
    ]
    for candidate in candidates:
        if not candidate.exists():
            target = candidate
            name = candidate.name
            break
        if candidate.stat().st_size == size and sha256_of(candidate) == hexdigest:
            return StagedFile(
                host_path=candidate,
                name=candidate.name,
                size_bytes=size,
                sha256=hexdigest,
                suffix=suffix,
            )
    else:
        msg = "同名文件过多，请先清理 data/ 目录"
        raise UploadRejected(msg)

    with src.open("rb") as reader, target.open("wb") as writer:
        while chunk := reader.read(1024 * 1024):
            writer.write(chunk)

    return StagedFile(
        host_path=target,
        name=name,
        size_bytes=size,
        sha256=hexdigest,
        suffix=suffix,
    )


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as reader:
        while chunk := reader.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()
