"""轮次窗口的三个纯函数：按 id 取新增、按轮算待删 id、识别伪人类消息。

这些函数不碰数据库也不碰图，但 checkpointer 上线后所有"取本轮增量"和"裁剪上下文"
都走它们，出错的表现是上下文错位或 OpenAI 接口 400，所以单独钉住。
"""

from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from sandbox_agent.agent import thread_prune_ids, trim_turns
from sandbox_agent.runner import CONTINUE_SOURCE, REVISION_SOURCE, take_new
from sandbox_agent.turns import is_real_turn_start, is_synthetic_human


def _pinned(index: int) -> HumanMessage:
    """``SkillsMiddleware`` 注入的技能正文：人类外观，但不是提问。"""
    return HumanMessage(
        content=f"技能正文 {index}", id=f"pin-{index}", additional_kwargs={"lc_source": "pinned_skill"}
    )


def _turn(index: int) -> list:
    call = AIMessage(
        content="",
        id=f"ai-call-{index}",
        tool_calls=[{"name": "run_python", "args": {"code": "print(1)"}, "id": f"call-{index}"}],
    )
    return [
        HumanMessage(content=f"问题 {index}", id=f"human-{index}"),
        call,
        ToolMessage(content="ok", id=f"tool-{index}", tool_call_id=f"call-{index}"),
        AIMessage(content=f"回答 {index}", id=f"ai-{index}"),
    ]


# --------------------------------------------------------------- take_new


def test_take_new_returns_only_unknown_ids() -> None:
    known = {"human-1", "ai-1"}
    messages = [
        HumanMessage(content="问题 1", id="human-1"),
        AIMessage(content="回答 1", id="ai-1"),
        HumanMessage(content="问题 2", id="human-2"),
        AIMessage(content="回答 2", id="ai-2"),
    ]
    fresh = take_new(messages, known)
    assert [message.id for message in fresh] == ["human-2", "ai-2"]


def test_take_new_does_not_depend_on_position() -> None:
    """旧实现用 `messages[len(trimmed):]`，裁剪后偏移就错；差集与位置无关。"""
    known = {"a", "b", "c"}
    messages = [
        HumanMessage(content="老", id="a"),
        HumanMessage(content="新", id="x"),
        AIMessage(content="老", id="b"),
    ]
    assert [message.id for message in take_new(messages, known)] == ["x"]


def test_take_new_treats_idless_message_as_new() -> None:
    """没有 id 的消息不可能命中已知集合；当成新增，别静默丢掉。"""
    fresh = take_new([HumanMessage(content="无 id")], {"whatever"})
    assert len(fresh) == 1


def test_take_new_handles_empty() -> None:
    assert take_new(None, {"a"}) == []
    assert take_new([], {"a"}) == []


# --------------------------------------------------------- thread_prune_ids


def test_thread_prune_ids_drops_oldest_turns() -> None:
    messages = [message for index in range(3) for message in _turn(index)]
    dropped = thread_prune_ids(messages, keep_turns=1)
    assert dropped == [
        "human-0",
        "ai-call-0",
        "tool-0",
        "ai-0",
        "human-1",
        "ai-call-1",
        "tool-1",
        "ai-1",
    ]


def test_thread_prune_ids_noop_under_limit() -> None:
    messages = [message for index in range(2) for message in _turn(index)]
    assert thread_prune_ids(messages, keep_turns=8) == []
    assert thread_prune_ids(messages, keep_turns=0) == []
    assert thread_prune_ids([], keep_turns=1) == []


def test_thread_prune_ids_never_splits_tool_pairs() -> None:
    """裁完剩下的消息里，AIMessage(tool_calls) 必须紧跟同 id 的 ToolMessage。"""
    messages = [message for index in range(5) for message in _turn(index)]
    dropped = set(thread_prune_ids(messages, keep_turns=2))
    kept = [message for message in messages if message.id not in dropped]

    assert kept[0].id == "human-3"
    for index, message in enumerate(kept):
        if isinstance(message, AIMessage) and message.tool_calls:
            following = kept[index + 1]
            assert isinstance(following, ToolMessage)
            assert following.tool_call_id == message.tool_calls[0]["id"]


def test_thread_prune_ids_ignores_synthetic_human_as_boundary() -> None:
    """技能正文排在提问前时，按默认 human 切轮会把"最近 2 轮"算错。"""
    messages = []
    for index in range(3):
        messages.extend([_pinned(index), *_turn(index)])

    # 默认切轮：每个 pin 自己占一轮 → 3 轮变成 7 轮，保留 2 轮时连第 2 个提问一起删掉
    naive = thread_prune_ids(messages, keep_turns=2)
    assert "human-1" in naive
    assert "human-2" not in naive

    # 按真实提问切轮：保留最后 2 轮。pin-1 排在提问 1 之前，属于第 0 轮，跟着一起删
    dropped = thread_prune_ids(messages, keep_turns=2, is_boundary=is_real_turn_start)
    assert dropped == ["pin-0", "human-0", "ai-call-0", "tool-0", "ai-0", "pin-1"]


def test_trim_turns_accepts_custom_boundary() -> None:
    messages = []
    for index in range(3):
        messages.extend([_pinned(index), *_turn(index)])

    assert len(trim_turns(messages, max_turns=2)) == 5  # pin 各自成轮，窗口只剩半轮
    kept = trim_turns(messages, max_turns=2, is_boundary=is_real_turn_start)
    assert [message.id for message in kept] == [
        "human-1",
        "ai-call-1",
        "tool-1",
        "ai-1",
        "pin-2",
        "human-2",
        "ai-call-2",
        "tool-2",
        "ai-2",
    ]


# ------------------------------------------------------ 伪人类消息的识别


def test_is_synthetic_human_recognises_injected_sources() -> None:
    assert is_synthetic_human(_pinned(0))
    assert is_synthetic_human(HumanMessage(content="续写", additional_kwargs={"lc_source": CONTINUE_SOURCE}))
    assert is_synthetic_human(HumanMessage(content="返工", additional_kwargs={"lc_source": REVISION_SOURCE}))


def test_is_synthetic_human_excludes_real_question_and_ai() -> None:
    assert not is_synthetic_human(HumanMessage(content="真的问题", additional_kwargs={}))
    assert not is_synthetic_human(AIMessage(content="回答"))
    assert not is_real_turn_start(_pinned(0))
    assert is_real_turn_start(HumanMessage(content="真的问题"))
