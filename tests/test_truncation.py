"""输出截断守卫：被 max_tokens 截断时自动补发「继续」，别让任务停在半路。

背景（2026-10-29 线上实测）：思考型模型的 reasoning token 也计入 max_tokens。
"综合结论"那一步思考链吃满预算后，生成停在"正文写完、工具调用将出未出"的边界，
网关把不完整的工具调用整个丢弃 → 末条 AI 消息只剩正文、没有 tool_calls →
`create_agent` 认为"没有工具要调"正常收轮，日志里一行错误都没有。

所以这里断言两件事：
1. 检测得准：finish_reason=length 与 usage 顶格两条信号都要认；
2. 续得上：自动补发的「继续」要带完整历史，续出来的内容成为本轮最终答复，并写进轨迹。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage

from sandbox_agent.config import Settings
from sandbox_agent.runner import (
    _CONTINUE_PROMPT,
    _TRUNCATION_NOTE,
    _WRAPUP_PROMPT,
    execute_turn,
    summarize_llm_calls,
    truncated_response,
)
from sandbox_agent.trace import Tracer


class _SequencedAgent:
    """按调用顺序返回预置结果；元素是消息列表或异常，用来模拟"截断 → 续写"。"""

    def __init__(self, batches: list[Any]) -> None:
        self.batches = list(batches)
        self.payloads: list[dict] = []

    def invoke(self, payload: dict, config: dict | None = None) -> dict:
        self.payloads.append(payload)
        index = min(len(self.payloads) - 1, len(self.batches) - 1)
        batch = self.batches[index]
        if isinstance(batch, Exception):
            raise batch
        return {"messages": [*payload["messages"], *batch]}


def _session(settings: Settings, directory: Path) -> SimpleNamespace:
    """只保留 execute_turn 用到的接口：不碰容器，也不依赖 Session.create。"""
    return SimpleNamespace(
        settings=settings,
        directory=directory,
        tracer=Tracer(directory / "trace.jsonl", "sid"),
        runtime=SimpleNamespace(stats={"executions": 0}),
        uploads={},
        pinned_skills=set(),
        turn_seq=0,
        ensure_runtime=lambda **_: True,
        attachment_note=lambda: "",
    )


def _records(directory: Path) -> list[dict]:
    path = directory / "trace.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _truncated(text: str = "我先确认口径——看 reason 里阶段关键词的分布。") -> AIMessage:
    """截断收尾的真实形态：正文完整、没有 tool_calls、finish_reason=length。"""
    return AIMessage(
        content=text,
        response_metadata={"finish_reason": "length"},
        usage_metadata={"input_tokens": 900, "output_tokens": 8192, "total_tokens": 9092},
    )


def _finished(text: str = "## 结论\n随遇/随机接入 126 次，占已归因的 44.1%。") -> AIMessage:
    return AIMessage(
        content=text,
        response_metadata={"finish_reason": "stop"},
        usage_metadata={"input_tokens": 1200, "output_tokens": 260, "total_tokens": 1460},
    )


# ------------------------------------------------------------------ 检测


def test_truncated_response_prefers_finish_reason() -> None:
    assert truncated_response(_truncated(), max_tokens=8192) is True
    assert truncated_response(_finished(), max_tokens=8192) is False
    assert truncated_response(None, max_tokens=8192) is False
    # Anthropic 系的写法是 max_tokens，语义相同
    anthropic_style = AIMessage(content="半截", response_metadata={"finish_reason": "max_tokens"})
    assert truncated_response(anthropic_style, max_tokens=8192) is True


def test_truncated_response_falls_back_to_usage_when_gateway_omits_reason() -> None:
    """有些网关不返回 finish_reason：output_tokens 顶格就是截断的信号。"""
    message = AIMessage(
        content="半截",
        usage_metadata={"input_tokens": 10, "output_tokens": 8192, "total_tokens": 8202},
    )
    assert truncated_response(message, max_tokens=8192) is True
    # 预算调大后同一条消息不再是截断：阈值必须跟着配置走
    assert truncated_response(message, max_tokens=16384) is False


def test_summarize_llm_calls_keeps_only_ai_messages() -> None:
    calls = summarize_llm_calls(
        [
            HumanMessage(content="问题"),
            _truncated(),
            AIMessage(content="", tool_calls=[{"name": "run_python", "args": {}, "id": "c1"}]),
            _finished(),
        ]
    )
    assert [call["finish_reason"] for call in calls] == ["length", None, "stop"]
    assert calls[0]["output_tokens"] == 8192
    # 思考 token 用来识别"在被规则或口径绕住"：顶格 + 思考占大头 = 不是在干活
    assert calls[0]["reasoning_tokens"] is None  # 测试消息没带 output_token_details


def test_summarize_llm_calls_records_reasoning_tokens() -> None:
    message = AIMessage(
        content="结论",
        usage_metadata={
            "input_tokens": 100,
            "output_tokens": 900,
            "total_tokens": 1000,
            "output_token_details": {"reasoning": 750},
        },
    )
    calls = summarize_llm_calls([message])
    assert calls[0]["reasoning_tokens"] == 750


# ------------------------------------------------------------------ 续写


def test_truncated_turn_auto_continues(settings: Settings, tmp_path: Path) -> None:
    config = settings.model_copy(update={"max_tokens": 8192, "max_continues": 2})
    session = _session(config, tmp_path)
    agent = _SequencedAgent([[_truncated()], [_finished()]])

    outcome = execute_turn(session, agent, [], "统计主因各阶段次数和占比")

    # 续出来的内容才是本轮答复：不能把半截旁白交给用户
    assert outcome.answer.startswith("## 结论")
    assert outcome.continues == 1
    assert outcome.truncated is False
    assert len(agent.payloads) == 2

    # 续写请求必须带完整历史，最后一条是「截断续写」提示
    tail = agent.payloads[1]["messages"][-1]
    assert tail.type == "human"
    assert tail.content == _CONTINUE_PROMPT
    # 截断的那条 AI 消息不能被重复投喂（历史里只能有一份）
    contents = [message.content for message in agent.payloads[1]["messages"]]
    assert contents.count(_truncated().content) == 1

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["truncation"] == {"continues": 1, "resolved": True}
    assert [call["finish_reason"] for call in turn["llm_calls"]] == ["length", "stop"]
    assert turn["status"] == "ok"


def test_continue_disabled_marks_answer_instead(settings: Settings, tmp_path: Path) -> None:
    """关掉自动续写也不能装作没事：正文要附提示，轨迹要有记录。"""
    config = settings.model_copy(update={"max_tokens": 8192, "continue_on_truncation": False})
    session = _session(config, tmp_path)
    agent = _SequencedAgent([[_truncated()]])

    outcome = execute_turn(session, agent, [], "统计各阶段占比")

    assert len(agent.payloads) == 1
    assert outcome.continues == 0
    assert outcome.truncated is True
    assert outcome.answer.endswith(_TRUNCATION_NOTE)

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["truncation"] == {"continues": 0, "resolved": False}


def test_continues_stop_at_budget(settings: Settings, tmp_path: Path) -> None:
    """续写次数有上限：模型每次都截断时不能无限重试。"""
    config = settings.model_copy(update={"max_tokens": 8192, "max_continues": 2})
    session = _session(config, tmp_path)
    agent = _SequencedAgent([[_truncated()], [_truncated("还是半截")], [_truncated("仍然半截")]])

    outcome = execute_turn(session, agent, [], "统计各阶段占比")

    assert len(agent.payloads) == 3  # 首轮 + 2 次续写
    assert outcome.continues == 2
    assert outcome.truncated is True
    assert outcome.answer.endswith(_TRUNCATION_NOTE)


def test_continue_failure_keeps_partial_answer(settings: Settings, tmp_path: Path) -> None:
    """续写本身报错时沿用已有结果，不要让整轮失败。"""
    config = settings.model_copy(update={"max_tokens": 8192, "max_continues": 2})
    session = _session(config, tmp_path)
    agent = _SequencedAgent([[_truncated()], RuntimeError("gateway 502")])

    outcome = execute_turn(session, agent, [], "统计各阶段占比")

    assert outcome.error is None
    assert outcome.continues == 1
    assert outcome.truncated is True
    assert outcome.answer.endswith(_TRUNCATION_NOTE)


def test_plain_turn_does_not_continue(settings: Settings, tmp_path: Path) -> None:
    """没截断就一次都不该多调——守卫不能变成常态化的二次调用。"""
    session = _session(settings, tmp_path)
    agent = _SequencedAgent([[_finished()]])

    outcome = execute_turn(session, agent, [], "随便问问")

    assert len(agent.payloads) == 1
    assert outcome.continues == 0
    assert outcome.truncated is False
    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert "truncation" not in turn


def test_last_attempt_uses_wrap_up_prompt(settings: Settings, tmp_path: Path) -> None:
    """最后一次续写必须改成"收尾"：宁可给带缺口的结论，也不要再交半截计划。"""
    config = settings.model_copy(update={"max_tokens": 8192, "max_continues": 2})
    session = _session(config, tmp_path)
    agent = _SequencedAgent([[_truncated("第一节…")], [_truncated("第二节…")], [_finished()]])

    outcome = execute_turn(session, agent, [], "统计各阶段占比")

    assert len(agent.payloads) == 3
    assert agent.payloads[1]["messages"][-1].content == _CONTINUE_PROMPT
    assert agent.payloads[2]["messages"][-1].content == _WRAPUP_PROMPT
    assert outcome.continues == 2
    assert outcome.truncated is False


def test_stalled_continue_switches_to_wrap_up(settings: Settings, tmp_path: Path) -> None:
    """续写正文与上次实质相同 = 在原地打转：立刻改收尾，收尾仍打转就停。"""
    config = settings.model_copy(update={"max_tokens": 8192, "max_continues": 3})
    session = _session(config, tmp_path)
    same = "我先确认口径——看 reason 里阶段关键词的分布。"
    agent = _SequencedAgent([[_truncated(same)]] * 5)

    outcome = execute_turn(session, agent, [], "统计各阶段占比")

    # 第 1 次继续 → 没新内容 → 第 2 次改收尾 → 仍没新内容 → 停（第 3 次不再烧）
    assert len(agent.payloads) == 3
    assert outcome.continues == 2
    assert outcome.truncated is True
    assert agent.payloads[1]["messages"][-1].content == _CONTINUE_PROMPT
    assert agent.payloads[2]["messages"][-1].content == _WRAPUP_PROMPT


def test_reasoning_effort_is_passed_to_model(settings: Settings) -> None:
    """源头修法：把网关默认的 xhigh 降到 medium，思考仍然开，只是不再无限膨胀。"""
    from sandbox_agent.agent import build_chat_model

    plain = build_chat_model(settings.model_copy(update={"reasoning_effort": ""}))
    assert plain.reasoning_effort is None  # 空 = 不传，用网关默认
    tuned = build_chat_model(settings.model_copy(update={"reasoning_effort": "medium"}))
    assert tuned.reasoning_effort == "medium"
