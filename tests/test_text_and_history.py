from __future__ import annotations

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from sandbox_agent.agent import normalize_content, trim_turns
from sandbox_agent.sandbox.runtime import _redact
from sandbox_agent.text import strip_ansi, truncate


def test_strip_ansi_removes_ipython_colors() -> None:
    raw = "\x1b[0;31mTypeError\x1b[0m: boom\r\n"
    assert strip_ansi(raw) == "TypeError: boom\n"


def test_truncate_keeps_head_for_results() -> None:
    text = "A" * 100 + "TAIL"
    body, omitted = truncate(text, 20, keep="head")
    assert body.startswith("A" * 20)
    assert omitted == 84


def test_truncate_keeps_tail_for_traceback() -> None:
    text = "HEAD" + "B" * 100 + "KeyError: 'x'"
    body, omitted = truncate(text, 30, keep="tail")
    assert body.endswith("KeyError: 'x'")
    assert omitted == 87


def test_truncate_noop_when_short() -> None:
    body, omitted = truncate("short", 100)
    assert body == "short" and omitted == 0


def test_normalize_content_handles_blocks() -> None:
    assert normalize_content("plain") == "plain"
    assert normalize_content([{"type": "text", "text": "a"}, "b"]) == "a\nb"
    assert normalize_content([{"type": "reasoning", "summary": []}]) == ""


def _turn(index: int) -> list:
    call = AIMessage(
        content="",
        tool_calls=[{"name": "run_python", "args": {"code": "print(1)"}, "id": f"call-{index}"}],
    )
    return [
        HumanMessage(content=f"问题 {index}"),
        call,
        ToolMessage(content="ok", tool_call_id=f"call-{index}"),
        AIMessage(content=f"回答 {index}"),
    ]


def test_trim_turns_keeps_tool_pairs_intact() -> None:
    messages = [message for index in range(5) for message in _turn(index)]
    trimmed = trim_turns(messages, max_turns=2)
    assert len(trimmed) == 8
    assert trimmed[0].content == "问题 3"
    # 每个 AIMessage(tool_calls) 后面必须紧跟同 id 的 ToolMessage
    for index, message in enumerate(trimmed):
        if isinstance(message, AIMessage) and message.tool_calls:
            following = trimmed[index + 1]
            assert isinstance(following, ToolMessage)
            assert following.tool_call_id == message.tool_calls[0]["id"]


def test_trim_noop_when_under_limit() -> None:
    messages = [message for index in range(2) for message in _turn(index)]
    assert trim_turns(messages, max_turns=8) == messages


def test_redact_hides_docker_endpoint() -> None:
    """Docker 端点属于侦察信息，不能原样回显给模型。"""
    raw = "Error while fetching server API version: npipe:////./pipe/dockerDesktopLinuxEngine failed"
    cleaned = _redact(raw)
    assert "dockerDesktopLinuxEngine" not in cleaned
    assert "<docker-endpoint>" in cleaned
