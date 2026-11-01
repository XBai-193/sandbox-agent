"""PostgreSQL 账号存储与会话归属（`-m pg`，需要真实库）。

没设 ``SANDBOX_AGENT_TEST_PG_DSN`` 时整体 skip；库名必须含 test（fixture 会清表）。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest
from langchain_core.messages import HumanMessage

from sandbox_agent.config import Settings
from sandbox_agent.server.auth import PgUserStore, hash_password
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
        conn.execute("DELETE FROM users")
    try:
        yield conn_pool
    finally:
        conn_pool.close()


@pytest.fixture()
def store(pool: Any) -> PgHistoryStore:
    unused = Settings(_env_file=None, pg_enabled=True, pg_dsn="postgresql://unused")
    return PgHistoryStore(unused, pool=pool)


def test_pg_user_store_create_and_lookup(pool: Any) -> None:
    unused = Settings(_env_file=None, pg_enabled=True, pg_dsn="postgresql://unused")
    users = PgUserStore(unused, pool=pool)
    assert users.create("alice", hash_password("password123"))
    assert users.get_hash("alice") is not None
    assert users.get_hash("bob") is None
    # 主键冲突 = 重名；不能覆盖原密码
    assert not users.create("alice", hash_password("hijack123"))
    assert users.get_hash("alice") == users.get_hash("alice")


def test_session_owner_roundtrip(store: PgHistoryStore) -> None:
    store.create_session("20261030-090000-aaaa", owner="alice")
    row = store.get_session("20261030-090000-aaaa")
    assert row is not None
    assert row.owner == "alice"

    # 重复 create（persist 内部也会走同一条 ON CONFLICT）不得覆盖已有归属
    store.create_session("20261030-090000-aaaa", owner="bob")
    again = store.get_session("20261030-090000-aaaa")
    assert again is not None
    assert again.owner == "alice"


def test_list_sessions_filters_by_owner(store: PgHistoryStore) -> None:
    store.create_session("20261030-090000-aaaa", owner="alice")
    store.create_session("20261030-090000-bbbb", owner="bob")
    store.create_session("20261030-090000-cccc", owner=None)  # 老会话：无主
    for session_id in ("20261030-090000-aaaa", "20261030-090000-bbbb", "20261030-090000-cccc"):
        store.persist(
            session_id,
            title="t",
            turn_seq=1,
            uploads=[],
            new_messages=[HumanMessage(content="q")],
        )

    alice_ids = {item["id"] for item in store.list_sessions(set(), owner="alice")}
    assert alice_ids == {"20261030-090000-aaaa", "20261030-090000-cccc"}
    bob_ids = {item["id"] for item in store.list_sessions(set(), owner="bob")}
    assert bob_ids == {"20261030-090000-bbbb", "20261030-090000-cccc"}
    # 登录未启用（owner=None）：不过滤
    all_ids = {item["id"] for item in store.list_sessions(set())}
    assert all_ids == {"20261030-090000-aaaa", "20261030-090000-bbbb", "20261030-090000-cccc"}


def test_schema_idempotent_with_owner_and_users(pool: Any) -> None:
    """老库升级路径：ALTER ADD COLUMN IF NOT EXISTS + users 表重复执行不报错。"""
    ensure_schema(pool)
    ensure_schema(pool)
    with pool.connection() as conn:
        column = conn.execute(
            "SELECT 1 FROM information_schema.columns"
            " WHERE table_name = 'sessions' AND column_name = 'owner'"
        ).fetchone()
        users = conn.execute(
            "SELECT 1 FROM information_schema.tables WHERE table_name = 'users'"
        ).fetchone()
    assert column is not None
    assert users is not None
