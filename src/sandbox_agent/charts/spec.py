"""图表 spec：校验、限额与 ECharts option 生成。

为什么模型只写「受限子集」而不是完整 option：
ECharts option 里能放 `formatter`（可注入 HTML）、`image://`（拉外部图片）、
`itemStyle.normal`（旧版本写法）等等。让模型直接写，等于让它写前端代码，
服务端既无法校验也无法兜底。这里只接受 7 个顶层字段，其余一律拒绝并回显原因。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

ALLOWED_TOP = {"schema", "title", "subtitle", "xAxis", "yAxis", "series", "source"}
ALLOWED_AXIS = {"type", "name", "data"}
ALLOWED_SERIES = {"type", "name", "data", "stack", "area", "smooth"}
CHART_TYPES = {"line", "bar", "scatter", "pie"}

MAX_TITLE = 80
MAX_SERIES_NAME = 40
MAX_SOURCE = 120
MAX_SERIES = 8
MAX_POINTS_PER_SERIES = 500
MAX_POINTS_TOTAL = 2000
MAX_PIE_SLICES = 30
MAX_BYTES = 256 * 1024
DATAZOOM_THRESHOLD = 50

# 出现即拒绝：这些前缀能把图表变成外部请求或脚本注入的入口
FORBIDDEN_PREFIXES = ("image://", "path://", "http://", "https://", "javascript:", "data:")

# 图表数据会原样发到浏览器，标签里不该出现能定位到个人的标识
PII_PATTERNS = (
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),  # 身份证
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),  # 手机号
)

# 与 web/src/styles.css 的设计变量对齐，保证图表和界面同色系
PALETTE = [
    "#5b8cff",
    "#4dc9a0",
    "#e5a06a",
    "#c792ea",
    "#9ecb8a",
    "#e06c75",
    "#56b6c2",
    "#d19a66",
]
TEXT = "#e7ebf2"
MUTED = "#8b94a7"
GRID = "#232a36"
PANEL = "#141821"
BORDER = "#2a3140"


class ChartSpecError(ValueError):
    """带字段定位与修改建议的校验错误。"""

    def __init__(self, field: str, reason: str, hint: str = "") -> None:
        super().__init__(f"{field}：{reason}")
        self.field = field
        self.reason = reason
        self.hint = hint

    def as_feedback(self) -> str:
        text = str(self)
        if self.hint:
            text += f"（{self.hint}）"
        return text


@dataclass(slots=True)
class ChartMeta:
    title: str
    points: int
    kind: str


def _text(value: Any, field: str, limit: int, *, required: bool = True) -> str:
    if value is None:
        if required:
            raise ChartSpecError(field, "缺失")
        return ""
    if not isinstance(value, str):
        raise ChartSpecError(field, f"必须是字符串，实际是 {type(value).__name__}")
    text = value.strip()
    if required and not text:
        raise ChartSpecError(field, "不能为空")
    if len(text) > limit:
        raise ChartSpecError(field, f"超过 {limit} 字符（当前 {len(text)}）", "精简一下标题或名称")
    lowered = text.lower()
    for prefix in FORBIDDEN_PREFIXES:
        if prefix in lowered:
            raise ChartSpecError(field, f"包含不允许的内容 {prefix}", "图表里不允许引用外部资源或脚本")
    for pattern in PII_PATTERNS:
        if pattern.search(text):
            raise ChartSpecError(
                field,
                "疑似包含个人身份信息（身份证/手机号）",
                "图表只放聚合结果；明细请先在 pandas 里脱敏或汇总",
            )
    return text


def _number(value: Any, field: str) -> float | int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChartSpecError(field, f"必须是数字，实际是 {type(value).__name__}")
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None  # 转成 null，JSON 里表示断点，避免整张图作废
        return round(value, 6)
    return value


def _check_keys(raw: dict[str, Any], allowed: set[str], field: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ChartSpecError(
            f"{field}.{unknown[0]}",
            "不支持的字段",
            f"可用字段：{', '.join(sorted(allowed))}",
        )


def _validate_axis(raw: Any, field: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ChartSpecError(field, "必须是对象，例如 {\"type\": \"category\", \"data\": [...]}")
    _check_keys(raw, ALLOWED_AXIS, field)

    axis_type = raw.get("type", "category")
    if axis_type not in {"category", "value"}:
        raise ChartSpecError(f"{field}.type", f"只支持 category / value，收到 {axis_type!r}")

    name = _text(raw.get("name"), f"{field}.name", MAX_TITLE, required=False)
    axis: dict[str, Any] = {"type": axis_type}
    if name:
        axis["name"] = name

    data = raw.get("data")
    if data is not None:
        if not isinstance(data, list):
            raise ChartSpecError(f"{field}.data", "必须是数组")
        if len(data) > MAX_POINTS_PER_SERIES:
            raise ChartSpecError(
                f"{field}.data",
                f"最多 {MAX_POINTS_PER_SERIES} 项（当前 {len(data)}）",
                "先在 pandas 里聚合或抽样，不要把明细直接画上去",
            )
        cleaned: list[str | int | float] = []
        for index, item in enumerate(data):
            if isinstance(item, str):
                cleaned.append(_text(item, f"{field}.data[{index}]", 40))
            else:
                number = _number(item, f"{field}.data[{index}]")
                cleaned.append(0 if number is None else number)
        axis["data"] = cleaned
    return axis


def _validate_pie_series(series: dict[str, Any], index: int) -> list[dict[str, Any]]:
    data = series.get("data")
    field = f"series[{index}].data"
    if not isinstance(data, list) or not data:
        raise ChartSpecError(field, "饼图需要非空数组", '例如 [{"name": "华东", "value": 99.2}]')
    if len(data) > MAX_PIE_SLICES:
        raise ChartSpecError(
            field,
            f"最多 {MAX_PIE_SLICES} 个扇区（当前 {len(data)}）",
            "先合并成 Top N + 其他",
        )
    slices: list[dict[str, Any]] = []
    for slice_index, item in enumerate(data):
        item_field = f"{field}[{slice_index}]"
        if not isinstance(item, dict):
            raise ChartSpecError(item_field, "每项必须是 {name, value} 对象")
        _check_keys(item, {"name", "value"}, item_field)
        name = _text(item.get("name"), f"{item_field}.name", MAX_SERIES_NAME)
        value = _number(item.get("value"), f"{item_field}.value")
        if value is None:
            raise ChartSpecError(f"{item_field}.value", "不能为空")
        slices.append({"name": name, "value": value})
    return slices


def _validate_numeric_series(series: dict[str, Any], index: int) -> list[float | int | None]:
    data = series.get("data")
    field = f"series[{index}].data"
    if not isinstance(data, list) or not data:
        raise ChartSpecError(field, "需要非空数组", "例如 [12.3, 15.0, 9.8]")
    if len(data) > MAX_POINTS_PER_SERIES:
        raise ChartSpecError(
            field,
            f"单系列最多 {MAX_POINTS_PER_SERIES} 点（当前 {len(data)}）",
            "按月/按周聚合后再画，或改用 matplotlib 出静态图",
        )
    return [_number(item, f"{field}[{i}]") for i, item in enumerate(data)]


def validate_spec(raw: Any) -> dict[str, Any]:
    """校验并归一化 spec；不合法直接抛 ChartSpecError。"""
    if not isinstance(raw, dict):
        raise ChartSpecError("(root)", "必须是 JSON 对象")
    _check_keys(raw, ALLOWED_TOP, "(root)")

    schema = raw.get("schema", SCHEMA_VERSION)
    if schema != SCHEMA_VERSION:
        raise ChartSpecError("schema", f"只支持 {SCHEMA_VERSION}，收到 {schema!r}")

    title = _text(raw.get("title"), "title", MAX_TITLE)
    subtitle = _text(raw.get("subtitle"), "subtitle", MAX_TITLE, required=False)
    source = _text(raw.get("source"), "source", MAX_SOURCE)

    raw_series = raw.get("series")
    if not isinstance(raw_series, list) or not raw_series:
        raise ChartSpecError("series", "需要 1-8 条系列")
    if len(raw_series) > MAX_SERIES:
        raise ChartSpecError("series", f"最多 {MAX_SERIES} 条（当前 {len(raw_series)}）", "先合并次要系列")

    series_list: list[dict[str, Any]] = []
    total_points = 0
    has_pie = False

    for index, item in enumerate(raw_series):
        field = f"series[{index}]"
        if not isinstance(item, dict):
            raise ChartSpecError(field, "必须是对象")
        _check_keys(item, ALLOWED_SERIES, field)

        chart_type = item.get("type")
        if chart_type not in CHART_TYPES:
            raise ChartSpecError(
                f"{field}.type",
                f"不支持 {chart_type!r}",
                f"可用：{', '.join(sorted(CHART_TYPES))}；其他类型请用 matplotlib 出 PNG",
            )

        name = _text(item.get("name"), f"{field}.name", MAX_SERIES_NAME, required=len(raw_series) > 1)

        entry: dict[str, Any] = {"type": chart_type, "name": name or title}

        if chart_type == "pie":
            has_pie = True
            entry["data"] = _validate_pie_series(item, index)
            total_points += len(entry["data"])
            series_list.append(entry)
            continue

        data = _validate_numeric_series(item, index)
        total_points += len(data)
        entry["data"] = data

        stack = item.get("stack")
        if stack is not None:
            if chart_type not in {"line", "bar"}:
                raise ChartSpecError(f"{field}.stack", "只有折线/柱状支持堆叠")
            entry["stack"] = _text(stack, f"{field}.stack", 20)

        if item.get("area") is not None:
            if chart_type != "line":
                raise ChartSpecError(f"{field}.area", "只有折线支持面积填充")
            entry["areaStyle"] = {"opacity": 0.18}

        if item.get("smooth") is not None:
            if chart_type != "line":
                raise ChartSpecError(f"{field}.smooth", "只有折线支持平滑")
            entry["smooth"] = bool(item["smooth"])

        series_list.append(entry)

    if total_points > MAX_POINTS_TOTAL:
        raise ChartSpecError(
            "series",
            f"全部系列合计最多 {MAX_POINTS_TOTAL} 点（当前 {total_points}）",
            "先聚合再画，或拆成多张图",
        )

    spec: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "title": title,
        "subtitle": subtitle,
        "source": source,
        "series": series_list,
        "points": total_points,
        "has_pie": has_pie,
    }

    if has_pie:
        if len(series_list) > 1:
            raise ChartSpecError("series", "饼图只能单独成图", "把饼图和折线拆成两张图")
        spec["xAxis"] = None
        spec["yAxis"] = None
        return spec

    x_axis = raw.get("xAxis")
    if x_axis is None:
        raise ChartSpecError("xAxis", f"{spec['series'][0]['type']} 图需要 xAxis", "例如 {\"type\": \"category\", \"data\": [\"1月\", ...]}")
    spec["xAxis"] = _validate_axis(x_axis, "xAxis")
    spec["yAxis"] = _validate_axis(raw.get("yAxis") or {"type": "value"}, "yAxis")
    spec["yAxis"]["type"] = "value"
    return spec


def build_option(spec: dict[str, Any]) -> dict[str, Any]:
    """把归一化后的 spec 补成前端可直接 setOption 的完整 option。"""
    option: dict[str, Any] = {
        "backgroundColor": "transparent",
        "animationDuration": 280,
        "textStyle": {"fontFamily": "inherit", "color": TEXT, "fontSize": 12},
        "color": PALETTE,
        "title": {
            "text": spec["title"],
            "subtext": spec["subtitle"] or spec["source"],
            "left": 0,
            "top": 0,
            "textStyle": {"color": TEXT, "fontSize": 13, "fontWeight": 500},
            "subtextStyle": {"color": MUTED, "fontSize": 11},
        },
        "grid": {"left": 6, "right": 14, "top": 74, "bottom": 46, "containLabel": True},
        "tooltip": {
            "trigger": "item" if spec["has_pie"] else "axis",
            "backgroundColor": PANEL,
            "borderColor": BORDER,
            "borderWidth": 1,
            "textStyle": {"color": TEXT, "fontSize": 12},
            "axisPointer": {"type": "line", "lineStyle": {"color": BORDER}},
        },
        "aria": {"enabled": True, "description": f"{spec['title']}。数据来源：{spec['source']}"},
    }

    if spec["has_pie"]:
        pie = spec["series"][0]
        option["legend"] = {
            "orient": "vertical",
            "right": 4,
            "top": "middle",
            "textStyle": {"color": MUTED, "fontSize": 11},
            "itemWidth": 8,
            "itemHeight": 8,
            "itemGap": 10,
        }
        option["series"] = [
            {
                "type": "pie",
                "name": pie["name"],
                "radius": ["40%", "64%"],
                "center": ["38%", "54%"],
                "avoidLabelOverlap": True,
                "itemStyle": {"borderColor": PANEL, "borderWidth": 2},
                "label": {"color": TEXT, "fontSize": 11, "formatter": "{b} {d}%"},
                "labelLine": {"lineStyle": {"color": BORDER}},
                "data": pie["data"],
            }
        ]
        return option

    x_axis = spec["xAxis"]
    option["xAxis"] = {
        "type": x_axis["type"],
        "name": x_axis.get("name") or "",
        "nameLocation": "middle",
        "nameGap": 28,
        "nameTextStyle": {"color": MUTED, "fontSize": 11},
        "axisLine": {"lineStyle": {"color": GRID}},
        "axisTick": {"show": False},
        "axisLabel": {"color": MUTED, "fontSize": 11, "hideOverlap": True},
        "splitLine": {"show": False},
    }
    if "data" in x_axis:
        option["xAxis"]["data"] = x_axis["data"]
        option["xAxis"]["boundaryGap"] = spec["series"][0]["type"] == "bar"

    y_axis = spec["yAxis"]
    option["yAxis"] = {
        "type": "value",
        "name": y_axis.get("name") or "",
        "nameLocation": "middle",
        "nameRotate": 90,
        "nameGap": 48,
        "nameTextStyle": {"color": MUTED, "fontSize": 11},
        "axisLine": {"show": False},
        "axisLabel": {"color": MUTED, "fontSize": 11},
        "splitLine": {"lineStyle": {"color": GRID, "type": "dashed"}},
    }

    option["legend"] = {
        "top": 44,
        "left": 0,
        "textStyle": {"color": MUTED, "fontSize": 11},
        "itemWidth": 8,
        "itemHeight": 8,
    }

    rendered: list[dict[str, Any]] = []
    for series in spec["series"]:
        entry: dict[str, Any] = {"type": series["type"], "name": series["name"], "data": series["data"]}
        if series["type"] == "line":
            entry["showSymbol"] = len(series["data"]) <= 40
            entry["symbolSize"] = 5
            entry["lineStyle"] = {"width": 2}
            entry["smooth"] = series.get("smooth", False)
            if "areaStyle" in series:
                entry["areaStyle"] = series["areaStyle"]
            if "stack" in series:
                entry["stack"] = series["stack"]
                entry["areaStyle"] = {"opacity": 0.25}
        elif series["type"] == "bar":
            entry["barMaxWidth"] = 28
            entry["itemStyle"] = {"borderRadius": [3, 3, 0, 0]}
            if "stack" in series:
                entry["stack"] = series["stack"]
        else:  # scatter
            entry["symbolSize"] = 6
        rendered.append(entry)
    option["series"] = rendered

    if spec["points"] > DATAZOOM_THRESHOLD:
        option["dataZoom"] = [
            {"type": "inside", "throttle": 60},
            {
                "type": "slider",
                "height": 14,
                "bottom": 4,
                "borderColor": BORDER,
                "fillerColor": "rgba(91,140,255,0.15)",
                "handleStyle": {"color": "#5b8cff"},
                "textStyle": {"color": MUTED, "fontSize": 10},
            },
        ]
        option["grid"]["bottom"] = 78
    return option


def load_chart(path: Path) -> tuple[dict[str, Any], ChartMeta]:
    """读取沙箱写出的 spec，校验并返回最终 option 与元信息。"""
    raw_bytes = path.read_bytes()
    if len(raw_bytes) > MAX_BYTES:
        raise ChartSpecError("(file)", f"超过 {MAX_BYTES // 1024} KB（当前 {len(raw_bytes) // 1024} KB）", "减少点数或系列")
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ChartSpecError("(file)", f"不是合法 JSON：{exc}", "检查 json.dump 的写法与编码 utf-8") from exc

    spec = validate_spec(raw)
    option = build_option(spec)
    payload = json.dumps(option, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ChartSpecError("(option)", f"生成的 option 超过 {MAX_BYTES // 1024} KB", "减少点数")
    path.write_bytes(payload)
    return option, ChartMeta(title=spec["title"], points=spec["points"], kind="chart")
