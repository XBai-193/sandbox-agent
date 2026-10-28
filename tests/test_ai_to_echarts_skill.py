"""ai-to-echarts 技能：请求契约、编译结果与宿主 spec 的端到端约束。

这里真正要守住的是「技能只翻译、不改数」：编译出来的每个值都要等于输入，
且必须能过宿主 ``charts/spec.py`` 的白名单与主题注入。任何一条不满足，
模型就会在真实会话里拿到一张渲染失败的图。
"""

from __future__ import annotations

import importlib.util
import json
import runpy
import sys
from pathlib import Path

import pytest

from sandbox_agent.charts import build_option, validate_spec

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "ai-to-echarts"
CHART_PATH = SKILL_DIR / "scripts" / "chart.py"


def _load_chart_module():
    name = "ai_to_echarts_chart_under_test"
    spec = importlib.util.spec_from_file_location(name, CHART_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    finally:
        sys.dont_write_bytecode = previous
    return module


chart = _load_chart_module()


def _request(**overrides):
    request = {
        "title": "各区域加班时长",
        "source": "加班明细.xlsx · n=128",
        "categories": ["华东", "华南", "华北"],
        "series": [{"name": "加班时长", "data": [128, 96, 152]}],
        "chartType": "bar",
        "unit": "小时",
    }
    request.update(overrides)
    return request


def _compile(**overrides):
    spec, request = chart.compile_request(_request(**overrides))
    validated = validate_spec(spec)
    return validated, build_option(validated), request


def _reject(**overrides):
    with pytest.raises(chart.CompileError) as excinfo:
        chart.compile_request(_request(**overrides))
    return excinfo.value


def test_bar_compiles_to_host_spec() -> None:
    spec, option, _ = _compile()
    assert spec["kind"] == "bar"
    assert spec["title"] == "各区域加班时长"
    assert spec["source"] == "加班明细.xlsx · n=128"
    assert spec["xAxis"]["data"] == ["华东", "华南", "华北"]
    assert spec["yAxis"]["name"] == "小时"
    assert spec["series"][0]["data"] == [128, 96, 152]
    assert option["xAxis"]["data"] == ["华东", "华南", "华北"]
    assert option["series"][0]["type"] == "bar"


def test_auto_selects_line_for_time_categories() -> None:
    spec, _, request = _compile(
        chartType=None,
        categories=["1月", "2月", "3月", "4月"],
        series=[{"name": "订单", "data": [1, 2, 3, 4]}],
    )
    assert request.chart_type == "line"
    assert request.chart_type_source == "auto"
    assert spec["kind"] == "line"


def test_time_axis_emits_pairs_and_rejects_null() -> None:
    spec, option, _ = _compile(
        chartType="line",
        categories=None,
        time=["2024-01-05", "2024-03-18", "2024-06-02"],
        series=[{"name": "加班", "data": [12, 20, 8]}],
    )
    assert spec["xAxis"] == {"type": "time"}
    assert spec["series"][0]["data"] == [["2024-01-05", 12], ["2024-03-18", 20], ["2024-06-02", 8]]
    assert option["xAxis"]["type"] == "time"

    error = _reject(
        chartType="line",
        categories=None,
        time=["2024-01-05", "2024-03-18"],
        series=[{"name": "加班", "data": [12, None]}],
    )
    assert "不允许 null" in error.as_text() or "null" in error.as_text()


def test_horizontal_rule_and_inverse() -> None:
    categories = [f"客户{i:02d}" for i in range(1, 14)]
    spec, option, request = _compile(categories=categories, series=[{"name": "金额", "data": list(range(13))}])
    assert request.horizontal_effective is True
    assert spec["xAxis"]["type"] == "value"
    assert spec["yAxis"]["type"] == "category"
    assert option["yAxis"]["inverse"] is True


def test_explicit_vertical_overrides_horizontal_rule() -> None:
    categories = [f"客户{i:02d}" for i in range(1, 14)]
    spec, _, request = _compile(
        categories=categories,
        series=[{"name": "金额", "data": list(range(13))}],
        horizontal=False,
    )
    assert spec["yAxis"]["type"] == "value"
    assert any("horizontal=false" in item for item in request.warnings)


def test_stacked_bar_sets_stack() -> None:
    spec, option, _ = _compile(
        chartType="stackedBar",
        series=[
            {"name": "华东", "data": [1, 2, 3]},
            {"name": "华南", "data": [4, 5, 6]},
        ],
    )
    assert spec["series"][0]["stack"] == "total"
    assert option["series"][1]["stack"] == "total"


def test_pie_skips_null_and_warns() -> None:
    spec, option, request = _compile(
        chartType="pie",
        categories=["华东", "华南", "华北"],
        series=[{"name": "销售额", "data": [10, None, 5]}],
        unit="万元",
    )
    assert spec["series"][0]["data"] == [{"name": "华东", "value": 10}, {"name": "华北", "value": 5}]
    assert spec["subtitle"] == "单位：万元"
    assert option["tooltip"]["trigger"] == "item"
    assert any("null" in item for item in request.warnings)


def test_scatter_uses_pairs_and_axis_names() -> None:
    spec, option, _ = _compile(
        chartType="scatter",
        categories=None,
        series=[{"name": "门店A", "data": [[8, 82], [10, 85]]}],
        axisNames={"x": "投入", "y": "产出"},
    )
    assert spec["xAxis"] == {"type": "value", "name": "投入"}
    assert spec["yAxis"] == {"type": "value", "name": "产出"}
    assert spec["series"][0]["data"] == [[8, 82], [10, 85]]
    assert option["xAxis"]["type"] == "value"


@pytest.mark.parametrize(
    ("chart_type", "categories", "data", "kind"),
    [
        ("radar", ["技能", "沟通", "交付", "学习"], [80, 70, 90, 85], "radar"),
        ("funnel", ["曝光", "点击", "下单", "支付"], [1000, 320, 80, 40], "funnel"),
        ("gauge", ["季度目标"], [72], "gauge"),
    ],
)
def test_special_chart_types_render(chart_type: str, categories: list[str], data: list[float], kind: str) -> None:
    spec, option, _ = _compile(
        chartType=chart_type,
        categories=categories,
        series=[{"name": "指标", "data": data}],
        unit="%" if chart_type == "gauge" else None,
    )
    assert spec["kind"] == kind
    assert option["series"][0]["type"] == kind
    if kind == "radar":
        assert len(option["radar"]["indicator"]) == 4
        assert option["radar"]["indicator"][0]["max"] >= 80
    if kind == "gauge":
        assert option["series"][0]["detail"]["formatter"] == "{value}%"


def test_combo_compiles_bar_and_line() -> None:
    spec, option, request = _compile(
        chartType="combo",
        categories=["达标", "高", "超高"],
        axisNames={"x": "时延档位"},
        unit="次数 / 占比%",
        series=[
            {"name": "次数", "type": "bar", "data": [442, 259, 285]},
            {"name": "占比%", "type": "line", "data": [44.8, 26.3, 28.9], "smooth": True},
        ],
    )
    assert spec["kind"] == "combo"
    assert spec["xAxis"]["name"] == "时延档位"
    assert spec["yAxis"]["name"] == "次数 / 占比%"
    assert [item["type"] for item in spec["series"]] == ["bar", "line"]
    assert [item["type"] for item in option["series"]] == ["bar", "line"]
    assert option["series"][1]["smooth"] is True
    assert request.chart_type == "combo"


def test_combo_requires_both_series_types() -> None:
    error = _reject(
        chartType="combo",
        series=[
            {"name": "a", "type": "bar", "data": [1, 2, 3]},
            {"name": "b", "type": "bar", "data": [4, 5, 6]},
        ],
    )
    assert "combo" in error.as_text()


def test_series_type_only_allowed_for_combo() -> None:
    error = _reject(
        chartType="bar",
        series=[{"name": "a", "type": "bar", "data": [1, 2, 3]}],
    )
    assert "只用于 combo" in error.as_text()


def test_reject_length_mismatch_has_three_part_message() -> None:
    error = _reject(series=[{"name": "加班时长", "data": [1, 2]}])
    text = error.as_text()
    assert text.startswith("无法生成图表：")
    assert "原因：" in text
    assert "上游需要：" in text


def test_reject_unknown_field() -> None:
    error = _reject(charttype="bar")
    assert "未知字段" in error.as_text()


def test_reject_too_many_categories() -> None:
    error = _reject(
        categories=[f"c{i}" for i in range(51)],
        series=[{"name": "x", "data": list(range(51))}],
    )
    assert "50" in error.as_text()


def test_reject_time_not_monotonic() -> None:
    error = _reject(
        chartType="line",
        categories=None,
        time=["2024-01-05", "2024-01-01"],
        series=[{"name": "x", "data": [1, 2]}],
    )
    assert "严格递增" in error.as_text()


def test_repairs_string_numbers_and_null_like() -> None:
    spec, _, request = _compile(series=[{"name": "x", "data": ["1,234", "-", "12.5"]}])
    assert spec["series"][0]["data"] == [1234, None, 12.5]
    assert request.repairs


def test_cli_writes_file_and_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    source = tmp_path / "request.json"
    source.write_text(json.dumps(_request(), ensure_ascii=False), encoding="utf-8")
    code = chart.run(source, str(tmp_path), "demo")
    assert code == 0

    output = tmp_path / "demo.chart.json"
    assert output.is_file()
    spec = validate_spec(json.loads(output.read_text(encoding="utf-8")))
    build_option(spec)

    captured = capsys.readouterr().out
    assert "SUMMARY {" in captured
    summary = json.loads(captured.splitlines()[-1].removeprefix("SUMMARY "))
    assert summary["ok"] is True
    assert summary["chartType"] == "bar"
    assert summary["points"] == 3


def test_script_entry_works_under_runpy_like_run_skill_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """run_skill_script 用 runpy.run_path + 显式 main()，必须与直接 import 等价。"""
    source = tmp_path / "request.json"
    source.write_text(json.dumps(_request(), ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(
        sys,
        "argv",
        [str(CHART_PATH), "--input", str(source), "--out", str(tmp_path), "--name", "runpy"],
    )
    namespace = runpy.run_path(str(CHART_PATH), run_name="skill_main")
    entry = namespace.get("main")
    assert callable(entry)
    assert entry() == 0
    assert (tmp_path / "runpy.chart.json").is_file()


def test_every_example_compiles_and_validates() -> None:
    examples = sorted((SKILL_DIR / "examples").glob("*.request.json"))
    assert examples, "技能示例目录不应为空"
    for path in examples:
        spec, _ = chart.compile_request(json.loads(path.read_text(encoding="utf-8")))
        validated = validate_spec(spec)
        build_option(validated)


def test_skill_is_discovered_and_pinned_for_chart_questions() -> None:
    from sandbox_agent.config import Settings
    from sandbox_agent.skills import match_skills, scan_skills

    settings = Settings(_env_file=None, skills_dir=ROOT / "skills")
    skills = scan_skills(settings)
    assert "ai-to-echarts" in {skill.name for skill in skills}
    matched = {skill.name for skill in match_skills("画个销售趋势图", skills)}
    assert "ai-to-echarts" in matched
    matched = {skill.name for skill in match_skills("帮我做一个图表", skills)}
    assert "ai-to-echarts" in matched
