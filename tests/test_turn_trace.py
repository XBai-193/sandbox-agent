"""轨迹可回放（P0-1）与图表引用对齐（P0-3）的回归测试。

这两件事的共同点是：都属于"系统能不能自己核对"的基础设施，
所以断言落在**落盘的文件内容**上，而不是内部函数返回值。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

from langchain_core.messages import AIMessage

from sandbox_agent.config import Settings
from sandbox_agent.runner import (
    artifact_key,
    estimate_cost_usd,
    execute_turn,
    prune_chart_refs,
    summarize_tool_calls,
    summarize_usage,
)
from sandbox_agent.sandbox.runtime import ExecResult, SandboxRuntime
from sandbox_agent.trace import Tracer

from .fakes import ThreadedFakeAgent, fake_session


def _session(settings: Settings, directory: Path) -> SimpleNamespace:
    return fake_session(settings, directory)


def _records(directory: Path) -> list[dict]:
    path = directory / "trace.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


# --------------------------------------------------------------- artifact_key


def test_artifact_key_matches_frontend_rules() -> None:
    """归一规则必须与前端一致：路径、.chart.json、扩展名、大小写都不影响比对。"""
    assert artifact_key("region_sales.chart.json") == "region_sales"
    assert artifact_key("/sandbox/out/region_sales.chart.json") == "region_sales"
    assert artifact_key("Region_Sales") == "region_sales"
    assert artifact_key("latency_box.png") == "latency_box"
    assert artifact_key("sub/dir/latency_box.png") == "latency_box"
    assert artifact_key("") == ""


# ------------------------------------------------------------ prune_chart_refs


def test_prune_keeps_valid_refs_untouched() -> None:
    answer = "华东最高：\n\n[[chart:region.chart.json]]"
    cleaned, dropped = prune_chart_refs(answer, {"region.chart.json"})
    assert cleaned == answer
    assert dropped == []


def test_prune_drops_line_holding_only_a_missing_ref() -> None:
    answer = "结论 12.3 万元：\n[[chart:ghost.chart.json]]\n下一段说明"
    cleaned, dropped = prune_chart_refs(answer, {"region.chart.json"})
    assert dropped == ["ghost.chart.json"]
    assert "ghost" not in cleaned
    # 整行删掉，不留空段
    assert cleaned == "结论 12.3 万元：\n下一段说明"


def test_prune_keeps_text_when_ref_is_inline() -> None:
    answer = "见图 [[chart:ghost.png]] 的对比"
    cleaned, dropped = prune_chart_refs(answer, set())
    assert dropped == ["ghost.png"]
    assert "ghost" not in cleaned
    assert cleaned.startswith("见图") and cleaned.endswith("的对比")


def test_prune_is_noop_without_placeholders() -> None:
    answer = "纯文字回答，没有任何图。"
    assert prune_chart_refs(answer, {"a.png"}) == (answer, [])


def test_prune_accepts_loose_reference_forms() -> None:
    """模型写全名 / 主名 / 漏扩展名都应视为有效，不能误杀。"""
    available = {"region_sales.chart.json", "latency_box.png"}
    for ref in ("region_sales.chart.json", "region_sales", "Region_Sales"):
        cleaned, dropped = prune_chart_refs(f"[[chart:{ref}]]", available)
        assert dropped == [], ref
        assert "[[chart:" in cleaned


def test_prune_handles_multiple_refs_on_one_line() -> None:
    answer = "[[chart:ok.png]] 与 [[chart:ghost.png]] 并列"
    cleaned, dropped = prune_chart_refs(answer, {"ok.png"})
    assert dropped == ["ghost.png"]
    assert "[[chart:ok.png]]" in cleaned
    assert "ghost" not in cleaned


# ------------------------------------------------------------------ summarize


def test_summarize_usage_returns_none_without_provider_usage() -> None:
    assert summarize_usage([AIMessage(content="无 usage")]) is None


def test_summarize_usage_sums_across_calls() -> None:
    messages = [
        AIMessage(
            content="a", usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
        ),
        AIMessage(content="b", usage_metadata={"input_tokens": 50, "output_tokens": 10, "total_tokens": 60}),
    ]
    assert summarize_usage(messages) == {"input_tokens": 150, "output_tokens": 30, "total_tokens": 180}


def test_summarize_tool_calls_truncates_args() -> None:
    messages = [
        AIMessage(
            content="",
            tool_calls=[{"name": "run_python", "args": {"code": "x" * 500}, "id": "c1"}],
        )
    ]
    calls = summarize_tool_calls(messages)
    assert calls[0]["name"] == "run_python"
    assert len(calls[0]["args"]) == 200


# ------------------------------------------------------------------ 成本估算


def test_estimate_cost_is_none_without_price_or_usage() -> None:
    """未配单价或没有用量时报 None：不把「未采集」伪装成「成本为 0」。"""
    tokens = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120}
    assert estimate_cost_usd(None, 1.0, 2.0) is None
    assert estimate_cost_usd(tokens, 0.0, 0.0) is None


def test_estimate_cost_uses_per_million_prices() -> None:
    tokens = {"input_tokens": 1_000_000, "output_tokens": 500_000, "total_tokens": 1_500_000}
    assert estimate_cost_usd(tokens, 0.15, 0.6) == 0.45


# ------------------------------------------------------------------ turn 事件


def test_execute_turn_records_replayable_turn_event(settings: Settings, tmp_path: Path) -> None:
    session = _session(settings, tmp_path)
    agent = ThreadedFakeAgent(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "run_python", "args": {"code": "print(42)"}, "id": "c1"}],
                usage_metadata={"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
            ),
            AIMessage(
                content="结果是 42。",
                usage_metadata={"input_tokens": 60, "output_tokens": 8, "total_tokens": 68},
            ),
        ]
    )

    outcome = execute_turn(session, agent, "算一下 42")

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert outcome.answer == "结果是 42。"
    assert turn["turn_id"] == 1
    assert turn["status"] == "ok"
    # 成本归因需要模型标识；未配单价时不出 cost_usd，避免"0 成本"的假象
    assert turn["model"] == settings.model
    assert "cost_usd" not in turn
    assert turn["question"] == "算一下 42"
    assert turn["answer"] == "结果是 42。"
    assert turn["tool_calls"] == [{"name": "run_python", "args": '{"code": "print(42)"}'}]
    assert turn["tokens"]["total_tokens"] == 188
    assert turn["duration_ms"] >= 0
    # 会话里第二轮必须自己递增，否则 exec 与 turn 无法对齐
    execute_turn(session, agent, "再算一次")
    turns = [record for record in _records(tmp_path) if record["event"] == "turn"]
    assert [item["turn_id"] for item in turns] == [1, 2]


def test_execute_turn_records_cost_when_prices_configured(settings: Settings, tmp_path: Path) -> None:
    """配了单价就把本轮 token 换算成美元写进轨迹——成本可归因到轮次。"""
    priced = settings.model_copy(update={"price_input_per_mtok": 1.0, "price_output_per_mtok": 2.0})
    session = _session(priced, tmp_path)
    agent = ThreadedFakeAgent(
        [
            AIMessage(
                content="好",
                usage_metadata={"input_tokens": 160, "output_tokens": 28, "total_tokens": 188},
            )
        ]
    )

    execute_turn(session, agent, "随便问问")

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["cost_usd"] == 0.000216  # 160/1e6*1 + 28/1e6*2


def test_execute_turn_records_failure_branch(settings: Settings, tmp_path: Path) -> None:
    """失败轮次也要留痕，否则"轨迹完整率"永远到不了 100%。"""
    session = _session(settings, tmp_path)
    outcome = execute_turn(session, ThreadedFakeAgent(error=RuntimeError("model exploded")), "会失败的问题")

    assert outcome.error and "model exploded" in outcome.error
    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["status"] == "error"
    assert turn["question"] == "会失败的问题"
    assert "model exploded" in turn["error"]


def test_execute_turn_prunes_missing_chart_refs(settings: Settings, tmp_path: Path) -> None:
    artifacts = tmp_path / "artifacts"
    artifacts.mkdir(parents=True)
    (artifacts / "region.chart.json").write_text("{}", encoding="utf-8")

    session = _session(settings, tmp_path)
    agent = ThreadedFakeAgent([AIMessage(content="结论：\n[[chart:region.chart.json]]\n[[chart:ghost.png]]")])

    outcome = execute_turn(session, agent, "画个图")

    assert "[[chart:region.chart.json]]" in outcome.answer
    assert "ghost" not in outcome.answer
    assert outcome.dropped_refs == ["ghost.png"]
    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["dropped_refs"] == ["ghost.png"]


def test_execute_turn_keeps_answer_when_all_refs_are_missing(settings: Settings, tmp_path: Path) -> None:
    """全是失效引用时宁可把原文交给前端（会显示缺失），也不要发一条空回答。"""
    session = _session(settings, tmp_path)
    outcome = execute_turn(session, ThreadedFakeAgent([AIMessage(content="[[chart:ghost.png]]")]), "画个图")
    assert outcome.answer == "[[chart:ghost.png]]"
    assert outcome.dropped_refs == ["ghost.png"]


# ------------------------------------------------------------------ exec 事件


def _runtime(settings: Settings, tmp_path: Path, **overrides: object) -> SandboxRuntime:
    config = settings.model_copy(update=overrides)
    return SandboxRuntime(config, tmp_path, Tracer(tmp_path / "trace.jsonl", "sid"))


def _exec_result(stdout: str) -> ExecResult:
    return ExecResult(exec_id=1, exit_code=0, stdout=stdout, stderr="", duration_ms=10)


def test_exec_event_records_code_and_stdout(settings: Settings, tmp_path: Path) -> None:
    runtime = _runtime(settings, tmp_path)
    code = "import pandas as pd\nprint(df.shape)"
    runtime._log_exec(_exec_result("(120, 6)\n"), code, "看形状")

    record = next(record for record in _records(tmp_path) if record["event"] == "exec")
    assert record["code"] == code
    assert record["code_truncated"] is False
    assert record["stdout_tail"] == "(120, 6)\n"
    # 原有字段不能被覆盖掉
    assert record["code_chars"] == len(code) and record["stdout_chars"] == 9


def test_exec_event_truncates_payload_by_settings(settings: Settings, tmp_path: Path) -> None:
    runtime = _runtime(settings, tmp_path, trace_code_chars=10, trace_stdout_chars=4)
    runtime._log_exec(_exec_result("头部无关内容最终结果"), "print('x')", "")

    record = next(record for record in _records(tmp_path) if record["event"] == "exec")
    assert record["code"] == "print('x')"
    assert record["code_truncated"] is False
    # stdout 留尾：关键数字在最后
    assert record["stdout_tail"] == "最终结果"
    assert record["stdout_truncated"] is True


def test_exec_event_can_omit_payload(settings: Settings, tmp_path: Path) -> None:
    runtime = _runtime(settings, tmp_path, trace_payload=False)
    runtime._log_exec(_exec_result("结果"), "print(1)", "")

    record = next(record for record in _records(tmp_path) if record["event"] == "exec")
    assert "code" not in record and "stdout_tail" not in record
    # 关掉之后仍要保留可审计的骨架
    assert record["code_sha"] and record["code_chars"] > 0


# ------------------------------------------------------------------ 失败轮可见


def test_failed_turn_still_reports_its_question(settings: Settings, tmp_path: Path) -> None:
    """失败轮也要把提问交给持久层，否则 turns=0，左侧栏直接看不到这个会话。"""
    session = _session(settings, tmp_path)
    outcome = execute_turn(session, ThreadedFakeAgent(error=RuntimeError("boom")), "会失败的问题")

    assert outcome.error is not None
    # 上下文里不留半截问题（下一轮会被 RemoveMessage 删掉），但回看要能看到
    assert len(outcome.messages) == 1
    assert outcome.messages[0].type == "human"
    assert outcome.messages[0].content == "会失败的问题"

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["status"] == "error"
    assert turn["executions"] == 0  # 一次都没执行到


def test_failed_turn_records_executions_done_before_failure(settings: Settings, tmp_path: Path) -> None:
    """失败前跑过的次数不能记成 0：那会让"跑到一半挂了"看起来像"根本没开始"。"""
    session = _session(settings, tmp_path)
    agent = ThreadedFakeAgent(
        error=RuntimeError("gateway 502"),
        # 让它先把计数器推到 7 再失败，模拟"跑了 7 次才挂"
        before_invoke=lambda _call: session.runtime.stats.__setitem__("executions", 7),
    )
    outcome = execute_turn(session, agent, "跑一半挂了")

    assert outcome.error is not None
    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["executions"] == 7


# ------------------------------------------------------------------ 步数上限软着陆


def _recursion_error() -> Exception:
    from langgraph.errors import GraphRecursionError

    return GraphRecursionError(
        "Recursion limit of 100 reached without hitting a stop condition. "
        "You can increase the limit by setting the `recursion_limit` config key."
    )


def test_recursion_limit_lands_softly(settings: Settings, tmp_path: Path) -> None:
    """撞步数上限不是"失败"：产物已经产出了，必须交给用户，而不是整轮丢掉。"""
    from types import SimpleNamespace

    session = fake_session(
        settings, tmp_path, runtime=SimpleNamespace(stats={"executions": 0}, emits={"total": 42})
    )

    def produce(_call: int) -> None:
        # 模拟"跑了 15 次、出了 1 张图、登记了 1 个值之后才撞上限"
        session.runtime.stats["executions"] = 15
        session.runtime.emits["total"] = 42
        artifacts = tmp_path / "artifacts"
        artifacts.mkdir(exist_ok=True)
        (artifacts / "chart_01.chart.json").write_text("{}", encoding="utf-8")

    agent = ThreadedFakeAgent(error=_recursion_error(), before_invoke=produce)
    outcome = execute_turn(session, agent, "合并 5 个文件并出 5 张图")

    assert outcome.incomplete is True
    assert outcome.incomplete_reason == "recursion_limit"
    assert outcome.error is None  # 不是失败：前端不该整块红框
    assert outcome.executions == 15
    assert len(outcome.artifacts) == 1
    assert [message.type for message in outcome.messages] == ["human"]  # 侧栏可见

    assert "【本轮未完成】" in outcome.answer
    assert "15 次执行" in outcome.answer
    assert "chart_01.chart.json" in outcome.answer
    assert "total=42" in outcome.answer
    assert "继续" not in outcome.answer  # 不能诱导用户"继续"——上下文根本没保存

    turn = next(record for record in _records(tmp_path) if record["event"] == "turn")
    assert turn["status"] == "incomplete"
    assert turn["executions"] == 15
    assert turn["stop_reason"] == "recursion_limit"
    assert turn["artifacts"] == ["chart_01.chart.json"]
    assert "Recursion limit" in turn["error"]  # 原文留着排障
