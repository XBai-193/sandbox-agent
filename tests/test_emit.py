"""emit()：模型登记计算结果、宿主精确取值的通道（最小验证版）。

要验证的核心命题只有一句：**名字是模型起的，值必须由代码算出**。
所以这里既测解析的健壮性，也测"模型手写常量"不会被当成合法值——
后者不该由这层拦（它拦不住），但至少要保证宿主拿到的是代码执行后的值。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sandbox_agent.config import Settings
from sandbox_agent.runner import execute_turn
from sandbox_agent.sandbox.runtime import EMIT_PREFIX, ExecResult, parse_emits
from sandbox_agent.server import store
from sandbox_agent.tools.execute import render_result
from sandbox_agent.verify import resolve_refs
from tests.fakes import ThreadedFakeAgent, fake_session


def _line(key: str, raw: str) -> str:
    return f"{EMIT_PREFIX} {key}\t{raw}"


def test_parse_emits_restores_types() -> None:
    stdout = "\n".join([_line("total", "2815766"), _line("share", "35.2"), _line("label", "'华东'")])
    assert parse_emits(stdout) == [("total", 2815766), ("share", 35.2), ("label", "华东")]


def test_parse_emits_keeps_plain_text() -> None:
    """非字面量（如对象 repr）不能解析，就原样保留，别让整轮挂掉。"""
    assert parse_emits(_line("frame", "<pandas.DataFrame>")) == [("frame", "<pandas.DataFrame>")]


def test_parse_emits_ignores_normal_output() -> None:
    stdout = "华东 992412\n华南 751137\n随便一行 @@EMIT@@ 但不是行首\n"
    assert parse_emits(stdout) == []


def test_parse_emits_handles_empty_stdout() -> None:
    assert parse_emits("") == []


def test_parse_emits_preserves_order_and_duplicates() -> None:
    stdout = "\n".join([_line("a", "1"), _line("b", "2"), _line("a", "3")])
    assert parse_emits(stdout) == [("a", 1), ("b", 2), ("a", 3)]


def _result(**kwargs: object) -> ExecResult:
    base = {"exec_id": 1, "exit_code": 0, "stdout": "", "stderr": "", "duration_ms": 5}
    return ExecResult(**{**base, **kwargs})  # type: ignore[arg-type]


def test_render_lists_emitted_values() -> None:
    """回显要显式告诉模型"登记成功了"，否则它不知道该在答案里引用什么。"""
    text = render_result(_result(emits=[("total", 2815766), ("share", 35.2)]), 8000)
    assert "已登记结果" in text
    assert "total = 2815766" in text
    assert "share = 35.2" in text


def test_render_omits_section_without_emits() -> None:
    text = render_result(_result(stdout="ok"), 8000)
    assert "已登记结果" not in text


def test_settings_defaults_keep_emit_optional() -> None:
    """注入是增强不是前提：ExecResult 默认就应该能没有 emits。"""
    assert _result().emits == []
    assert SimpleNamespace(emits=[]) is not None


# ---------------------------------------------------------------- 回填与校验


def test_resolve_replaces_ref_with_emitted_value() -> None:
    report = resolve_refs("总额 [[total]] 元", {"total": 2815766})
    assert report.text == "总额 2,815,766 元"
    assert report.replaced == 1
    assert report.clean


def test_resolve_accepts_rounded_literal_next_to_ref() -> None:
    """模型常写「281.58 万元」再挂占位符，换算误差在 1% 内应算一致。"""
    report = resolve_refs("总额 281.58 万元（[[total]] 元）", {"total": 2815766})
    assert report.text == "总额 281.58 万元（2,815,766 元）"
    assert report.clean


def test_resolve_flags_contradicting_literal() -> None:
    """这是闭环的核心价值：字面值和登记值差 22%，必须被指出来。"""
    report = resolve_refs("总额 218.58 万元（[[total]] 元）", {"total": 2815766})
    assert not report.clean
    assert report.mismatched and "2,815,766" in report.mismatched[0]


def test_resolve_keeps_unknown_ref_and_reports_missing() -> None:
    report = resolve_refs("见 [[ghost]] 一节", {"total": 1})
    assert report.text == "见 [[ghost]] 一节"
    assert report.missing == ("ghost",)
    assert not report.clean


def test_resolve_ignores_chart_placeholders() -> None:
    """图表占位符由 prune_chart_refs 管，这里不能抢。"""
    report = resolve_refs("[[chart:region_sales.chart.json]]", {})
    assert report.text == "[[chart:region_sales.chart.json]]"
    assert report.replaced == 0


def test_resolve_formats_float_without_noise() -> None:
    report = resolve_refs("占比 [[pct]]%", {"pct": 35.2})
    assert report.text == "占比 35.2%"


def test_resolve_handles_text_values() -> None:
    report = resolve_refs("区域 [[name]]", {"name": "华东"})
    assert report.text == "区域 华东"


def test_resolve_is_noop_without_placeholders() -> None:
    text = "纯文字，没有任何占位符。"
    assert resolve_refs(text, {"a": 1}).text == text


def test_resolve_counts_each_replacement() -> None:
    report = resolve_refs("[[a]] 和 [[b]]，又是 [[a]]", {"a": 1, "b": 2})
    assert report.text == "1 和 2，又是 1"
    assert report.replaced == 3


# ---------------------------------------------------------------- 中文键回归
# 2026-10-30 实测（小米财报会话）：模型在中文场景自发用中文起名，44 个键全中文；
# 旧版 _REF 的 [A-Za-z0-9_]+ 把中文占位符整个跳过——不替换、不报 missing，静默失效。


def test_resolve_replaces_chinese_ref() -> None:
    """真实事故的最小复现：中文键登记成功，正文引用也必须是中文占位符。"""
    report = resolve_refs(
        "总收入 [[总收入_2026Q2]] 亿元（同比 [[总收入同比]]%）",
        {"总收入_2026Q2": 1036.2, "总收入同比": -2.1},
    )
    assert report.replaced == 2
    assert report.text == "总收入 1,036.2 亿元（同比 -2.1%）"
    assert report.clean


def test_resolve_reports_missing_for_unknown_chinese_ref() -> None:
    """正则必须"看得见"中文占位符，未登记才能进 missing，而不是被静默跳过。"""
    report = resolve_refs("见 [[未知指标]] 一节", {"总收入": 1})
    assert report.text == "见 [[未知指标]] 一节"
    assert report.missing == ("未知指标",)
    assert not report.clean


def test_resolve_flags_contradicting_literal_on_chinese_ref() -> None:
    """交叉核对同样要覆盖中文占位符：文中手写的数与登记值矛盾必须被指出。"""
    report = resolve_refs("总收入 218.58 万元（[[总收入]] 元）", {"总收入": 2815766})
    assert not report.clean
    assert report.mismatched and "2,815,766" in report.mismatched[0]


def test_resolve_scales_chinese_ratio_with_percent() -> None:
    report = resolve_refs("占比 [[汽车收入占比_2026Q2]]%", {"汽车收入占比_2026Q2": 0.2811})
    assert report.text == "占比 28.11%"


def test_resolve_ignores_spaced_chinese_name() -> None:
    """名字中间带空格不是紧凑 token，整体不匹配——与旧版 ASCII 行为一致。"""
    text = "总收入 [[总 收入]] 亿元"
    assert resolve_refs(text, {"总 收入": 1}).text == text


# ---------------------------------------------------------------- 格式返工


class _SeqAgent(ThreadedFakeAgent):
    """按调用次数返回不同消息，用来测"第一次不引用、第二次引用"。

    继承 ``ThreadedFakeAgent`` 才有 thread 语义（``invoke`` 只收增量、返回全量）；
    工具登记 ``emit()`` 这类副作用通过 ``before_invoke`` 注入。
    """

    def __init__(self, responses: list[list], *, runtime=None, emits: dict | None = None, boom: bool = False):
        def inject(call: int) -> None:
            if call == 1 and runtime is not None and emits:
                runtime.emits.update(emits)

        super().__init__(responses, fail_on=2 if boom else None, before_invoke=inject)
        self.runtime = runtime
        self.emits = emits or {}
        self.boom = boom


def _runtime() -> SimpleNamespace:
    return SimpleNamespace(stats={"executions": 0}, emits={})


def _session(settings, directory):
    return fake_session(settings, directory, runtime=_runtime())


def _tool_msg() -> object:
    from langchain_core.messages import ToolMessage

    return ToolMessage(content="── 已登记结果 ──\n- total = 2815766", tool_call_id="c1")


def _ai_call() -> object:
    from langchain_core.messages import AIMessage

    return AIMessage(content="", tool_calls=[{"name": "run_python", "args": {"code": "x"}, "id": "c1"}])


def test_revision_triggers_when_emitted_but_not_referenced(settings: Settings, tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    session = _session(settings, tmp_path)
    agent = _SeqAgent(
        [
            [_ai_call(), _tool_msg(), AIMessage(content="总额 2,815,766 元。")],
            [AIMessage(content="总额 [[total]] 元。")],
        ],
        runtime=session.runtime,
        emits={"total": 2815766},
    )

    outcome = execute_turn(session, agent, "总额多少？")

    assert agent.calls == 2, "应当触发一次返工"
    assert outcome.rewrites == 1
    assert outcome.answer == "总额 2,815,766 元。"


def test_no_revision_when_answer_already_cites(settings: Settings, tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    session = _session(settings, tmp_path)
    agent = _SeqAgent(
        [[_ai_call(), _tool_msg(), AIMessage(content="总额 [[total]] 元。")]],
        runtime=session.runtime,
        emits={"total": 2815766},
    )

    outcome = execute_turn(session, agent, "总额多少？")

    assert agent.calls == 1
    assert outcome.rewrites == 0


def test_no_revision_without_emits(settings: Settings, tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    session = _session(settings, tmp_path)
    agent = _SeqAgent([[_ai_call(), AIMessage(content="总额 2,815,766 元。")]])

    outcome = execute_turn(session, agent, "总额多少？")

    assert agent.calls == 1
    assert outcome.rewrites == 0
    assert "2,815,766" in outcome.answer


def test_revision_failure_keeps_first_answer(settings: Settings, tmp_path: Path) -> None:
    """返工是补救手段，它自己出错时不能把首答也弄丢。"""
    from langchain_core.messages import AIMessage

    session = _session(settings, tmp_path)
    agent = _SeqAgent(
        [[_ai_call(), _tool_msg(), AIMessage(content="总额 2,815,766 元。")]],
        runtime=session.runtime,
        emits={"total": 2815766},
        boom=True,
    )

    outcome = execute_turn(session, agent, "总额多少？")

    assert agent.calls == 2
    assert outcome.rewrites == 0
    assert outcome.error is None
    assert outcome.answer == "总额 2,815,766 元。"


def test_revision_can_be_disabled(settings: Settings, tmp_path: Path) -> None:
    from langchain_core.messages import AIMessage

    session = _session(settings.model_copy(update={"emit_rewrite": False}), tmp_path)
    agent = _SeqAgent(
        [[_ai_call(), _tool_msg(), AIMessage(content="总额 2,815,766 元。")]],
        runtime=session.runtime,
        emits={"total": 2815766},
    )

    outcome = execute_turn(session, agent, "总额多少？")

    assert agent.calls == 1
    assert outcome.rewrites == 0


def test_resolve_scales_ratio_when_ref_is_followed_by_percent() -> None:
    """模型登记的是比例（0.352），正文写 [[share]]%，应显示 35.2 而不是 0.35。"""
    report = resolve_refs("占比 [[share]]%", {"share": 0.352})
    assert report.text == "占比 35.2%"


def test_resolve_keeps_small_decimal_without_percent() -> None:
    report = resolve_refs("系数 [[k]]", {"k": 0.352})
    assert report.text == "系数 0.352"


# ---------------------------------------------------------------- 刷新回看


def test_outcome_display_patch_lands_on_the_final_answer(settings: Settings, tmp_path: Path) -> None:
    """回填后的正文要挂到本轮最后一条回答上：挂错位置，回看就会显示别的消息的数字。"""
    from langchain_core.messages import AIMessage

    session = _session(settings, tmp_path)
    agent = _SeqAgent(
        [[_ai_call(), _tool_msg(), AIMessage(content="总额 [[total]] 元。")]],
        runtime=session.runtime,
        emits={"total": 2815766},
    )

    outcome = execute_turn(session, agent, "总额多少？")

    assert outcome.answer == "总额 2,815,766 元。"
    rendered = store.transcript(store.with_display(outcome.messages, outcome.answer))
    assert rendered[-1]["content"] == "总额 2,815,766 元。"
    # 原文保持模型写的那份：下轮它看到占位符，才知道还得登记取值（ADR-018）
    assert outcome.messages[-1].content == "总额 [[total]] 元。"
