"""PostgreSQL 实现：会话元信息、全量消息、上传登记。

写入策略：**每轮一个事务、幂等**。
- 消息按 `message_id` 唯一，重试/persist 重复调用不会插出第二份（`ON CONFLICT DO NOTHING`）；
- `turns` 由 `turn_start` 计数**反推**而不是 `+1`，所以重复 persist 不会把轮次刷高；
- `title` 只在第一次拿到非空值时定下来，**结果永不为 NULL**（`NULLIF(%s,'')` 覆盖
  "传 NULL"与"传空串"两种情形，末尾再用 `''` 兜底）。

为什么不把消息塞进 checkpointer 就完事：回看要全量、模型要窗口，两个口径生命周期不同
（见 ADR-023）。这里只负责"全量"这一侧。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from langchain_core.messages import BaseMessage, messages_from_dict, messages_to_dict

from ...agent import trim_turns
from ...config import Settings
from ...turns import is_real_turn_start
from .. import store
from .base import SessionRow, Transcript

logger = logging.getLogger(__name__)


class PgHistoryStore:
    """``HistoryStore`` 的 PostgreSQL 实现。"""

    def __init__(self, settings: Settings, pool: Any | None = None) -> None:
        if pool is None:
            from .pg import build_pool

            pool, self._owns_pool = build_pool(settings), True
        else:
            self._owns_pool = False
        self._pool = pool

    # ------------------------------------------------------------------ 元信息
    def create_session(self, session_id: str, owner: str | None = None) -> None:
        with self._pool.connection() as conn:
            conn.execute(
                "INSERT INTO sessions (id, owner) VALUES (%s, %s) ON CONFLICT (id) DO NOTHING",
                (session_id, owner),
            )

    def get_session(self, session_id: str) -> SessionRow | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT id, title, turns, turn_seq, created_at, updated_at, owner"
                " FROM sessions WHERE id = %s",
                (session_id,),
            ).fetchone()
            if row is None:
                return None
            uploads = conn.execute(
                "SELECT name, size_bytes, sha256 FROM uploads WHERE session_id = %s ORDER BY name",
                (session_id,),
            ).fetchall()
        return SessionRow(
            id=row["id"],
            title=row["title"] or "",
            turns=int(row["turns"] or 0),
            turn_seq=int(row["turn_seq"] or 0),
            created_at=row["created_at"].isoformat(timespec="seconds") if row["created_at"] else "",
            updated_at=row["updated_at"].isoformat(timespec="seconds") if row["updated_at"] else "",
            uploads=[
                {"name": item["name"], "size": int(item["size_bytes"]), "sha256": item["sha256"]}
                for item in uploads
            ],
            owner=str(row["owner"]) if row["owner"] else None,
        )

    def list_sessions(self, live: set[str], owner: str | None = None) -> list[dict[str, Any]]:
        query = (
            "SELECT s.id, s.title, s.turns, s.created_at, s.updated_at,"
            "       (SELECT count(*) FROM uploads u WHERE u.session_id = s.id) AS files"
            " FROM sessions s WHERE s.turns > 0"
        )
        params: tuple[Any, ...] = ()
        if owner is not None:
            # 无主老会话对所有登录用户可见（ADR-024），和自己的会话一起返回
            query += " AND (s.owner = %s OR s.owner IS NULL)"
            params = (owner,)
        query += " ORDER BY s.updated_at DESC, s.id DESC"
        with self._pool.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [
            {
                "id": row["id"],
                "title": row["title"] or "新会话",
                "turns": int(row["turns"]),
                "files": int(row["files"] or 0),
                "created_at": row["created_at"].isoformat(timespec="seconds"),
                "updated_at": row["updated_at"].isoformat(timespec="seconds"),
                "live": row["id"] in live,
            }
            for row in rows
        ]

    # ------------------------------------------------------------------ 写
    def persist(
        self,
        session_id: str,
        *,
        title: str | None,
        turn_seq: int,
        uploads: list[dict[str, Any]],
        new_messages: list[BaseMessage],
    ) -> None:
        rows = [
            (
                session_id,
                turn_seq,
                getattr(message, "id", None),
                getattr(message, "type", "unknown"),
                is_real_turn_start(message),
                messages_to_dict([message])[0],
            )
            for message in new_messages
        ]
        with self._pool.connection() as conn, conn.transaction():
            conn.execute(
                "INSERT INTO sessions (id) VALUES (%s) ON CONFLICT (id) DO NOTHING",
                (session_id,),
            )
            if rows:
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO session_messages"
                        " (session_id, turn_id, message_id, type, turn_start, payload)"
                        " VALUES (%s, %s, %s, %s, %s, %s)"
                        " ON CONFLICT (session_id, message_id) WHERE message_id IS NOT NULL"
                        " DO NOTHING",
                        [(r[0], r[1], r[2], r[3], r[4], _json(r[5])) for r in rows],
                    )
            conn.execute("DELETE FROM uploads WHERE session_id = %s", (session_id,))
            if uploads:
                with conn.cursor() as cur:
                    cur.executemany(
                        "INSERT INTO uploads (session_id, name, size_bytes, sha256, origin)"
                        " VALUES (%s, %s, %s, %s, %s)",
                        [
                            (
                                session_id,
                                str(item.get("name") or ""),
                                int(item.get("size") or 0),
                                str(item.get("sha256") or ""),
                                str(item.get("origin") or "upload"),
                            )
                            for item in uploads
                            if item.get("name")
                        ],
                    )
            conn.execute(
                "UPDATE sessions s SET"
                "  turns = (SELECT count(*) FROM session_messages m"
                "            WHERE m.session_id = s.id AND m.turn_start),"
                "  turn_seq = GREATEST(s.turn_seq, %s),"
                # 结尾的 '' 兜底不是多余的：%s 为 NULL（上传文件但还没提问、或整轮失败
                # 没有新消息）时，前两个 COALESCE 参数全是 NULL，不加兜底就会把
                # title 写成 NULL 并撞 NOT NULL —— 整个事务回滚，上传登记静默丢失
                "  title = COALESCE(NULLIF(s.title, ''), NULLIF(%s::text, ''), ''),"
                "  updated_at = now()"
                " WHERE s.id = %s",
                (turn_seq, title, session_id),
            )

    # ------------------------------------------------------------------ 读
    def transcript(self, session_id: str) -> Transcript | None:
        with self._pool.connection() as conn:
            row = conn.execute("SELECT title FROM sessions WHERE id = %s", (session_id,)).fetchone()
            if row is None:
                return None
            messages = self._fetch(conn, session_id)
        return Transcript(
            id=session_id,
            title=row["title"] or "新会话",
            messages=store.transcript(messages),
        )

    def load_window(self, session_id: str, turns: int) -> list[BaseMessage]:
        """最近 N 轮：从"倒数第 N 个真实提问"那一行开始取。"""
        with self._pool.connection() as conn:
            start = conn.execute(
                "SELECT seq FROM session_messages"
                " WHERE session_id = %s AND turn_start"
                " ORDER BY seq DESC OFFSET %s LIMIT 1",
                (session_id, max(turns - 1, 0)),
            ).fetchone()
            if start is None:  # 轮次不够：全取
                messages = self._fetch(conn, session_id)
            else:
                messages = self._fetch(conn, session_id, since=int(start["seq"]))
        return trim_turns(messages, turns, is_boundary=is_real_turn_start)

    def _fetch(self, conn: Any, session_id: str, *, since: int = 0) -> list[BaseMessage]:
        rows = conn.execute(
            "SELECT payload FROM session_messages"
            " WHERE session_id = %s AND seq >= %s ORDER BY seq",
            (session_id, since),
        ).fetchall()
        raw = [row["payload"] for row in rows]
        try:
            return messages_from_dict(raw) if raw else []
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("会话 %s 的消息无法还原（%s），按空历史处理", session_id, exc)
            return []

    # ------------------------------------------------------------------ 回填
    def insert_trace_events(self, session_id: str, records: list[dict[str, Any]]) -> int:
        """把 trace.jsonl 的行导入 ``trace_events``（仅供一次性回填使用）。"""
        if not records:
            return 0
        rows = []
        for record in records:
            stamp = record.get("ts")
            try:
                parsed = datetime.fromisoformat(str(stamp)) if stamp else datetime.now(UTC)
            except ValueError:
                parsed = datetime.now(UTC)
            payload = {
                key: value
                for key, value in record.items()
                if key not in {"ts", "session_id", "event", "turn_id"}
            }
            rows.append(
                (session_id, parsed, str(record.get("event") or "unknown"), record.get("turn_id"), _json(payload))
            )
        with (
            self._pool.connection() as conn,
            conn.transaction(),
            conn.cursor() as cur,
        ):
            cur.executemany(
                "INSERT INTO trace_events (session_id, ts, event, turn_id, payload)"
                " VALUES (%s, %s, %s, %s, %s)",
                rows,
            )
        return len(rows)

    # ------------------------------------------------------------------ 删除
    def delete_session(self, session_id: str) -> list[tuple[str, str]]:
        with self._pool.connection() as conn, conn.transaction():
            files = conn.execute(
                "SELECT name, sha256 FROM uploads WHERE session_id = %s", (session_id,)
            ).fetchall()
            # 子表都是 ON DELETE CASCADE，删会话行即可；checkpointer 的 4 张表没有外键，
            # 由 manager.delete() 单独调 delete_thread
            conn.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
        return [(row["name"], row["sha256"]) for row in files]

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()


def _json(payload: dict[str, Any]) -> Any:
    """交给 psycopg 的 jsonb 适配器（psycopg3 能直接序列化 dict → jsonb）。"""
    from psycopg.types.json import Jsonb

    return Jsonb(payload)
