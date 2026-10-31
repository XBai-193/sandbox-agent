"""历史存储的工厂与协议。

``pg_enabled`` 为真时用 PostgreSQL（``pg_store.py``），否则用 ``workspace/`` 下的文件。
两条路径共用同一套协议，上层（``manager`` / ``app``）不需要知道后端是谁。
"""

from __future__ import annotations

from typing import Any

from ...config import Settings
from .base import HistoryStore, SessionRow, Transcript
from .file_store import FileHistoryStore

__all__ = ["FileHistoryStore", "HistoryStore", "SessionRow", "Transcript", "make_history_store"]


def make_history_store(settings: Settings, pool: Any | None = None) -> HistoryStore:
    """按配置选后端。``pool`` 由上层（app 的 lifespan）传入时复用同一个池。"""
    if settings.pg_enabled:
        # 延迟导入：没启 PG 的环境不该因为缺 psycopg 就 import 失败
        from .pg_store import PgHistoryStore

        return PgHistoryStore(settings, pool=pool)
    return FileHistoryStore(settings.workspace_dir)
