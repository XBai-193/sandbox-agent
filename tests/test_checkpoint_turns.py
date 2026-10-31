"""checkpointer 接管上下文的端到端回归：用**真的** `create_agent` + `InMemorySaver`。

为什么不能只靠 ``ThreadedFakeAgent``：假体自己实现了"全量返回"，所以它验证的是
runner 的切片逻辑，验证不了 LangGraph 真实的三件事——

1. 上下文是否真的跨轮累积（不再由 runner 手工拼 messages）；
2. ``RemoveMessage`` 指向不存在的 id 会抛 ``ValueError``（已实测），裁剪必须先求交；
3. 老会话播种只在第一次生效，且不能把播种内容当成"本轮新增"重复落盘。

换成 `PostgresSaver` 时这些语义完全一致，所以这套用例是 PG 路径的替身。
"""

from __future__ import annotations

from pathlib import Path

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import Field

from sandbox_agent.agent import build_agent
from sandbox_agent.config import Settings
from sandbox_agent.runner import execute_turn

from .fakes import fake_session
from .scripted_model import ScriptedChatModel


class SpyModel(ScriptedChatModel):
    """记录每次被调用时看到的上下文，用来断言"历史到底有没有接上"。"""

    seen: list[list[BaseMessage]] = Field(default_factory=list)

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[no-untyped-def]
        self.seen.append(list(messages))
        return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)


def _contents(model: SpyModel, call: int) -> list[str]:
    return [str(getattr(message, "content", "")) for message in model.seen[call]]


def test_second_turn_sees_first_turn(settings: Settings, tmp_path: Path) -> None:
    """上下文由 thread state 提供：第二轮必须能看见第一轮的问答。"""
    session = fake_session(settings, tmp_path)
    model = SpyModel(responses=[AIMessage(content="第一答"), AIMessage(content="第二答")])
    agent = build_agent(session, model=model)

    first = execute_turn(session, agent, "第一个问题")
    second = execute_turn(session, agent, "第二个问题")

    assert first.answer == "第一答"
    assert second.answer == "第二答"

    contents = _contents(model, 1)
    assert "第一个问题" in contents
    assert "第一答" in contents
    # 本轮问题不能因为"重发全量"而出现两次
    assert contents.count("第二个问题") == 1


def test_outcome_carries_only_this_turn(settings: Settings, tmp_path: Path) -> None:
    """下标切片换成差集后，本轮新增消息不能夹带上文。"""
    session = fake_session(settings, tmp_path)
    model = SpyModel(responses=[AIMessage(content="第一答"), AIMessage(content="第二答")])
    agent = build_agent(session, model=model)

    execute_turn(session, agent, "第一个问题")
    second = execute_turn(session, agent, "第二个问题")

    assert [(message.type) for message in second.messages] == ["human", "ai"]
    assert str(second.messages[0].content) == "第二个问题"
    assert str(second.messages[1].content) == "第二答"


def test_window_drops_old_turns(settings: Settings, tmp_path: Path) -> None:
    """history_turns 仍然生效：模型只看到最近 N 轮，旧轮次在下一轮开头被 RemoveMessage 删掉。"""
    config = settings.model_copy(update={"history_turns": 2})
    session = fake_session(config, tmp_path)
    model = SpyModel(responses=[AIMessage(content=f"答{index}") for index in range(4)])
    agent = build_agent(session, model=model)

    for index in range(4):
        execute_turn(session, agent, f"问题{index}")

    last = _contents(model, 3)
    assert "问题0" not in last
    assert "问题1" not in last
    assert "问题2" in last  # 窗口 = 上一轮 + 本轮
    assert last.count("问题3") == 1


def test_unknown_removal_ids_are_ignored(settings: Settings, tmp_path: Path) -> None:
    """``RemoveMessage`` 指向不存在的 id 会抛 ValueError，所以待删列表必须先求交。"""
    session = fake_session(settings, tmp_path)
    session.pending_removal_ids = ["ghost-id"]
    agent = build_agent(session, model=ScriptedChatModel(responses=[AIMessage(content="ok")]))

    outcome = execute_turn(session, agent, "随便问问")

    assert outcome.error is None
    assert outcome.answer == "ok"
    assert session.pending_removal_ids == []


def test_seed_history_is_used_once(settings: Settings, tmp_path: Path) -> None:
    """老会话首次对话播种历史：只播一次，且不能把播种内容当成本轮新增重复落盘。"""
    seeds = [HumanMessage(content="老问题", id="seed-1"), AIMessage(content="老回答", id="seed-2")]
    session = fake_session(settings, tmp_path, seed_messages=lambda: list(seeds))
    model = SpyModel(responses=[AIMessage(content="新答一"), AIMessage(content="新答二")])
    agent = build_agent(session, model=model)

    first = execute_turn(session, agent, "新问题一")
    assert "老问题" in _contents(model, 0)
    # 播种内容不是"本轮新增"：落盘必须只拿到 human + ai
    assert [message.type for message in first.messages] == ["human", "ai"]
    assert all(str(message.content) not in {"老问题", "老回答"} for message in first.messages)

    execute_turn(session, agent, "新问题二")
    contents = _contents(model, 1)
    assert contents.count("老问题") == 1  # 第二次没有重复播种
    assert "新答一" in contents


SKILL_TEXT = """\
---
name: demo
description: 演示技能：把一堆记录算成一张表
metadata:
  keywords: 演示, 接入时延, 数据接入
---
# Demo

正文第一段。
"""


def test_pinned_skill_does_not_accumulate(settings: Settings, tmp_path: Path) -> None:
    """技能正文只服务本轮：下一轮开头必须从 thread 删掉，否则每轮一份塞满上下文。"""
    from sandbox_agent.runner import _is_pinned_skill
    from sandbox_agent.skills import scan_skills

    skill_dir = settings.skills_dir / "demo"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")
    assert scan_skills(settings), "技能没被扫到，后面的 pin 断言就没有意义了"

    session = fake_session(settings, tmp_path)
    model = SpyModel(responses=[AIMessage(content="答一"), AIMessage(content="答二")])
    agent = build_agent(session, model=model)
    config = {"configurable": {"thread_id": session.thread_id}}

    execute_turn(session, agent, "看下接入时延")
    first_state = agent.get_state(config).values["messages"]
    assert any(_is_pinned_skill(message) for message in first_state), "本轮应该 pin 了技能正文"

    execute_turn(session, agent, "再看接入时延")
    second_state = agent.get_state(config).values["messages"]
    assert not any(_is_pinned_skill(message) for message in second_state), "技能正文不该留到下一轮"
