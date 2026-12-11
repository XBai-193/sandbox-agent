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


def test_with_display_marks_last_answer_without_touching_content() -> None:
    """展示版正文只进元信息：模型重读历史时仍是含 [[名字]] 的原文（ADR-018）。"""
    messages = [
        HumanMessage(content="总额多少？"),
        AIMessage(content="先算一下。"),
        AIMessage(content="总额 [[total]] 元。"),
    ]

    patched = store.with_display(messages, "总额 2,815,766 元。")

    assert patched[2].additional_kwargs[store.DISPLAY_KEY] == "总额 2,815,766 元。"
    assert patched[2].content == "总额 [[total]] 元。", "正文被改写了，模型下轮会以为数字是自己写的"
    assert patched[1].additional_kwargs == {}, "只该挂最后一条有正文的回答"
    assert messages[2].additional_kwargs == {}, "原消息不能就地改：checkpointer 还引用着它"


def test_with_display_skips_when_nothing_to_add() -> None:
    """没有可回填的占位符、或这轮没有正文时，不该白存一份重复文本。"""
    messages = [HumanMessage(content="hi"), AIMessage(content="华东最高。")]
    assert store.with_display(messages, "华东最高。") is messages
    assert store.with_display(messages, "") is messages
    only_human = [HumanMessage(content="hi")]
    assert store.with_display(only_human, "无主正文") is only_human


def test_transcript_prefers_display_text() -> None:
    """回看要用回填过的正文，否则刷新一下满屏都是 [[total]]。"""
    messages = store.with_display(
        [HumanMessage(content="总额多少？"), AIMessage(content="总额 [[total]] 元。")],
        "总额 2,815,766 元。",
    )

    assert store.transcript(messages)[1]["content"] == "总额 2,815,766 元。"


def test_display_text_survives_state_round_trip(tmp_path: Path) -> None:
    """落盘再读回来仍要显示数字：展示版正文必须随 state.json 一起往返。"""
    directory = tmp_path / "20260101-120000-cafe"
    messages = store.with_display(
        [HumanMessage(content="总额多少？"), AIMessage(content="总额 [[total]] 元。")],
        "总额 2,815,766 元。",
    )
    store.write_state(
        directory,
        title="总额多少？",
        turns=1,
        files=[],
        messages=store.dump_history(messages),
    )

    rendered = store.transcript(store.load_history(directory))
    assert rendered[1]["content"] == "总额 2,815,766 元。"


def test_display_text_survives_next_turn_append(tmp_path: Path) -> None:
    """第二轮落盘会把整份历史读出来再写回去：上一轮的展示版正文不能被 merge 弄丢。"""
    directory = tmp_path / "20260101-120000-beef"
    first = store.with_display(
        [HumanMessage(content="总额多少？"), AIMessage(content="总额 [[total]] 元。")],
        "总额 2,815,766 元。",
    )
    store.append_state(directory, new_messages=first, title="总额多少？", turn_seq=1)
    store.append_state(
        directory,
        new_messages=[HumanMessage(content="再算一次"), AIMessage(content="还是 [[total]] 元。")],
        turn_seq=2,
    )

    rendered = store.transcript(store.load_history(directory))
    assert rendered[1]["content"] == "总额 2,815,766 元。", "上一轮的展示版正文被覆盖了"
    assert rendered[3]["content"] == "还是 [[total]] 元。", "新一轮还没回填，原文照旧"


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
