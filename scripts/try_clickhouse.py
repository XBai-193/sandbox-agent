"""真链路验收：真实模型 + 真实 ClickHouse + 真实沙箱容器。

不写进 pytest（要 3 样外部依赖同时可用），作为一次性脚本手动跑。
"""

from __future__ import annotations

import time

from langchain_core.messages import HumanMessage

from sandbox_agent.agent import build_agent
from sandbox_agent.config import load_settings
from sandbox_agent.session import Session


def main() -> None:
    settings = load_settings()
    settings.ch_enabled = True
    settings.ch_host = "172.16.6.253"
    settings.ch_port = 8123
    settings.ch_user = "default"
    settings.ch_password = ""
    settings.ch_max_rows = 20

    session = Session.create(settings)
    agent = build_agent(session)

    question = (
        "用 ClickHouse 里 default.broadband_event 的明细数据，"
        "分析每天的事件量趋势，画一张折线图给我。"
        "记得把数据导出到沙箱再用 pandas 处理。"
    )
    print("\n提问:", question)
    started = time.perf_counter()

    result = agent.invoke(
        {"messages": [HumanMessage(question)]},
        config={"recursion_limit": 40},
    )

    elapsed = time.perf_counter() - started
    tool_calls = []
    for msg in result["messages"]:
        if getattr(msg, "tool_calls", None):
            tool_calls.extend(tc["name"] for tc in msg.tool_calls)

    print(f"\n工具调用序列: {tool_calls}")
    print(f"耗时: {elapsed:.1f}s")

    artifacts = sorted((session.directory / "artifacts").rglob("*")) if (session.directory / "artifacts").exists() else []
    if artifacts:
        print("本轮产物:")
        for path in artifacts:
            print(f"  - {path.name} ({path.stat().st_size / 1024:.1f} KB)")

    print("\n最终回答:\n" + "=" * 60)
    print(result["messages"][-1].content)
    session.close()


if __name__ == "__main__":
    main()
