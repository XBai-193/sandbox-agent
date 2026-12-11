"""ToolStream 只推模型直接调用的工具。

背景：``ch_list_tables`` / ``ch_query`` 内部会调 MCP 原生工具（``search_objects`` /
``execute_sql``），LangChain 的回调会沿父子 run 冒泡到同一个 handler。这些子调用如果
也变成步骤，前端会多出一张红色卡片，内容是网关原始 JSON。
"""

from __future__ import annotations

from typing import Any

from sandbox_agent.server.app import ToolStream


class Recorder:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, kind: str, payload: dict[str, Any]) -> None:
        self.events.append((kind, payload))


def start(handler: ToolStream, name: str, run_id: str, parent: str | None = None) -> None:
    handler.on_tool_start({"name": name}, "{}", run_id=run_id, parent_run_id=parent)


def end(handler: ToolStream, output: str, run_id: str, parent: str | None = None) -> None:
    handler.on_tool_end(output, run_id=run_id, parent_run_id=parent)


def test_nested_mcp_call_is_not_streamed() -> None:
    recorder = Recorder()
    handler = ToolStream(recorder)

    start(handler, "ch_list_tables", "outer", parent="graph-node")
    start(handler, "search_objects", "inner", parent="outer")
    end(handler, "[{'type': 'text', 'text': '{\"success\": true}'}]", "inner", parent="outer")
    end(handler, "[ch_list_tables] 成功 · 共 1 个库", "outer", parent="graph-node")

    assert [kind for kind, _ in recorder.events] == ["tool_start", "tool_end"]
    assert recorder.events[0][1]["name"] == "ch_list_tables"
    assert recorder.events[1][1]["ok"] is True


def test_nested_depth_is_hidden_too() -> None:
    recorder = Recorder()
    handler = ToolStream(recorder)

    start(handler, "ch_query", "outer", parent="graph-node")
    start(handler, "execute_sql", "mid", parent="outer")
    start(handler, "execute_sql", "deep", parent="mid")
    end(handler, "raw json", "deep", parent="mid")
    end(handler, "raw json", "mid", parent="outer")
    end(handler, "[ch_query] 成功 · 返回 1 行", "outer", parent="graph-node")

    assert [payload["name"] for kind, payload in recorder.events if kind == "tool_start"] == ["ch_query"]


def test_cleanup_does_not_hide_later_top_level_call() -> None:
    recorder = Recorder()
    handler = ToolStream(recorder)

    start(handler, "ch_list_tables", "first", parent="graph-node")
    end(handler, "[ch_list_tables] 成功", "first", parent="graph-node")
    # 旧 run 已结束：同名父 id 不应再被当作"内部调用"
    start(handler, "ch_query", "second", parent="first")
    end(handler, "[ch_query] 成功", "second", parent="first")

    names = [payload["name"] for kind, payload in recorder.events if kind == "tool_start"]
    assert names == ["ch_list_tables", "ch_query"]
