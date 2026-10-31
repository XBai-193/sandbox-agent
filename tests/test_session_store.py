"""会话落盘与回看：不依赖 Docker，也不调用模型。"""

from __future__ import annotations

import json
from pathlib import Path

from langchain_core.messages import AIMessage, HumanMessage

from sandbox_agent.server import store


def _write_trace(directory: Path, records: list[dict]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    text = "\n".join(json.dumps(item, ensure_ascii=False) for item in records)
    (directory / "trace.jsonl").write_text(text + "\n", encoding="utf-8")


def test_migrate_from_trace_rebuilds_turns_and_files(tmp_path: Path) -> None:
    """老会话只有 trace：问答与文件清单要能迁出来，否则重启后就是一片空白。"""
    directory = tmp_path / "20260101-120000-ab12"
    _write_trace(
        directory,
        [
            {"event": "session_start", "model": "m"},
            {"event": "file_staged", "name": "a.csv", "size": 12, "sha256": "abcdef0123456789"},
            {"event": "turn", "turn_id": 1, "question": "各区域销售额？", "answer": "华东最高", "status": "ok"},
            {"event": "file_dropped", "name": "a.csv"},
        ],
    )

    state = store.ensure_state(directory)
    assert state["title"] == "各区域销售额？"
    assert state["turns"] == 1
    assert state["files"] == []  # 已移除的文件不该被迁回来
    assert (directory / "state.json").exists()

    messages = store.load_history(directory)
    assert [message.type for message in messages] == ["human", "ai"]
    rendered = store.transcript(messages)
    assert [item["role"] for item in rendered] == ["user", "assistant"]
    assert rendered[1]["content"] == "华东最高"


def test_transcript_hides_attachment_note_and_keeps_tool_steps() -> None:
    """回看时不该看见"【可用数据文件】"这种内部注记，但工具做了什么要留着。"""
    messages = [
        HumanMessage(content="【可用数据文件】a.csv（12 B）\n画个趋势图"),
        AIMessage(
            content="",
            tool_calls=[{"name": "run_python", "args": {"code": "print(1)", "purpose": "画图"}, "id": "t1"}],
        ),
        AIMessage(content="图已生成。"),
    ]

    rendered = store.transcript(messages)
    assert rendered[0]["content"] == "画个趋势图"
    assert rendered[1]["content"] == "图已生成。"
    assert rendered[1]["tools"][0]["name"] == "run_python"
    assert rendered[1]["tools"][0]["code"] == "print(1)"
    assert rendered[1]["tools"][0]["running"] is False


def test_list_records_skips_empty_sessions(tmp_path: Path) -> None:
    """没有提问也没有文件的会话不进列表，否则每点一次新建就多一条空记录。"""
    empty = tmp_path / "20260101-120000-aaaa"
    _write_trace(empty, [{"event": "session_start"}])
    used = tmp_path / "20260101-130000-bbbb"
    _write_trace(used, [{"event": "turn", "turn_id": 1, "question": "问一句", "answer": "答一句"}])
    (tmp_path / "bench-1").mkdir()  # 非 session 目录一律忽略
    (tmp_path / "screenshot.png").write_text("x", encoding="utf-8")

    records = store.list_records(tmp_path, {"20260101-130000-bbbb"})
    assert [item["id"] for item in records] == ["20260101-130000-bbbb"]
    assert records[0]["live"] is True
    assert records[0]["turns"] == 1


def test_write_state_keeps_title_and_history(tmp_path: Path) -> None:
    directory = tmp_path / "20260101-120000-cccc"
    store.write_state(
        directory,
        title="首个问题",
        turns=2,
        files=[{"name": "a.csv", "size": 1, "sha256": "0" * 8}],
        messages=store.dump_history([HumanMessage(content="首个问题"), AIMessage(content="回答")]),
    )

    state = store.read_state(directory)
    assert state is not None
    assert state["title"] == "首个问题"
    assert state["turns"] == 2
    assert store.title_from_history(store.load_history(directory)) == "首个问题"
