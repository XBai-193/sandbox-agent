"""端到端回归测试（需要 Docker）。

用脚本模型替代真实 LLM，确定性验证整条链路：
上传 → 结构探察 → 沙箱执行 → 变量跨轮复用 → 产物回传 → 消息回填。

跑法：``uv run pytest -m sandbox -q``（不加 ``-m sandbox`` 时该用例会被跳过）
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from sandbox_agent.agent import build_agent
from sandbox_agent.session import Session
from tests.scripted_model import ScriptedChatModel

pytestmark = pytest.mark.sandbox


def _build_sample(path: Path) -> None:
    rows = []
    for month in range(1, 13):
        for region, base in (("华东", 300), ("华南", 220), ("华北", 180), ("西南", 120)):
            qty = base + month * 0.0
            if month == 6 and region == "华东":
                qty = base * 3
            rows.append(
                {
                    "日期": pd.Timestamp(2024, month, 15),
                    "区域": region,
                    "产品线": "专业版",
                    "销量": qty,
                    "单价": 10.0,
                    "销售额": float(qty * 10),
                }
            )
    frame = pd.DataFrame(rows)
    path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        frame.to_excel(writer, sheet_name="订单明细", index=False)


@pytest.fixture(scope="module")
def docker_ready() -> None:
    docker = pytest.importorskip("docker")
    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Docker 不可用：{exc}")


def _script() -> list[AIMessage]:
    read_and_rank = """
import pandas as pd
df = pd.read_excel('/sandbox/data/sales_2024.xlsx', sheet_name='订单明细')
summary = df.groupby('区域')['销售额'].sum().sort_values(ascending=False)
print(summary.to_string())
print('TOP', summary.index[0])
""".strip()

    reuse_and_plot = """
monthly = df.groupby(df['日期'].dt.month)['销售额'].sum()
print(monthly.to_string())
print('6月/月均', round(monthly.loc[6] / monthly.drop(6).mean(), 2))
import matplotlib.pyplot as plt
plt.rcParams['font.sans-serif'] = ['WenQuanYi Zen Hei']
monthly.plot(kind='bar', title='2024 月度销售额')
plt.tight_layout()
plt.savefig('/sandbox/out/monthly_revenue.png', dpi=120)
print('saved')
""".strip()

    return [
        AIMessage(
            content="",
            tool_calls=[{"name": "list_data_files", "args": {}, "id": "call-list"}],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "inspect_data_file",
                    "args": {"filename": "sales_2024.xlsx"},
                    "id": "call-inspect",
                }
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_python",
                    "args": {"code": read_and_rank, "purpose": "按区域汇总销售额"},
                    "id": "call-exec-1",
                }
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_python",
                    "args": {"code": reuse_and_plot, "purpose": "复用 df 看月度趋势"},
                    "id": "call-exec-2",
                }
            ],
        ),
        AIMessage(content="华东销售额最高；6 月因促销放量出现异常高峰。"),
    ]


def test_end_to_end(settings, docker_ready: None, tmp_path: Path) -> None:
    sample = tmp_path / "sales_2024.xlsx"
    _build_sample(sample)

    session = Session.create(settings)
    try:
        staged = session.upload(sample)
        assert staged.name == "sales_2024.xlsx"

        agent = build_agent(session, model=ScriptedChatModel(responses=_script()))
        result = agent.invoke(
            {"messages": [HumanMessage(content="各区域销售额排名？6 月有异常吗？")]},
            config={"recursion_limit": 40, "configurable": {"thread_id": "e2e"}},
        )
    finally:
        session.close()

    messages = result["messages"]
    tool_outputs = [m.content for m in messages if isinstance(m, ToolMessage)]
    joined = "\n".join(tool_outputs)

    # 1) 文件清单能列出上传文件
    assert "sales_2024.xlsx" in joined
    # 2) 结构探察读到了工作表与列
    assert "订单明细" in joined and "销售额" in joined
    # 3) 第一次执行算出了区域排名
    assert "TOP 华东" in joined
    # 4) 第二次执行复用了上一轮的 df（没有重新读文件），并打印了 6 月异常
    assert "6月/月均" in joined and "saved" in joined
    # 5) 产物回传到了本机
    artifact = session.directory / "artifacts" / "monthly_revenue.png"
    assert artifact.exists() and artifact.stat().st_size > 1000
    # 6) 最终回答被正确提取
    assert "华东销售额最高" in result["messages"][-1].content
    # 7) 轨迹里留下了执行记录
    trace = (session.directory / "trace.jsonl").read_text(encoding="utf-8")
    assert '"event": "exec"' in trace
    assert "monthly_revenue.png" in trace


def _skill_script() -> list[AIMessage]:
    return [
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "read_file",
                    "args": {"file_path": "/skills/access-latency-report/SKILL.md", "limit": 1000},
                    "id": "call-read-skill",
                }
            ],
        ),
        AIMessage(
            content="",
            tool_calls=[
                {
                    "name": "run_skill_script",
                    "args": {
                        "skill": "access-latency-report",
                        "script": "latency_report.py",
                        "arguments": (
                            "--input /sandbox/data/ntn1.json "
                            "--emit spec --spec-dir /sandbox/out --md /sandbox/out/latency_report.md "
                            "--title 'ntn 接入时延分析'"
                        ),
                    },
                    "id": "call-skill",
                }
            ],
        ),
        AIMessage(content="接入成功率 98.7%，高时延主因是搜网阶段。\n\n[[chart:latency_cause.chart.json]]"),
    ]


def test_skill_end_to_end(settings, docker_ready: None, tmp_path: Path) -> None:
    """真实技能 + 真实容器：读正文 → 跑脚本 → 3 张图回传 → 引用占位符。"""
    repo_skills = Path(__file__).resolve().parents[1] / "skills"
    if not (repo_skills / "access-latency-report" / "SKILL.md").is_file():
        pytest.skip("仓库没有 access-latency-report 技能")
    source = Path(__file__).resolve().parents[1] / "data" / "ntn1.json"
    if not source.is_file():
        pytest.skip("缺少样本数据 data/ntn1.json")

    config = settings.model_copy(update={"skills_dir": repo_skills})
    session = Session.create(config)
    try:
        session.upload(source)
        agent = build_agent(session, model=ScriptedChatModel(responses=_skill_script()))
        result = agent.invoke(
            {"messages": [HumanMessage(content="ntn1.json 做一下接入时延分析")]},
            config={"recursion_limit": 40, "configurable": {"thread_id": "e2e"}},
        )
    finally:
        session.close()

    joined = "\n".join(m.content for m in result["messages"] if isinstance(m, ToolMessage))
    # 1) 技能正文能被读到（正文里必然出现这三条铁律之一）
    assert "必须跑脚本" in joined
    # 2) 脚本真的跑出了 SUMMARY
    assert "SUMMARY {" in joined
    # 2.1) 图表由 ai-to-echarts 编译（不是脚本手写 spec）
    assert "图表编译：ai-to-echarts" in joined
    # 3) 三张图 + 一份 Markdown 都回传到了本机（chart.json 已被宿主转换成 option）
    artifacts = session.directory / "artifacts"
    for name in ("access_success_pie", "latency_dist", "latency_cause"):
        path = artifacts / f"{name}.chart.json"
        assert path.is_file(), f"{name} 未回传"
        payload = json.loads(path.read_text(encoding="utf-8"))
        assert payload["series"], f"{name} 没有系列"
        if name in {"latency_dist", "latency_cause"}:
            # 柱线组合由 ai-to-echarts 的 combo 编译器生成，不是脚本手写 spec
            assert [item["type"] for item in payload["series"]] == ["bar", "line"]
    assert (artifacts / "latency_report.md").is_file()
    # 4) 轨迹记录了技能同步与脚本执行
    trace = (session.directory / "trace.jsonl").read_text(encoding="utf-8")
    assert '"event": "skill_sync"' in trace
    assert "skill:access-latency-report/latency_report.py" in trace
    # 5) 最终回答保留了图表占位符
    assert "[[chart:latency_cause.chart.json]]" in result["messages"][-1].content


def test_multiturn_reuses_variables(settings, docker_ready: None, tmp_path: Path) -> None:
    """连续两轮追问：第二轮直接用第一轮定义的 df，验证对话历史与内核状态都对。"""
    import io

    from rich.console import Console

    from sandbox_agent.cli import run_turn

    sample = tmp_path / "sales_2024.xlsx"
    _build_sample(sample)

    first_code = (
        "import pandas as pd\n"
        "df = pd.read_excel('/sandbox/data/sales_2024.xlsx', sheet_name='订单明细')\n"
        "print(df.groupby('区域')['销售额'].sum().sort_values(ascending=False).to_string())\n"
    )
    second_code = "print('华南合计', int(df[df['区域'] == '华南']['销售额'].sum()))\n"

    responses = [
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": first_code}, "id": "m1"}]),
        AIMessage(content="华东最高。"),
        AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": second_code}, "id": "m2"}]),
        AIMessage(content="华南的合计见上方输出。"),
    ]

    session = Session.create(settings)
    console = Console(file=io.StringIO(), width=100)
    try:
        session.upload(sample)
        agent = build_agent(session, model=ScriptedChatModel(responses=responses))
        run_turn(session, agent, "各区域销售额排名？", console, verbose=False)
        run_turn(session, agent, "只看华南呢？", console, verbose=False)
        # 上下文在 checkpointer 里：从 thread 读回来断言，而不是内存里的 list
        history = agent.get_state(
            {"configurable": {"thread_id": session.thread_id}}
        ).values["messages"]
    finally:
        session.close()

    human_texts = [str(m.content) for m in history if m.type == "human"]
    assert len(human_texts) == 2
    # 首轮会附加上传清单，因此用包含判断
    assert "各区域销售额排名" in human_texts[0]
    assert "只看华南" in human_texts[1]
    tool_text = "\n".join(str(m.content) for m in history if m.type == "tool")
    assert "华南合计" in tool_text
    # 华南 = 220 * 10 * 12 个月 = 26400
    assert "26400" in tool_text
    assert history[-1].content == "华南的合计见上方输出。"
