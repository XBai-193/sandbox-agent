"""轨迹写进 PostgreSQL（``trace_backend=pg|both``）。

只实现 ``TraceSink`` 的三个成员：``path`` / ``event`` / ``close``。
``Session`` 与 ``SandboxRuntime`` 都不知道后端是谁。

写入保持**同步**：轨迹的价值就在"崩了也还在"，攒批会把这个价值削掉一半。
代价是单轮多出十几次 INSERT，所以 ``pg_pool_max_size`` 要给够（默认 16）。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# event 里这几个字段提到独立列，方便按轮次/事件类型检索；其余进 payload
_COLUMNS = {"turn_id"}


class PgTracer:
    """把每条轨迹事件插进 ``trace_events``。"""

    def __init__(self, pool: Any, session_id: str) -> None:
        self._pool = pool
        self._session_id = session_id

    @property
    def path(self) -> Path:
        # 上层会取 .name 打日志；保持假路径而不是 None，免得每个调用点都判空
        return Path(f"pg://{self._session_id}/trace.jsonl")

    def event(self, event: str, **fields: Any) -> None:
        from psycopg.types.json import Jsonb

        turn_id = fields.pop("turn_id", None)
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "session_id": self._session_id,
            "event": event,
            **fields,
        }
        payload = {key: value for key, value in record.items() if key not in {"ts", "event", "session_id"}}
        try:
            with self._pool.connection() as conn:
                conn.execute(
                    "INSERT INTO trace_events (session_id, ts, event, turn_id, payload)"
                    " VALUES (%s, %s, %s, %s, %s)",
                    (self._session_id, record["ts"], event, turn_id, Jsonb(payload)),
                )
        except Exception:  # noqa: BLE001 - 轨迹是附属动作，写不进去不能打断这一轮
            logger.warning("轨迹写入 PG 失败（%s / %s）", self._session_id, event, exc_info=True)

    def close(self) -> None:
        return None
