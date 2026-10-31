"""PostgreSQL 存储层的契约测试（`-m pg`，需要真实库）。

跑法：

```bash
docker compose -f docker/compose.yaml --profile db up -d --wait
export SANDBOX_AGENT_TEST_PG_DSN=postgresql://sandbox:sandbox@127.0.0.1:5433/sandbox_agent
.venv/Scripts/python.exe -m pytest -q -m pg
```

没设 `SANDBOX_AGENT_TEST_PG_DSN` 时整体 skip —— CI 没有 PostgreSQL，也不会因此变红。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from sandbox_agent.config import Settings
from sandbox_agent.server.history.pg import build_pool, ensure_schema
from sandbox_agent.server.history.pg_store import PgHistoryStore

from .pg_support import require_test_dsn

pytestmark = pytest.mark.pg


@pytest.fixture()
def pool() -> Iterator[Any]:
    dsn = require_test_dsn()
    settings = Settings(_env_file=None, pg_enabled=True, pg_dsn=dsn)
    conn_pool = build_pool(settings)
    ensure_schema(conn_pool)
    with conn_pool.connection() as conn:
        conn.execute("DELETE FROM sessions")  # 级联清掉子表
    try:
        yield conn_pool
    finally:
        conn_pool.close()


@pytest.fixture()
def store(pool: Any) -> PgHistoryStore:
    return PgHistoryStore(Settings(_env_file=None, pg_enabled=True, pg_dsn="postgresql://unused"), pool=pool)


def _turn(index: int) -> list:
    return [
        HumanMessage(content=f"问题 {index}", id=f"h{index}"),
        AIMessage(content=f"答 {index}", id=f"a{index}"),
    ]


def test_create_and_get_roundtrip(store: PgHistoryStore) -> None:
    store.create_session("20261030-120000-abcd")
    row = store.get_session("20261030-120000-abcd")
    assert row is not None
    assert row.turns == 0 and row.title == ""
    assert store.get_session("20261030-999999-zzzz") is None


def test_list_skips_sessions_without_turns(store: PgHistoryStore) -> None:
    store.create_session("20261030-120000-aaaa")  # 没提问过
    store.create_session("20261030-120000-bbbb")
    store.persist(
        "20261030-120000-bbbb",
        title="问一句",
        turn_seq=1,
        uploads=[{"name": "a.csv", "size": 3, "sha256": "0" * 16}],
        new_messages=_turn(0),
    )

    records = store.list_sessions({"20261030-120000-bbbb"})
    assert [item["id"] for item in records] == ["20261030-120000-bbbb"]
    assert records[0]["turns"] == 1
    assert records[0]["files"] == 1
    assert records[0]["live"] is True
    assert records[0]["title"] == "问一句"


def test_persist_is_idempotent(store: PgHistoryStore) -> None:
    """重试或双写不能把轮次刷高、也不能插出第二份消息。"""
    sid = "20261030-120000-cccc"
    for _ in range(2):
        store.persist(
            sid,
            title="问一句",
            turn_seq=1,
            uploads=[],
            new_messages=_turn(0),
        )

    row = store.get_session(sid)
    assert row is not None
    assert row.turns == 1
    transcript = store.transcript(sid)
    assert transcript is not None
    assert [item["role"] for item in transcript.messages] == ["user", "assistant"]
    assert transcript.title == "问一句"


def test_title_is_fixed_after_first_turn(store: PgHistoryStore) -> None:
    sid = "20261030-120000-dddd"
    store.persist(sid, title="第一个问题", turn_seq=1, uploads=[], new_messages=_turn(0))
    store.persist(sid, title="第二个问题", turn_seq=2, uploads=[], new_messages=_turn(1))

    row = store.get_session(sid)
    assert row is not None
    assert row.title == "第一个问题"
    assert row.turns == 2
    assert row.turn_seq == 2


def test_uploads_are_replaced_not_accumulated(store: PgHistoryStore) -> None:
    sid = "20261030-120000-eeee"
    store.persist(
        sid,
        title="t",
        turn_seq=1,
        uploads=[{"name": "a.csv", "size": 1, "sha256": "x" * 16}],
        new_messages=_turn(0),
    )
    store.persist(
        sid,
        title=None,
        turn_seq=1,
        uploads=[{"name": "b.csv", "size": 2, "sha256": "y" * 16}],
        new_messages=[],
    )

    row = store.get_session(sid)
    assert row is not None
    assert [item["name"] for item in row.uploads] == ["b.csv"]


def test_load_window_returns_recent_turns(store: PgHistoryStore) -> None:
    sid = "20261030-120000-ffff"
    for index in range(4):
        store.persist(sid, title="t", turn_seq=index + 1, uploads=[], new_messages=_turn(index))

    window = store.load_window(sid, 2)
    contents = [message.content for message in window]
    assert "问题 2" in contents and "问题 3" in contents
    assert "问题 1" not in contents


def test_delete_cascades_and_returns_files(store: PgHistoryStore) -> None:
    sid = "20261030-120000-1111"
    store.persist(
        sid,
        title="t",
        turn_seq=1,
        uploads=[{"name": "a.csv", "size": 1, "sha256": "z" * 16}],
        new_messages=_turn(0),
    )

    files = store.delete_session(sid)
    assert files == [("a.csv", "z" * 16)]
    assert store.get_session(sid) is None
    assert store.transcript(sid) is None


def test_ensure_schema_is_idempotent(pool: Any) -> None:
    ensure_schema(pool)
    ensure_schema(pool)  # 第二次不该因为 duplicate key on pg_type 炸掉


def test_upload_before_any_question_does_not_null_title(store: PgHistoryStore) -> None:
    """上传文件时 manager.persist 传 title=None、new_messages=None。

    曾经这里把 title 写成 NULL → 撞 NOT NULL → **整个事务回滚**，
    上传登记静默丢失（日志里只有一条 warning）。这条用例钉住"文件清单必须落库"。
    """
    sid = "20261030-120000-2222"
    store.create_session(sid)

    store.persist(
        sid,
        title=None,
        turn_seq=0,
        uploads=[{"name": "a.csv", "size": 3, "sha256": "0" * 16}],
        new_messages=[],
    )

    row = store.get_session(sid)
    assert row is not None
    assert row.title == ""  # 不是 None，也没抛 NotNullViolation
    assert [item["name"] for item in row.uploads] == ["a.csv"]
    assert store.list_sessions(set()) == []  # 没提问过，仍不进左侧栏


def test_failed_turn_without_messages_does_not_null_title(store: PgHistoryStore) -> None:
    """连 human 都没来得及落盘的轮次（沙箱不可用、进程被杀）也走同一句 UPDATE。"""
    sid = "20261030-120000-3333"
    store.create_session(sid)

    store.persist(sid, title=None, turn_seq=1, uploads=[], new_messages=[])

    row = store.get_session(sid)
    assert row is not None
    assert row.title == ""
    assert row.turn_seq == 1
    assert row.turns == 0

