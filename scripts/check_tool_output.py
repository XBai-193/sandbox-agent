"""验证工具输出是否完整到达前端：直接抓 SSE 事件。"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from sandbox_agent.agent import build_agent
from sandbox_agent.config import load_settings
from sandbox_agent.server.app import create_app
from tests.scripted_model import ScriptedChatModel

QUESTIONS = """
import json

spec = {
    "schema": 1,
    "title": "测试",
    "xAxis": {"type": "category", "data": ["a"]},
    "yAxis": {},
    "series": [{"type": "bar", "name": "v", "data": [1]}],
    "source": "test",
}
print("第一行输出")
print("第二行输出")
print("第三行输出")
with open("/sandbox/out/t.chart.json", "w", encoding="utf-8") as f:
    json.dump(spec, f, ensure_ascii=False)
"""


def main() -> None:
    settings = load_settings()
    settings.ch_enabled = True
    settings.ch_host = "172.16.6.253"
    settings.ch_port = 8123
    settings.ch_user = "default"
    settings.ch_password = ""

    responses = [
        AIMessage(
            content="我先看看数据结构。",
            tool_calls=[
                {
                    "name": "ch_query",
                    "args": {
                        "sql": "SELECT `event_name`, count() AS cnt FROM broadband_event GROUP BY `event_name` ORDER BY cnt DESC LIMIT 3",
                        "purpose": "看事件类型分布",
                    },
                    "id": "q1",
                }
            ],
        ),
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": QUESTIONS}, "id": "p1"}]),
        AIMessage(content="做完了。"),
    ]
    app = create_app(settings, agent_factory=lambda s: build_agent(s, model=ScriptedChatModel(responses=responses)))

    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        events = []
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "看看数据"}) as r:
            name = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    name = line[7:]
                elif line.startswith("data: "):
                    events.append((name, json.loads(line[6:])))

    print("事件类型序列:", [n for n, _ in events])
    for name, data in events:
        if name == "tool_start":
            print(f"\n[tool_start] {data['name']} sql={data.get('sql', '')[:50]!r}")
        if name == "tool_end":
            out = data.get("output", "")
            print(f"[tool_end] summary={data['summary']!r}")
            print(f"  output 行数={len(out.splitlines())}")
            print("  " + "\n  ".join(out.splitlines()[:6]))


if __name__ == "__main__":
    main()
