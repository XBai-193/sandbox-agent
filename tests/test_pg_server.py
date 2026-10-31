"""PostgreSQL + checkpointer 的端到端接线（`-m pg`）。

两件事只有连真库才测得出：
1. **上下文真的落库了**：换一个 agent（模拟进程重启）仍能接上前一轮；
2. 删会话时 checkpointer 的 4 张表也跟着清掉（它们没有外键，只能显式 delete_thread）。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import AIMessage, HumanMessage

from sandbox_agent.agent import build_agent
from sandbox_agent.config import Settings
from sandbox_agent.runner import execute_turn
from sandbox_agent.server.history.pg import PgBackend, build_pg_backend
from sandbox_agent.server.history.pg_store import PgHistoryStore
from sandbox_agent.server.manager import SessionManager, WebSession

from .fakes import fake_session
from .pg_support import require_test_dsn
from .scripted_model import ScriptedChatModel
from .test_checkpoint_turns import SpyModel

pytestmark = pytest.mark.pg


@pytest.fixture()
def pg_settings(tmp_path: Path) -> Settings:
    dsn = require_test_dsn()
    return Settings(
        _env_file=None,
        pg_enabled=True,
        pg_dsn=dsn,
        pg_pool_max_size=4,
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspace",
        skills_dir=tmp_path / "skills",
    )


@pytest.fixture()
def backend(pg_settings: Settings) -> Iterator[PgBackend]:
    record = build_pg_backend(pg_settings)
    with record.pool.connection() as conn:
        conn.execute("DELETE FROM sessions")
        conn.execute("DELETE FROM checkpoints")
        conn.execute("DELETE FROM checkpoint_writes")
        conn.execute("DELETE FROM checkpoint_blobs")
    try:
        yield record
    finally:
        record.close()


def test_thread_survives_new_agent(
    pg_settings: Settings, backend: PgBackend, tmp_path: Path
) -> None:
    """换一个 agent（等价于重启进程）后，上下文必须还在——这正是"存 PG"的意义。"""
    thread_id = "20261030-130000-1111"

    first_model = SpyModel(responses=[AIMessage(content="第一答")])
    first_session = fake_session(pg_settings, tmp_path / "a", thread_id=thread_id)
    first_agent = build_agent(
        first_session, model=first_model, checkpointer=backend.checkpointer
    )
    execute_turn(first_session, first_agent, "第一个问题")

    second_model = SpyModel(responses=[AIMessage(content="第二答")])
    second_session = fake_session(pg_settings, tmp_path / "b", thread_id=thread_id)
    second_agent = build_agent(
        second_session, model=second_model, checkpointer=backend.checkpointer
    )
    execute_turn(second_session, second_agent, "第二个问题")

    seen = [str(message.content) for message in second_model.seen[0]]
    assert "第一个问题" in seen
    assert "第一答" in seen
    assert seen.count("第二个问题") == 1


def test_delete_thread_clears_checkpoints(
    pg_settings: Settings, backend: PgBackend, tmp_path: Path
) -> None:
    thread_id = "20261030-130000-2222"
    session = fake_session(pg_settings, tmp_path, thread_id=thread_id)
    agent = build_agent(
        session,
        model=ScriptedChatModel(responses=[AIMessage(content="答")]),
        checkpointer=backend.checkpointer,
    )
    execute_turn(session, agent, "问题")

    backend.checkpointer.delete_thread(thread_id)
    with backend.pool.connection() as conn:
        left = conn.execute(
            "SELECT count(*) AS n FROM checkpoints WHERE thread_id = %s", (thread_id,)
        ).fetchone()
    assert left["n"] == 0


def _offline_session(settings: Settings, session_id: str, tracer: Any = None) -> Any:
    """建一个**不碰 Docker** 的 Session：``pool`` 非 None 就不会去租容器。"""
    from types import SimpleNamespace

    from sandbox_agent.session import Session

    return Session.create(settings, session_id, pool=SimpleNamespace(), tracer=tracer)


def test_manager_persists_and_deletes_through_pg(
    pg_settings: Settings, backend: PgBackend, tmp_path: Path
) -> None:
    """manager 的三条主路径（落盘 / 列出 / 删除）走通 PG 实现。"""
    store_ = PgHistoryStore(pg_settings, pool=backend.pool)
    manager = SessionManager(
        pg_settings,
        agent_factory=lambda session: None,
        store_=store_,
        checkpointer=backend.checkpointer,
    )
    sid = "20261030-130000-5555"
    store_.create_session(sid)
    web_session = WebSession(id=sid, session=_offline_session(pg_settings, sid), agent=None)

    assert manager.list_sessions() == []  # 没提问过不进列表
    manager.persist(
        web_session,
        new_messages=[HumanMessage(content="问题", id="h1"), AIMessage(content="答", id="a1")],
    )

    listed = manager.list_sessions()
    assert [item["id"] for item in listed] == [sid]
    assert listed[0]["turns"] == 1
    record = manager.transcript(sid)
    assert record is not None
    assert [item["role"] for item in record.messages] == ["user", "assistant"]

    existed, files = manager.delete(sid)
    assert existed is True
    assert files == []


def test_session_start_is_traced_to_pg(
    pg_settings: Settings, backend: PgBackend, tmp_path: Path
) -> None:
    """轨迹落 PG 时，``session_start`` 必须能写进去——这要求会话行先于 tracer 建立。"""
    from sandbox_agent.server.history.pg_trace import PgTracer

    store_ = PgHistoryStore(pg_settings, pool=backend.pool)
    sid = "20261030-130000-6666"
    store_.create_session(sid)  # 顺序：先有行，否则 trace_events 的外键会拒绝
    session = _offline_session(pg_settings, sid, tracer=PgTracer(backend.pool, sid))

    with backend.pool.connection() as conn:
        rows = conn.execute(
            "SELECT event FROM trace_events WHERE session_id = %s ORDER BY seq", (sid,)
        ).fetchall()
    session.close()
    assert [row["event"] for row in rows] == ["session_start"]


def test_seed_window_reads_persisted_history(
    pg_settings: Settings, backend: PgBackend, tmp_path: Path
) -> None:
    """老会话首次对话的播种来源：从 session_messages 读最近 N 轮。"""
    store_ = PgHistoryStore(pg_settings, pool=backend.pool)
    sid = "20261030-130000-3333"
    for index in range(3):
        store_.persist(
            sid,
            title="老会话",
            turn_seq=index + 1,
            uploads=[],
            new_messages=[
                HumanMessage(content=f"问题{index}", id=f"h{index}"),
                AIMessage(content=f"答{index}", id=f"a{index}"),
            ],
        )

    window: list[Any] = store_.load_window(sid, 2)
    contents = [message.content for message in window]
    assert "问题2" in contents
    assert "问题0" not in contents
