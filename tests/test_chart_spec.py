"""图表 spec 校验器：边界、限额与主题注入。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sandbox_agent.charts import ChartSpecError, build_option, load_chart, validate_spec


def base_spec(**overrides):
    spec = {
        "schema": 1,
        "title": "各区域销售额",
        "subtitle": "2024 · 单位：万元",
        "xAxis": {"type": "category", "name": "区域", "data": ["华东", "华南"]},
        "yAxis": {"name": "销售额"},
        "series": [{"type": "bar", "name": "销售额", "data": [99.2, 75.1]}],
        "source": "sales_2024.xlsx · n=288",
    }
    spec.update(overrides)
    return spec


def test_minimal_spec_builds_option() -> None:
    spec = validate_spec(base_spec())
    option = build_option(spec)
    assert option["xAxis"]["data"] == ["华东", "华南"]
    assert option["series"][0]["type"] == "bar"
    assert option["backgroundColor"] == "transparent"
    assert option["title"]["text"] == "各区域销售额"
    assert "dataZoom" not in option


def test_unknown_top_level_field_is_rejected() -> None:
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(base_spec(tooltip={"formatter": "<img src=x>"}))
    assert "tooltip" in str(excinfo.value)
    assert "不支持" in excinfo.value.as_feedback()


def test_unknown_series_field_is_rejected() -> None:
    bad = base_spec(series=[{"type": "bar", "name": "a", "data": [1], "itemStyle": {}}])
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(bad)
    assert "series[0].itemStyle" in str(excinfo.value)


def test_title_too_long() -> None:
    with pytest.raises(ChartSpecError):
        validate_spec(base_spec(title="长" * 81))


def test_too_many_series() -> None:
    series = [{"type": "line", "name": f"s{i}", "data": [1]} for i in range(9)]
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(base_spec(series=series))
    assert "最多 8 条" in excinfo.value.as_feedback()


def test_points_per_series_limit() -> None:
    series = [{"type": "line", "name": "a", "data": list(range(501))}]
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(base_spec(series=series, xAxis={"type": "category", "data": [str(i) for i in range(501)]}))
    assert "500" in excinfo.value.as_feedback()


def test_total_points_limit() -> None:
    categories = [str(i) for i in range(500)]
    series = [{"type": "line", "name": f"s{i}", "data": [1] * 500} for i in range(5)]
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(base_spec(series=series, xAxis={"type": "category", "data": categories}))
    assert "2000" in excinfo.value.as_feedback()


def test_nan_becomes_null_and_bool_rejected() -> None:
    spec = validate_spec(
        base_spec(
            xAxis={"type": "category", "data": ["a", "b", "c"]},
            series=[{"type": "line", "name": "a", "data": [1.0, float("nan"), float("inf")]}],
        )
    )
    assert spec["series"][0]["data"] == [1.0, None, None]

    with pytest.raises(ChartSpecError):
        validate_spec(base_spec(series=[{"type": "line", "name": "a", "data": [True, 2]}]))


def test_forbidden_prefix_is_rejected() -> None:
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(base_spec(title="趋势 https://evil.example/x.png"))
    assert "外部资源" in excinfo.value.as_feedback()


def test_pie_rules() -> None:
    good = base_spec(
        xAxis=None,
        yAxis=None,
        series=[{"type": "pie", "data": [{"name": "华东", "value": 40}, {"name": "华南", "value": 60}]}],
    )
    good.pop("xAxis")
    good.pop("yAxis")
    option = build_option(validate_spec(good))
    assert option["series"][0]["type"] == "pie"
    assert option["tooltip"]["trigger"] == "item"

    with pytest.raises(ChartSpecError):
        validate_spec({**good, "series": [{"type": "pie", "data": [{"name": "华东"}]}]})
    with pytest.raises(ChartSpecError):
        validate_spec(
            {
                **good,
                "series": [{"type": "pie", "data": [{"name": f"n{i}", "value": 1} for i in range(31)]}],
            }
        )


def test_stack_only_for_line_and_bar() -> None:
    with pytest.raises(ChartSpecError):
        validate_spec(base_spec(series=[{"type": "scatter", "name": "a", "data": [1], "stack": "x"}]))


def test_datazoom_when_many_points() -> None:
    values = list(range(80))
    spec = validate_spec(
        base_spec(
            xAxis={"type": "category", "data": [f"t{i}" for i in values]},
            series=[{"type": "line", "name": "a", "data": values}],
        )
    )
    option = build_option(spec)
    assert option["dataZoom"][0]["type"] == "inside"


def test_pii_label_is_rejected() -> None:
    """图表数据会原样到浏览器，标签里出现手机号/身份证必须拦下。"""
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(
            base_spec(
                xAxis={"type": "category", "data": ["13800138000", "华东"]},
                series=[{"type": "bar", "name": "a", "data": [1, 2]}],
            )
        )
    assert "个人身份信息" in excinfo.value.as_feedback()


def test_missing_source_is_rejected() -> None:
    spec = base_spec()
    spec.pop("source")
    with pytest.raises(ChartSpecError) as excinfo:
        validate_spec(spec)
    assert "source" in str(excinfo.value)


def test_load_chart_rewrites_file(tmp_path: Path) -> None:
    path = tmp_path / "a.chart.json"
    path.write_text(json.dumps(base_spec(), ensure_ascii=False), encoding="utf-8")
    _option, meta = load_chart(path)
    assert meta.kind == "chart"
    assert meta.points == 2
    rewritten = json.loads(path.read_text(encoding="utf-8"))
    assert rewritten["series"][0]["type"] == "bar"
    assert "grid" in rewritten


def test_load_chart_reports_bad_json(tmp_path: Path) -> None:
    path = tmp_path / "bad.chart.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ChartSpecError) as excinfo:
        load_chart(path)
    assert "合法 JSON" in excinfo.value.as_feedback()


def test_horizontal_bar_uses_y_category_and_inverse() -> None:
    spec = validate_spec(
        base_spec(
            xAxis={"type": "value", "name": "万元"},
            yAxis={"type": "category", "data": ["华东", "华南", "华北"]},
            series=[{"type": "bar", "name": "销售额", "data": [9, 7, 5]}],
        )
    )
    option = build_option(spec)
    assert option["xAxis"]["type"] == "value"
    assert option["yAxis"]["type"] == "category"
    assert option["yAxis"]["inverse"] is True
    assert option["yAxis"]["data"] == ["华东", "华南", "华北"]


def test_time_axis_uses_pairs_and_no_data() -> None:
    spec = validate_spec(
        base_spec(
            xAxis={"type": "time"},
            yAxis={"name": "小时"},
            series=[
                {
                    "type": "line",
                    "name": "加班",
                    "data": [["2024-01-05", 12], ["2024-03-18", 20]],
                }
            ],
        )
    )
    option = build_option(spec)
    assert option["xAxis"]["type"] == "time"
    assert "data" not in option["xAxis"]
    assert option["series"][0]["data"] == [["2024-01-05", 12], ["2024-03-18", 20]]
    assert option["series"][0]["connectNulls"] is False


def test_scatter_requires_value_axes_and_pairs() -> None:
    spec = validate_spec(
        base_spec(
            xAxis={"type": "value", "name": "投入"},
            yAxis={"type": "value", "name": "产出"},
            series=[{"type": "scatter", "name": "门店A", "data": [[8, 82], [10, 85]]}],
        )
    )
    option = build_option(spec)
    assert option["xAxis"]["type"] == "value"
    assert option["series"][0]["data"] == [[8, 82], [10, 85]]

    with pytest.raises(ChartSpecError):
        validate_spec(
            base_spec(
                xAxis={"type": "value"},
                yAxis={"type": "value"},
                series=[{"type": "scatter", "name": "a", "data": [1, 2]}],
            )
        )


def test_radar_funnel_gauge_build_options() -> None:
    radar = validate_spec(
        base_spec(
            xAxis={"type": "category", "data": ["技能", "沟通", "交付", "学习"]},
            yAxis=None,
            series=[{"type": "radar", "name": "张三", "data": [80, 70, 90, 85]}],
        )
    )
    radar_option = build_option(radar)
    assert radar_option["series"][0]["type"] == "radar"
    assert len(radar_option["radar"]["indicator"]) == 4
    assert radar_option["radar"]["indicator"][0]["max"] >= 80

    funnel = validate_spec(
        base_spec(
            xAxis=None,
            yAxis=None,
            series=[
                {
                    "type": "funnel",
                    "name": "人数",
                    "data": [{"name": "曝光", "value": 1000}, {"name": "点击", "value": 320}],
                }
            ],
        )
    )
    funnel_option = build_option(funnel)
    assert funnel_option["series"][0]["type"] == "funnel"
    assert funnel_option["series"][0]["sort"] == "none"

    gauge = validate_spec(
        base_spec(
            xAxis=None,
            yAxis=None,
            series=[{"type": "gauge", "name": "完成率", "data": [{"name": "季度目标", "value": 72}]}],
        )
    )
    gauge_option = build_option(gauge)
    assert gauge_option["series"][0]["detail"]["formatter"] == "{value}%"
    assert gauge_option["series"][0]["max"] == 100


def test_bar_line_combo_still_supported() -> None:
    """历史 latency 报告用柱线组合；技能集成不能把已有产物挡在门外。"""
    spec = validate_spec(
        base_spec(
            series=[
                {"type": "bar", "name": "次数", "data": [442, 259, 285]},
                {"type": "line", "name": "占比%", "data": [44.8, 26.3, 28.9], "smooth": True},
            ],
            xAxis={"type": "category", "data": ["a", "b", "c"]},
        )
    )
    assert spec["kind"] == "combo"
    option = build_option(spec)
    assert [item["type"] for item in option["series"]] == ["bar", "line"]
    assert option["series"][1]["smooth"] is True
    assert option["xAxis"]["boundaryGap"] is True


def test_time_axis_rejects_mixed_series() -> None:
    with pytest.raises(ChartSpecError):
        validate_spec(
            base_spec(
                xAxis={"type": "time"},
                series=[
                    {"type": "line", "name": "a", "data": [["2024-01-01", 1]]},
                    {"type": "bar", "name": "b", "data": [["2024-01-01", 2]]},
                ],
            )
        )


def test_gauge_rejects_out_of_range() -> None:
    with pytest.raises(ChartSpecError):
        validate_spec(
            base_spec(
                xAxis=None,
                yAxis=None,
                series=[{"type": "gauge", "name": "完成率", "data": [{"name": "目标", "value": 128}]}],
            )
        )
