"""宿主侧目录布局：``workspace/`` 与 ``data/`` 按用户分桶。

规范 §7.1 要求"宿主目录键 MUST 含 ``user_id``"（gap-analysis §3.9 / ADR-032）。
本模块只做路径计算，不碰存储与沙箱，方便单测：

- ``data/<owner>/<file>`` —— 上传副本按用户隔离，两个用户传同名文件互不可见；
- ``workspace/<owner>/<session_id>/`` —— 会话目录（state.json / trace.jsonl / artifacts）；
- 登录关闭时 ``owner=None`` → 统一落到 ``local/``；
- 桶名 = 清洗后的用户名 + 用户名 sha256 前 8 位，既好认又不会因清洗撞名；
- **旧布局仍可读**：``workspace/<sid>`` 与 ``data/<name>`` 是平铺的，解析会话目录时
  先查用户桶、再退回平铺；``sandbox-agent-web --migrate-owners`` 可以把旧会话目录
  搬进用户桶（默认 dry-run）。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from pathlib import Path

from .config import Settings

LOCAL_OWNER_KEY = "local"
_UNSAFE = re.compile(r"[^\w\-]+")
_MAX_SLUG = 40


def owner_key(owner: str | None) -> str:
    """用户名 → 目录名。``None``/空串都落到 ``local``。"""
    if not owner:
        return LOCAL_OWNER_KEY
    slug = _UNSAFE.sub("-", owner).strip("-.")[:_MAX_SLUG] or "user"
    digest = hashlib.sha256(owner.encode("utf-8")).hexdigest()[:8]
    return f"{slug}-{digest}"


def data_root(settings: Settings, owner: str | None) -> Path:
    """该用户的上传暂存目录。"""
    return data_bucket(settings.data_dir, owner)


def workspace_root(settings: Settings, owner: str | None) -> Path:
    """该用户的会话目录根。"""
    return workspace_bucket(settings.workspace_dir, owner)


def new_session_dir(settings: Settings, session_id: str, owner: str | None) -> Path:
    """新建会话时用的目录（不判断是否已存在）。"""
    return new_session_dir_in(settings.workspace_dir, session_id, owner)


def data_bucket(data_dir: Path, owner: str | None) -> Path:
    """``data_dir`` 下该用户的上传桶（不创建）。"""
    return Path(data_dir) / owner_key(owner)


def workspace_bucket(workspace_dir: Path, owner: str | None) -> Path:
    """``workspace_dir`` 下该用户的会话桶（不创建）。"""
    return Path(workspace_dir) / owner_key(owner)


def new_session_dir_in(workspace_dir: Path, session_id: str, owner: str | None) -> Path:
    return workspace_bucket(workspace_dir, owner) / session_id


def session_dir_in(workspace_dir: Path, session_id: str, owner: str | None) -> Path:
    """打开/创建会话时的目录：已有（含旧平铺）就用已有的，否则给用户桶内新路径。"""
    found = find_session_dir(workspace_dir, session_id)
    return found if found is not None else new_session_dir_in(workspace_dir, session_id, owner)


def find_session_dir(workspace_dir: Path, session_id: str) -> Path | None:
    """按 sid 查已有会话目录：先用户桶（一层），再退回旧平铺布局。"""
    root = Path(workspace_dir)
    if not root.is_dir():
        return None
    flat = root / session_id
    if flat.is_dir():
        return flat
    for candidate in root.iterdir():
        if not candidate.is_dir() or candidate.name.startswith("."):
            continue
        nested = candidate / session_id
        if nested.is_dir():
            return nested
    return None


def session_dir_for(settings: Settings, session_id: str, owner: str | None) -> Path:
    """打开已有会话时的目录：找到就用找到的（兼容旧布局），否则给用户桶下的新路径。"""
    return session_dir_in(settings.workspace_dir, session_id, owner)


def iter_session_dirs(workspace_dir: Path) -> Iterator[Path]:
    """遍历所有会话目录（旧平铺 + 用户桶一层）。

    只 yield 形状像 session_id 的目录，过滤 ``.instances``/``lost+found`` 这类。
    """
    root = Path(workspace_dir)
    if not root.is_dir():
        return
    from .server.store import is_session_dir  # 延迟导入，避免 paths ↔ store 循环

    for entry in sorted(root.iterdir()):
        if is_session_dir(entry):
            yield entry
            continue
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        for nested in sorted(entry.iterdir()):
            if is_session_dir(nested):
                yield nested


def iter_data_files(data_dir: Path) -> Iterator[Path]:
    """遍历上传副本（旧平铺 + 用户桶一层），``gc_data.py`` 用。"""
    root = Path(data_dir)
    if not root.is_dir():
        return
    for entry in sorted(root.iterdir()):
        if entry.is_file():
            yield entry
        elif entry.is_dir() and not entry.name.startswith("."):
            for nested in sorted(entry.iterdir()):
                if nested.is_file():
                    yield nested


def legacy_flat_session_dirs(workspace_dir: Path) -> list[Path]:
    """还留在旧平铺布局里的会话目录（迁移命令与启动告警用）。"""
    root = Path(workspace_dir)
    if not root.is_dir():
        return []
    from .server.store import is_session_dir

    return [entry for entry in sorted(root.iterdir()) if is_session_dir(entry)]
