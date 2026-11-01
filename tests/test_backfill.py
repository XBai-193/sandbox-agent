"""回填脚本的纯逻辑：分组、编号、幂等判断。不连库（用假 store 钉住行为）。

真库路径由 `test_pg_store.py` / `test_pg_server.py` 覆盖；这里只保证"读文件 → 出一份计划"
和"计划 → 调用序列"这两步是对的——它们才是最容易把老会话导歪的地方。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

from sandbox_agent.server import store
from sandbox_agent.server.history import backfill


class FakeStore:
    """只记录调用序列的假存储。"""

    def __init__(self, existing: set[str] | None = None) -> None:
        self.existing = existing or set()
        self.persisted: list[dict[str, Any]] = []
        self.events: dict[str, int] = {}
        self.deleted: list[str] = []
        self.created: list[tuple[str, str | None]] = []

    def get_session(self, session_id: str):
        if session_id not in self.existing:
            return None
        return type("Row", (), {"turns": 1, "id": session_id})()

    def create_session(self, session_id: str, owner: str | None = None) -> None:
        self.existing.add(session_id)
        self.created.append((session_id, owner))

    def delete_session(self, session_id: str):
        self.deleted.append(session_id)
        return []

    def persist(self, session_id, *, title, turn_seq, uploads, new_messages) -> None:
        self.persisted.append(
            {
                "session_id": session_id,
                "title": title,
                "turn_seq": turn_seq,
                "uploads": uploads,
                "messages": [message.content for message in new_messages],
            }
        )

    def insert_trace_events(self, session_id: str, records: list[dict[str, Any]]) -> int:
        self.events[session_id] = len(records)
        return len(records)


def _session_dir(
    root: Path,
    name: str,
    *,
    turns: list[tuple[str, str]],
    files: list[dict],
    owner: str | None = None,
) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    messages = []
    for question, answer in turns:
        messages.append(HumanMessage(content=question))
        messages.append(AIMessage(content=answer))
    store.write_state(
        directory,
        title=turns[0][0] if turns else "",
        turns=len(turns),
        turn_seq=len(turns),
        files=files,
        messages=messages_to_dict(messages),
        owner=owner,
    )
    (directory / store.TRACE_NAME).write_text(
        "\n".join(
            json.dumps(item, ensure_ascii=False)
            for item in [
                {"event": "session_start", "ts": "2026-10-30T09:00:00+00:00"},
                {"event": "turn", "turn_id": 1, "ts": "2026-10-30T09:01:00+00:00", "question": "问"},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    return directory


def test_plan_groups_messages_into_turns(tmp_path: Path) -> None:
    directory = _session_dir(
        tmp_path,
        "20261030-090000-aaaa",
        turns=[("问题一", "答一"), ("问题二", "答二")],
        files=[{"name": "a.csv", "size": 1, "sha256": "x" * 16}],
        owner="alice",
    )

    plan = backfill.plan_session(directory)
    assert plan is not None
    assert plan["id"] == "20261030-090000-aaaa"
    assert [len(turn) for turn in plan["turns"]] == [2, 2]
    assert plan["uploads"] == [{"name": "a.csv", "size": 1, "sha256": "x" * 16}]
    assert len(plan["trace"]) == 2
    # 归属必须跟着计划进库，否则迁完全变无主（ADR-024）
    assert plan["owner"] == "alice"


def test_plan_skips_unknown_dirs_and_empty_sessions(tmp_path: Path) -> None:
    empty = tmp_path / "20261030-090000-bbbb"
    empty.mkdir()
    (tmp_path / "bench-1").mkdir()
    assert backfill.plan_session(empty) is None
    assert backfill.plan_session(tmp_path / "bench-1") is None


def test_plan_falls_back_to_trace_only_session(tmp_path: Path) -> None:
    """只有 trace.jsonl 的老会话也要能导进来（否则重启就真丢了）。"""
    directory = tmp_path / "20261030-090000-cccc"
    directory.mkdir()
    (directory / store.TRACE_NAME).write_text(
        json.dumps(
            {"event": "turn", "turn_id": 1, "question": "老问题", "answer": "老回答"}, ensure_ascii=False
        )
        + "\n",
        encoding="utf-8",
    )

    plan = backfill.plan_session(directory)
    assert plan is not None
    assert [len(turn) for turn in plan["turns"]] == [2]
    assert plan["title"] == "老问题"


def test_apply_writes_uploads_only_on_last_turn() -> None:
    fake = FakeStore()
    plan = {
        "id": "sid",
        "title": "首个问题",
        "turn_seq": 2,
        "turns": [[HumanMessage(content="q1")], [HumanMessage(content="q2")]],
        "uploads": [{"name": "a.csv", "size": 1, "sha256": "x"}],
        "trace": [{"event": "turn"}],
    }

    backfill.apply_plan(fake, plan, force=False)

    assert [item["turn_seq"] for item in fake.persisted] == [1, 2]
    # persist 是"整份替换"语义：每轮都写一遍文件清单纯属白做工
    assert [item["uploads"] for item in fake.persisted] == [[], plan["uploads"]]
    # 标题只在第一轮写入，后一轮传 None（不覆盖）
    assert [item["title"] for item in fake.persisted] == ["首个问题", None]
    assert fake.events == {"sid": 1}


def test_run_skips_existing_and_force_reimports() -> None:
    plan = {
        "id": "sid",
        "title": "t",
        "turn_seq": 1,
        "turns": [[HumanMessage(content="q")]],
        "uploads": [],
        "trace": [],
    }
    fake = FakeStore(existing={"sid"})

    imported, skipped = backfill.run(fake, [plan], apply=False, force=False)
    assert (imported, skipped) == (0, 1)
    assert fake.persisted == []

    imported, skipped = backfill.run(fake, [plan], apply=True, force=True)
    assert (imported, skipped) == (1, 0)
    assert fake.deleted == ["sid"]  # --force 先删后写
    assert len(fake.persisted) == 1
