"""数字溯源探针（只统计不拦截）的回归测试。

探针的价值全在"读数可信"上，所以用例集中在两件事：
**该命中的不能被算成未命中**（误报会让人误判模型在编数），
**真没出处的必须被记下来**（漏报会让探针变成安慰剂）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from sandbox_agent.config import Settings
from sandbox_agent.runner import execute_turn
from sandbox_agent.trace import Tracer
from sandbox_agent.verify import check_answer, extract_numbers


class _Agent:
    def __init__(self, messages: list) -> None:
        self.messages = messages

    def invoke(self, payload: dict, config: dict | None = None) -> dict:
        return {"messages": list(payload["messages"]) + self.messages}


def _session(settings: Settings, directory: Path) -> SimpleNamespace:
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


def _turn_record(directory: Path) -> dict:
    records = [
        json.loads(line)
        for line in (directory / "trace.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    return next(record for record in records if record["event"] == "turn")


# ------------------------------------------------------------------ 抽取


def test_extract_numbers_handles_chinese_context() -> None:
    """中文前缀不能挡住匹配：`占35.2%` 里的数字必须抽得出来；量纲词要跟着数字走。"""
    text = "华东 99.24 万元占35.2%，是西南的 2.2 倍；n=12480，同比 -3.5%。"
    assert extract_numbers(text) == ["99.24万", "35.2%", "2.2", "12480", "-3.5%"]


def test_extract_numbers_ignores_identifiers() -> None:
    """`v1.2` / `df2` 里的数字是标识符，不是结论数值。"""
    assert extract_numbers("见 v1.2 与 df2 字段") == []


def test_extract_numbers_drops_single_digit_noise() -> None:
    """一位数与两位数不纳入：它们几乎必然命中，计入只会稀释比例。"""
    assert extract_numbers("共 3 个区域，42 行，120 条明细") == ["120"]


def test_extract_numbers_keeps_decimals_regardless_of_length() -> None:
    assert extract_numbers("增长 4.2 倍") == ["4.2"]


def test_extract_numbers_without_filter() -> None:
    assert extract_numbers("3 与 42", meaningful_only=False) == ["3", "42"]


def test_extract_numbers_thousands_separator() -> None:
    assert extract_numbers("12,480 行") == ["12,480"]


def test_latex_thousands_separator_is_rejoined() -> None:
    """实测坑：`452{,}493` 被正则切成 `452` 与 `493` 两个碎片，一次产生两条假警报。"""
    assert extract_numbers(r"$$\frac{452{,}493}{751{,}137}$$") == ["452,493", "751,137"]


def test_unit_is_folded_into_the_token() -> None:
    assert extract_numbers("耗时 126 万 ms，峰值 3.5 亿") == ["126万", "3.5亿"]


# ------------------------------------------------------------------ 比对


def test_unit_wan_is_converted_before_matching() -> None:
    """实测坑：stdout 是 `144673` 元，答案写 `14.47 万元`，同一件事。"""
    check = check_answer("华东 14.47 万元", ["华东 144673 元"])
    assert check.matched == 1
    assert check.samples == ()


def test_unit_matches_both_directions() -> None:
    """证据写 `14.47 万`、答案写 `144700`，也要对得上。"""
    check = check_answer("合计 144700 元", ["合计 14.47 万"])
    assert check.matched == 1


def test_unit_does_not_rescue_fabricated_numbers() -> None:
    """单位换算是换算，不是免检：池里没有同量级的数，照样标可疑。"""
    check = check_answer("成本 300 万元", ["收入 144673"])
    assert check.unmatched == 1
    assert check.samples == ("300万",)


def test_seconds_are_converted_to_milliseconds() -> None:
    """实测坑：时延数据里 stdout 是毫秒，答案写「12.90 秒」。"""
    check = check_answer("中位数 12.90 秒", ["中位数 12900 ms"])
    assert check.matched == 1


def test_seconds_match_when_evidence_is_also_in_seconds() -> None:
    """反过来也要成立：证据里本来就写秒，不能因为只保留换算值而漏判。"""
    check = check_answer("中位数 12.90 秒", ["中位数 12.90"])
    assert check.matched == 1


def test_exact_match() -> None:
    check = check_answer("合计 12480 元", ["合计: 12480"])
    assert (check.total, check.matched, check.unmatched) == (1, 1, 0)
    assert check.ratio == 0.0


def test_rounded_value_counts_as_match() -> None:
    """答案写两位小数、stdout 有更多位，属于正常四舍五入，必须算命中。"""
    check = check_answer("华东 99.24", ["华东 99.2412"])
    assert check.matched == 1
    assert check.samples == ()


def test_value_beyond_tolerance_is_unmatched() -> None:
    """99.24 与 99.30 差 0.06，超出两位小数的容差，应判未命中。"""
    check = check_answer("华东 99.24", ["华东 99.30"])
    assert check.unmatched == 1
    assert check.samples == ("99.24",)


def test_percentage_matches_decimal_in_stdout() -> None:
    """答案写 35.2%，stdout 里是 0.352，是同一件事。"""
    check = check_answer("占比 35.2%", ["share 0.352"])
    assert check.matched == 1


def test_thousands_separator_matches_plain_digits() -> None:
    check = check_answer("共 12,480 行", ["rows 12480"])
    assert check.matched == 1


def test_empty_pool_marks_everything_unmatched() -> None:
    check = check_answer("华东 99.24 万元", [])
    assert (check.total, check.matched, check.unmatched) == (1, 0, 1)
    assert check.ratio == 1.0
    assert check.pool == 0


def test_no_numbers_in_answer() -> None:
    check = check_answer("数据不足，无法计算。", ["随便什么 1 2 3"])
    assert check.total == 0
    assert check.ratio == 0.0


def test_samples_are_unique_and_capped() -> None:
    answer = "编造 " + "、".join(f"{100 + index}.5" for index in range(8))
    check = check_answer(answer, [])
    assert check.unmatched == 8
    assert len(check.samples) == 5
    assert len(set(check.samples)) == 5


def test_fabricated_number_is_flagged() -> None:
    """典型失败：stdout 里只有区域合计，回答却多出一个"毛利率 42.7%"。"""
    evidence = ["华东 1200\n华南 900\n合计 2100"]
    check = check_answer("合计 2100，毛利率 42.7%，华南 900。", evidence)
    assert check.total == 3
    assert check.matched == 2
    assert check.samples == ("42.7%",)


def test_derived_sum_is_not_flagged() -> None:
    """真实场景：35.2% + 26.7% = 61.9%，是模型自己的加法，不是编造。"""
    check = check_answer("华东与华南合计占 61.9%", ["华东 35.2\n华南 26.7"], explain_derived=True)
    assert check.derived == 1
    assert check.unmatched == 0
    assert check.ratio == 0.0


def test_derived_ratio_is_not_flagged() -> None:
    """真实场景：992412 / 452493 ≈ 2.19，回答写"约 2.2 倍"。"""
    check = check_answer("华东是西南的 2.2 倍", ["华东 992412\n西南 452493"], explain_derived=True)
    assert check.derived == 1
    assert check.unmatched == 0


def test_derived_needs_two_numbers_in_pool() -> None:
    """池里只有一个数时无法构成派生，未命中必须留在可疑里。"""
    check = check_answer("其他指标 77.7", ["只有一个 88888"], explain_derived=True)
    assert check.derived == 0
    assert check.unmatched == 1


def test_derived_is_off_by_default() -> None:
    """默认不做派生解释：心算留在 samples 里让人自己看。

    实测依据（13 个编造样本）：开着派生只检出 3 个，关掉检出 13 个。
    漏报让人以为没问题，误报只是多看一眼。
    """
    check = check_answer("华东与华南合计占 61.9%", ["华东 35.2\n华南 26.7"])
    assert check.derived == 0
    assert check.unmatched == 1
    assert check.samples == ("61.9%",)


def test_counts_partition_the_total() -> None:
    evidence = ["甲 1200\n乙 900"]
    check = check_answer("甲 1200，乙 900，合计 60.0%，另有多余 77.7。", evidence)
    assert check.total == check.matched + check.derived + check.unmatched


def test_pool_size_is_reported() -> None:
    check = check_answer("值 5.5", ["1 2 3 4 5.5 6 7"])
    assert check.pool == 7


# --------------------------------------------------------------- runner 接入


def _probe_agent(answer: str) -> _Agent:
    return _Agent(
        [
            AIMessage(
                content="",
                tool_calls=[{"name": "run_python", "args": {"code": "print(1)"}, "id": "c1"}],
            ),
            ToolMessage(content="── stdout ──\n华东 99.2412\n华南 88.5", tool_call_id="c1"),
            AIMessage(content=answer),
        ]
    )


def test_turn_event_carries_number_check(settings: Settings, tmp_path: Path) -> None:
    session = _session(settings, tmp_path)
    outcome = execute_turn(session, _probe_agent("华东 99.24，华南 88.5，另有 12.3 无法溯源。"), [], "对比一下")

    record = _turn_record(tmp_path)["number_check"]
    assert record["total"] == 3
    assert record["matched"] == 2
    assert record["derived"] == 0
    assert record["unmatched"] == 1
    assert record["samples"] == ["12.3"]
    assert record["ratio"] == pytest.approx(0.3333, abs=1e-4)
    # 探针不改输出
    assert outcome.answer == "华东 99.24，华南 88.5，另有 12.3 无法溯源。"


def test_probe_failure_never_breaks_the_turn(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """探针是观测，不是关卡：它自己坏掉时只能留一条 error，不能影响回答。"""

    def boom(*args: object, **kwargs: object) -> None:
        raise RuntimeError("probe exploded")

    monkeypatch.setattr("sandbox_agent.runner.check_answer", boom)
    session = _session(settings, tmp_path)
    outcome = execute_turn(session, _probe_agent("华东 99.24。"), [], "跑一下")

    assert outcome.error is None
    assert outcome.answer == "华东 99.24。"
    record = _turn_record(tmp_path)["number_check"]
    assert record == {"error": "RuntimeError"}


def test_probe_can_be_disabled(settings: Settings, tmp_path: Path) -> None:
    session = _session(settings.model_copy(update={"number_check": False}), tmp_path)
    execute_turn(session, _probe_agent("华东 99.24。"), [], "跑一下")
    assert "number_check" not in _turn_record(tmp_path)
