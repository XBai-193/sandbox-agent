"""图表 spec：校验、限额与 ECharts option 生成。

为什么模型只写「受限子集」而不是完整 option：
ECharts option 里能放 `formatter`（可注入 HTML）、`image://`（拉外部图片）、
`itemStyle.normal`（旧版本写法）等等。让模型直接写，等于让它写前端代码，
服务端既无法校验也无法兜底。这里只接受白名单字段，其余一律拒绝并回显原因。

自 ai-to-echarts 集成起，spec 增加了三种「不用网格」的图（radar / funnel / gauge）
以及横向条形、时间轴和散点坐标对。它们仍然走同一套白名单 + 默认主题，
技能只负责把数据翻译成 spec，颜色、图例、dataZoom、aria 由这里统一注入。
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

ALLOWED_TOP = {"schema", "title", "subtitle", "xAxis", "yAxis", "series", "source"}
ALLOWED_AXIS = {"type", "name", "data"}
NUMERIC_SERIES_KEYS = {"type", "name", "data", "stack", "area", "smooth"}
PLAIN_SERIES_KEYS = {"type", "name", "data"}

CHART_TYPES = {"line", "bar", "scatter", "pie", "radar", "funnel", "gauge"}
CARTESIAN_TYPES = {"line", "bar", "scatter"}

MAX_TITLE = 80
MAX_SERIES_NAME = 40
MAX_SOURCE = 120
MAX_SERIES = 8
MAX_RADAR_SERIES = 6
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

_TIME_RE = re.compile(
    r"^\d{4}(?:-\d{2}(?:-\d{2})?)?"
    r"(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{1,6})?)?(?:Z|[+-]\d{2}:?\d{2})?)?$"
)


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


def _validate_axis(raw: Any, field: str, *, default_type: str = "category") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ChartSpecError(field, "必须是对象，例如 {\"type\": \"category\", \"data\": [...]}")
    _check_keys(raw, ALLOWED_AXIS, field)

    axis_type = raw.get("type", default_type)
    if axis_type not in {"category", "value", "time"}:
        raise ChartSpecError(f"{field}.type", f"只支持 category / value / time，收到 {axis_type!r}")

    name = _text(raw.get("name"), f"{field}.name", MAX_TITLE, required=False)
    axis: dict[str, Any] = {"type": axis_type}
    if name:
        axis["name"] = name

    data = raw.get("data")
    if axis_type in {"value", "time"}:
        if data is not None:
            raise ChartSpecError(
                f"{field}.data",
                f"{axis_type} 轴不接受 data",
                "数值 / 时间轴的刻度由数据决定；类目请改用 category 轴",
            )
        return axis

    if data is None:
        return axis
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


def _validate_numeric_series(
    series: dict[str, Any], index: int, expected: int | None
) -> list[float | int | None]:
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
    cleaned = [_number(item, f"{field}[{i}]") for i, item in enumerate(data)]
    if expected is not None and len(cleaned) != expected:
        raise ChartSpecError(
            field,
            f"长度 {len(cleaned)} 与类目数 {expected} 不一致",
            "补齐缺值（用 null），或删除多余类目",
        )
    if all(item is None for item in cleaned):
        raise ChartSpecError(field, "全部为 null", "没有可绘制的内容；先检查数据源")
    return cleaned


def _parse_time(text: str) -> datetime | None:
    if not _TIME_RE.match(text):
        return None
    try:
        if re.fullmatch(r"\d{4}", text):
            return datetime(int(text), 1, 1, tzinfo=UTC)
        if re.fullmatch(r"\d{4}-\d{2}", text):
            return datetime.strptime(text, "%Y-%m").replace(tzinfo=UTC)
        if "T" not in text and " " not in text:
            return datetime.combine(date.fromisoformat(text), time.min, tzinfo=UTC)
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    except ValueError:
        return None


def _validate_pairs(
    series: dict[str, Any],
    index: int,
    *,
    expected: int | None,
    time_axis: bool,
) -> list[list[Any]]:
    data = series.get("data")
    field = f"series[{index}].data"
    if not isinstance(data, list) or not data:
        raise ChartSpecError(field, "需要非空数组", "例如 [[8, 82], [10, 85]]")
    if len(data) > MAX_POINTS_PER_SERIES:
        raise ChartSpecError(
            field,
            f"单系列最多 {MAX_POINTS_PER_SERIES} 点（当前 {len(data)}）",
            "先聚合或抽样后再画",
        )
    if expected is not None and len(data) != expected:
        raise ChartSpecError(
            field,
            f"长度 {len(data)} 与类目/时间点数 {expected} 不一致",
            "补齐缺值，或删除多余项",
        )

    cleaned: list[list[Any]] = []
    previous: float | None = None
    for point, pair in enumerate(data):
        item_field = f"{field}[{point}]"
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ChartSpecError(item_field, "必须是 [x, y] 两项", "散点图 / 时间轴用 [x, y] 对")
        if time_axis:
            raw_x, raw_y = pair
            if isinstance(raw_x, bool) or not isinstance(raw_x, (str, int, float)):
                raise ChartSpecError(f"{item_field}[0]", "时间点必须是字符串或数字")
            if isinstance(raw_x, (int, float)):
                if isinstance(raw_x, float) and (math.isnan(raw_x) or math.isinf(raw_x)):
                    raise ChartSpecError(f"{item_field}[0]", "时间点不是有限数值")
                key: float = float(raw_x)
                x_value: Any = int(raw_x) if isinstance(raw_x, float) and raw_x.is_integer() else raw_x
            else:
                text = raw_x.strip()
                parsed = _parse_time(text)
                if parsed is None:
                    raise ChartSpecError(
                        f"{item_field}[0]",
                        "时间点无法解析",
                        "用 ISO 8601（如 2024-01-05）或 epoch 毫秒",
                    )
                key = parsed.timestamp()
                x_value = text
            y_value = _number(raw_y, f"{item_field}[1]")
            if y_value is None:
                raise ChartSpecError(
                    f"{item_field}[1]",
                    "时间轴不允许 null",
                    "补齐该时间点；需要断线请改用 category 轴",
                )
            if previous is not None and not key > previous:
                raise ChartSpecError(field, "时间点不是严格递增", "按时间升序排列，重复时间点先合并")
            previous = key
            cleaned.append([x_value, y_value])
        else:
            x_value = _number(pair[0], f"{item_field}[0]")
            y_value = _number(pair[1], f"{item_field}[1]")
            if x_value is None or y_value is None:
                raise ChartSpecError(item_field, "散点坐标不能为 null", "补齐坐标，或删除该点")
            cleaned.append([x_value, y_value])
    return cleaned


def _validate_slice_series(
    series: dict[str, Any],
    index: int,
    *,
    min_items: int,
    max_items: int = MAX_PIE_SLICES,
) -> list[dict[str, Any]]:
    data = series.get("data")
    field = f"series[{index}].data"
    if not isinstance(data, list) or not data:
        raise ChartSpecError(field, "需要非空数组", '例如 [{"name": "华东", "value": 99.2}]')
    if len(data) > max_items:
        raise ChartSpecError(
            field,
            f"最多 {max_items} 项（当前 {len(data)}）",
            "先合并成 Top N；技能不会自动合并为「其他」",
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
        if value < 0:
            raise ChartSpecError(
                f"{item_field}.value",
                "不能为负数",
                "占比 / 转化关系不接受负值；请改用柱状图",
            )
        slices.append({"name": name, "value": value})
    if len(slices) < min_items:
        raise ChartSpecError(
            field,
            f"至少需要 {min_items} 项（当前 {len(slices)}）",
            "补齐数据，或改用柱状图 / 折线图",
        )
    return slices


def _series_name(item: dict[str, Any], index: int, raw_count: int, title: str) -> str:
    return _text(item.get("name"), f"series[{index}].name", MAX_SERIES_NAME, required=raw_count > 1) or title


def _validate_series_keys(item: dict[str, Any], index: int, chart_type: str) -> None:
    allowed = NUMERIC_SERIES_KEYS if chart_type in {"line", "bar"} else PLAIN_SERIES_KEYS
    _check_keys(item, allowed, f"series[{index}]")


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

    # 先定类型，再按类型校验字段与数据形状；混用类型直接拒绝
    types: set[str] = set()
    for index, item in enumerate(raw_series):
        if not isinstance(item, dict):
            raise ChartSpecError(f"series[{index}]", "必须是对象")
        chart_type = item.get("type")
        if chart_type not in CHART_TYPES:
            raise ChartSpecError(
                f"series[{index}].type",
                f"不支持 {chart_type!r}",
                f"可用：{', '.join(sorted(CHART_TYPES))}；其他类型请用 matplotlib 出 PNG",
            )
        _validate_series_keys(item, index, chart_type)
        types.add(chart_type)
    # 兼容历史用法：bar + line 可以同图（柱线组合）；特殊图型必须单独成图
    if types <= {"line", "bar"}:
        kind = types.pop() if len(types) == 1 else "combo"
    elif len(types) == 1:
        kind = types.pop()
    else:
        raise ChartSpecError("series", "一张图只能有一种系列类型", "把不同类型的系列拆成多张图")

    spec: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "title": title,
        "subtitle": subtitle,
        "source": source,
        "kind": kind,
    }

    if kind == "pie":
        if raw.get("xAxis") is not None or raw.get("yAxis") is not None:
            raise ChartSpecError("xAxis", "饼图不使用坐标轴", "删除 xAxis / yAxis")
        if len(raw_series) != 1:
            raise ChartSpecError("series", "饼图只能单独成图", "把饼图和折线拆成两张图")
        item = raw_series[0]
        data = _validate_slice_series(item, 0, min_items=2)
        if all(slice_["value"] == 0 for slice_ in data):
            raise ChartSpecError("series[0].data", "全部为 0", "检查数据")
        spec["series"] = [{"type": "pie", "name": _series_name(item, 0, 1, title), "data": data}]
        spec["points"] = len(data)
        return spec

    if kind == "funnel":
        if raw.get("xAxis") is not None or raw.get("yAxis") is not None:
            raise ChartSpecError("xAxis", "漏斗图不使用坐标轴", "删除 xAxis / yAxis")
        if len(raw_series) != 1:
            raise ChartSpecError("series", "漏斗图只接受 1 条系列", "保留 1 条，或改用柱状图做对比")
        item = raw_series[0]
        data = _validate_slice_series(item, 0, min_items=2)
        if all(slice_["value"] == 0 for slice_ in data):
            raise ChartSpecError("series[0].data", "全部为 0", "检查数据")
        spec["series"] = [{"type": "funnel", "name": _series_name(item, 0, 1, title), "data": data}]
        spec["points"] = len(data)
        return spec

    if kind == "gauge":
        if raw.get("xAxis") is not None or raw.get("yAxis") is not None:
            raise ChartSpecError("xAxis", "仪表盘不使用坐标轴", "删除 xAxis / yAxis")
        if len(raw_series) != 1:
            raise ChartSpecError("series", "仪表盘只接受 1 条系列", "保留 1 条")
        item = raw_series[0]
        data = _validate_slice_series(item, 0, min_items=1, max_items=1)
        value = data[0]["value"]
        if not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise ChartSpecError(
                "series[0].data[0].value",
                "仪表盘的值必须在 0-100",
                "改用柱状图 / 折线图；仪表盘只表示百分比",
            )
        spec["series"] = [{"type": "gauge", "name": _series_name(item, 0, 1, title), "data": data}]
        spec["points"] = 1
        return spec

    if kind == "radar":
        y_raw = raw.get("yAxis")
        if y_raw is not None:
            raise ChartSpecError("yAxis", "雷达图不使用 yAxis", "删除 yAxis")
        if len(raw_series) > MAX_RADAR_SERIES:
            raise ChartSpecError(
                "series",
                f"雷达图最多 {MAX_RADAR_SERIES} 条系列（当前 {len(raw_series)}）",
                "减少对比对象，或拆成多张图",
            )
        x_axis = _validate_axis(raw.get("xAxis"), "xAxis")
        if x_axis["type"] != "category":
            raise ChartSpecError("xAxis.type", "雷达图的维度必须用 category 轴", "改成 category 并给 data")
        indicators = x_axis.get("data") or []
        if len(indicators) < 3:
            raise ChartSpecError("xAxis.data", "雷达图至少需要 3 个维度", "补齐维度；二维数据请用折线图")

        series_list: list[dict[str, Any]] = []
        total = 0
        for index, item in enumerate(raw_series):
            name = _series_name(item, index, len(raw_series), title)
            data = _validate_numeric_series(item, index, len(indicators))
            if any(value is None for value in data):
                raise ChartSpecError(
                    f"series[{index}].data",
                    "雷达图不允许 null 维度",
                    "补齐该维度；或改用折线 / 柱状图",
                )
            total += len(data)
            series_list.append({"type": "radar", "name": name, "data": data})
        if total > MAX_POINTS_TOTAL:
            raise ChartSpecError("series", f"全部系列合计最多 {MAX_POINTS_TOTAL} 点", "减少维度或系列")
        spec["xAxis"] = {"type": "category", "data": indicators}
        spec["series"] = series_list
        spec["points"] = total
        return spec

    # ---------------- 直角坐标系：line / bar / scatter / combo ----------------
    x_raw = raw.get("xAxis")
    if x_raw is None:
        raise ChartSpecError(
            "xAxis",
            f"{kind} 图需要 xAxis",
            '例如 {"type": "category", "data": ["1月", ...]}',
        )
    x_axis = _validate_axis(x_raw, "xAxis")
    y_axis = _validate_axis(raw.get("yAxis") or {"type": "value"}, "yAxis", default_type="value")

    if kind == "scatter":
        if x_axis["type"] != "value" or y_axis["type"] != "value":
            raise ChartSpecError(
                "xAxis.type",
                "散点图需要 value/value 两个数值轴",
                "xAxis / yAxis 都写 type=value，数据用 [[x, y], ...]",
            )
        series_list = []
        total = 0
        for index, item in enumerate(raw_series):
            data = _validate_pairs(item, index, expected=None, time_axis=False)
            total += len(data)
            if total > MAX_POINTS_TOTAL:
                raise ChartSpecError("series", f"全部系列合计最多 {MAX_POINTS_TOTAL} 点", "先聚合或抽样")
            series_list.append(
                {"type": "scatter", "name": _series_name(item, index, len(raw_series), title), "data": data}
            )
        spec["xAxis"] = x_axis
        spec["yAxis"] = y_axis
        spec["series"] = series_list
        spec["points"] = total
        return spec

    if x_axis["type"] == "time":
        if kind != "line":
            raise ChartSpecError("xAxis.type", "time 轴只能用于纯折线图", "改用 category 轴，或把系列统一成 line")
        if y_axis["type"] != "value":
            raise ChartSpecError("yAxis.type", "时间轴折线需要 value y 轴")
        series_list = []
        total = 0
        for index, item in enumerate(raw_series):
            data = _validate_pairs(item, index, expected=None, time_axis=True)
            total += len(data)
            if total > MAX_POINTS_TOTAL:
                raise ChartSpecError("series", f"全部系列合计最多 {MAX_POINTS_TOTAL} 点", "先降采样")
            series_list.append(_line_series(item, index, len(raw_series), title, data))
        spec["xAxis"] = x_axis
        spec["yAxis"] = y_axis
        spec["series"] = series_list
        spec["points"] = total
        return spec

    # 横向条形：x=value，y=category；竖向：x=category，y=value
    horizontal = x_axis["type"] == "value" and y_axis["type"] == "category"
    if not horizontal and (x_axis["type"] != "category" or y_axis["type"] != "value"):
        raise ChartSpecError(
            "xAxis.type",
            "轴组合不支持",
            "竖向图用 x=category / y=value；横向条形用 x=value / y=category；时间轴用 x=time",
        )
    if horizontal:
        if kind == "combo":
            raise ChartSpecError("xAxis.type", "横向组合只支持纯柱状图", "折线图请用 category x 轴")
        if kind != "bar":
            raise ChartSpecError("xAxis.type", "横向组合只支持柱状图", "折线图请用 category x 轴")
        categories = y_axis.get("data") or []
        if not categories:
            raise ChartSpecError("yAxis.data", "横向条形需要类目", "给 yAxis 提供 data")
        expected = len(categories)
    else:
        categories = x_axis.get("data") or []
        if not categories:
            raise ChartSpecError("xAxis.data", "类目轴需要 data", "给 xAxis 提供类目数组")
        expected = len(categories)

    series_list = []
    total = 0
    for index, item in enumerate(raw_series):
        data = _validate_numeric_series(item, index, expected)
        total += len(data)
        if total > MAX_POINTS_TOTAL:
            raise ChartSpecError(
                "series",
                f"全部系列合计最多 {MAX_POINTS_TOTAL} 点（当前 {total}）",
                "先聚合再画，或拆成多张图",
            )
        series_type = item["type"]
        if series_type == "line":
            entry = _line_series(item, index, len(raw_series), title, data)
        else:
            if item.get("area") is not None or item.get("smooth") is not None:
                raise ChartSpecError(
                    f"series[{index}]",
                    "柱状图不支持 area / smooth",
                    "删除该字段；需要平滑曲线请改用折线图",
                )
            name = _series_name(item, index, len(raw_series), title)
            stack = item.get("stack")
            if stack is not None:
                if not isinstance(stack, str):
                    raise ChartSpecError(f"series[{index}].stack", "必须是字符串")
                entry = {
                    "type": "bar",
                    "name": name,
                    "data": data,
                    "stack": _text(stack, f"series[{index}].stack", 20),
                }
            else:
                entry = {"type": "bar", "name": name, "data": data}
        series_list.append(entry)

    spec["xAxis"] = x_axis
    spec["yAxis"] = y_axis
    spec["series"] = series_list
    spec["points"] = total
    return spec


def _line_series(
    item: dict[str, Any],
    index: int,
    raw_count: int,
    title: str,
    data: list[Any],
) -> dict[str, Any]:
    name = _series_name(item, index, raw_count, title)
    entry: dict[str, Any] = {"type": "line", "name": name, "data": data}
    for key in ("area", "smooth"):
        if item.get(key) is not None:
            if not isinstance(item[key], bool):
                raise ChartSpecError(f"series[{index}].{key}", "必须是布尔值", "改成 true / false")
            entry[key] = item[key]
    if item.get("stack") is not None:
        entry["stack"] = _text(item["stack"], f"series[{index}].stack", 20)
    return entry


def _legend() -> dict[str, Any]:
    return {
        "top": 44,
        "left": 0,
        "textStyle": {"color": MUTED, "fontSize": 11},
        "itemWidth": 8,
        "itemHeight": 8,
    }


def _value_axis(axis: dict[str, Any], *, horizontal: bool = False, scatter: bool = False) -> dict[str, Any]:
    name = axis.get("name") or ""
    option: dict[str, Any] = {
        "type": "value",
        "name": name,
        "nameLocation": "middle",
        "nameGap": 28 if horizontal or scatter else 48,
        "nameTextStyle": {"color": MUTED, "fontSize": 11},
        "axisLine": {"show": horizontal or scatter, "lineStyle": {"color": GRID}},
        "axisTick": {"show": False},
        "axisLabel": {"color": MUTED, "fontSize": 11},
        "splitLine": {"lineStyle": {"color": GRID, "type": "dashed"}},
    }
    if not horizontal and not scatter:
        option["nameRotate"] = 90
    return option


def _category_axis(axis: dict[str, Any], *, inverse: bool = False, boundary_gap: bool = False) -> dict[str, Any]:
    labels = axis.get("data") or []
    option: dict[str, Any] = {
        "type": "category",
        "name": axis.get("name") or "",
        "nameLocation": "middle",
        "nameGap": 28,
        "nameTextStyle": {"color": MUTED, "fontSize": 11},
        "data": labels,
        "boundaryGap": boundary_gap,
        "axisLine": {"lineStyle": {"color": GRID}},
        "axisTick": {"show": False},
        "axisLabel": {"color": MUTED, "fontSize": 11, "hideOverlap": True},
        "splitLine": {"show": False},
    }
    if inverse:
        option["inverse"] = True
    if not inverse and len(labels) > 6 and max((len(str(item)) for item in labels), default=0) > 4:
        option["axisLabel"]["rotate"] = 30
    return option


def _time_axis(axis: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "time",
        "name": axis.get("name") or "",
        "nameLocation": "middle",
        "nameGap": 28,
        "nameTextStyle": {"color": MUTED, "fontSize": 11},
        "axisLine": {"lineStyle": {"color": GRID}},
        "axisTick": {"show": False},
        "axisLabel": {"color": MUTED, "fontSize": 11, "hideOverlap": True},
        "splitLine": {"show": False},
        "boundaryGap": False,
    }


def _base_option(spec: dict[str, Any], *, trigger: str) -> dict[str, Any]:
    return {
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
        "tooltip": {
            "trigger": trigger,
            "confine": True,
            "backgroundColor": PANEL,
            "borderColor": BORDER,
            "borderWidth": 1,
            "textStyle": {"color": TEXT, "fontSize": 12},
            "axisPointer": {"type": "line", "lineStyle": {"color": BORDER}},
        },
        "aria": {"enabled": True, "description": f"{spec['title']}。数据来源：{spec['source']}"},
    }


def _pie_option(spec: dict[str, Any]) -> dict[str, Any]:
    pie = spec["series"][0]
    option = _base_option(spec, trigger="item")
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


def _funnel_option(spec: dict[str, Any]) -> dict[str, Any]:
    funnel = spec["series"][0]
    option = _base_option(spec, trigger="item")
    option["series"] = [
        {
            "type": "funnel",
            "name": funnel["name"],
            "left": "8%",
            "width": "62%",
            "top": 74 if spec["title"] else 32,
            "bottom": 24,
            "sort": "none",
            "gap": 2,
            "itemStyle": {"borderColor": PANEL, "borderWidth": 2},
            "label": {
                "show": True,
                "position": "right",
                "formatter": "{b} {c}",
                "color": TEXT,
                "fontSize": 11,
            },
            "labelLine": {"show": True, "length": 12, "lineStyle": {"color": BORDER}},
            "data": funnel["data"],
        }
    ]
    return option


def _gauge_option(spec: dict[str, Any]) -> dict[str, Any]:
    gauge = spec["series"][0]
    option = _base_option(spec, trigger="item")
    option["series"] = [
        {
            "type": "gauge",
            "name": gauge["name"],
            "center": ["50%", "58%"],
            "radius": "72%",
            "startAngle": 210,
            "endAngle": -30,
            "min": 0,
            "max": 100,
            "splitNumber": 5,
            "progress": {
                "show": True,
                "width": 12,
                "roundCap": True,
                "itemStyle": {"color": PALETTE[0]},
            },
            "axisLine": {"lineStyle": {"width": 12, "color": [[1, GRID]]}},
            "axisTick": {"show": False},
            "splitLine": {"show": False},
            "axisLabel": {"distance": 16, "color": MUTED, "fontSize": 10},
            "pointer": {"width": 5, "length": "58%", "itemStyle": {"color": PALETTE[0]}},
            "anchor": {
                "show": True,
                "size": 12,
                "itemStyle": {"color": PANEL, "borderColor": PALETTE[0], "borderWidth": 2},
            },
            "title": {"show": True, "offsetCenter": [0, "32%"], "color": MUTED, "fontSize": 11},
            "detail": {
                "valueAnimation": True,
                "offsetCenter": [0, "64%"],
                "fontSize": 24,
                "fontWeight": 600,
                "color": TEXT,
                "formatter": "{value}%",
            },
            "data": gauge["data"],
        }
    ]
    return option


def _nice_max(value: float | int) -> float | int:
    """给雷达维度一个可读的上界；全 0 时用 1，避免 ECharts 半径为 0。"""
    if value <= 0:
        return 1
    exponent = math.floor(math.log10(value))
    step = 10**exponent
    for multiplier in (1, 2, 5, 10):
        candidate = step * multiplier
        if value <= candidate:
            return int(candidate) if float(candidate).is_integer() else candidate
    return int(step * 10)


def _radar_option(spec: dict[str, Any]) -> dict[str, Any]:
    indicators = [str(item) for item in spec["xAxis"]["data"]]
    series = spec["series"]
    maxima: list[float | int] = []
    for index in range(len(indicators)):
        largest = max((float(item["data"][index]) for item in series), default=0.0)
        maxima.append(_nice_max(largest))
    option = _base_option(spec, trigger="item")
    option["radar"] = {
        "center": ["50%", "56%"],
        "radius": "64%" if len(series) > 1 else "68%",
        "splitNumber": 5,
        "axisName": {"color": MUTED, "fontSize": 11},
        "axisLine": {"lineStyle": {"color": BORDER}},
        "splitLine": {"lineStyle": {"color": GRID}},
        "splitArea": {"show": False},
        "indicator": [
            {"name": name, "max": maximum} for name, maximum in zip(indicators, maxima, strict=True)
        ],
    }
    option["series"] = [
        {
            "type": "radar",
            "name": item["name"],
            "symbolSize": 4,
            "lineStyle": {"width": 2},
            "areaStyle": {"opacity": 0.12},
            "data": [{"name": item["name"], "value": item["data"]}],
        }
        for item in series
    ]
    if len(series) > 1:
        option["legend"] = {
            "bottom": 0,
            "left": "center",
            "icon": "roundRect",
            "itemWidth": 8,
            "itemHeight": 8,
            "itemGap": 16,
            "textStyle": {"color": MUTED, "fontSize": 11},
        }
    return option


def _cartesian_option(spec: dict[str, Any]) -> dict[str, Any]:
    kind = spec["kind"]
    series = spec["series"]
    x_axis = spec["xAxis"]
    y_axis = spec["yAxis"]
    horizontal = x_axis["type"] == "value" and y_axis["type"] == "category"
    is_scatter = kind == "scatter"
    has_bar = any(item["type"] == "bar" for item in series)
    has_legend = len(series) > 1

    option = _base_option(spec, trigger="item" if is_scatter else "axis")
    option["grid"] = {
        "left": 6,
        "right": 24 if horizontal else 14,
        "top": 74 if has_legend else 56,
        "bottom": 46,
        "containLabel": True,
    }
    if has_legend:
        option["legend"] = _legend()

    if horizontal:
        option["xAxis"] = _value_axis(x_axis, horizontal=True)
        option["yAxis"] = _category_axis(y_axis, inverse=True, boundary_gap=True)
    elif x_axis["type"] == "time":
        option["xAxis"] = _time_axis(x_axis)
        option["yAxis"] = _value_axis(y_axis)
    elif is_scatter:
        option["xAxis"] = _value_axis(x_axis, scatter=True)
        option["yAxis"] = _value_axis(y_axis, scatter=True)
    else:
        option["xAxis"] = _category_axis(x_axis, boundary_gap=has_bar)
        option["yAxis"] = _value_axis(y_axis)

    rendered: list[dict[str, Any]] = []
    for series_item in series:
        entry: dict[str, Any] = {
            "type": series_item["type"],
            "name": series_item["name"],
            "data": series_item["data"],
        }
        if series_item["type"] == "line":
            entry["showSymbol"] = len(series_item["data"]) <= 40
            entry["symbolSize"] = 5
            entry["lineStyle"] = {"width": 2}
            entry["smooth"] = series_item.get("smooth", False)
            entry["connectNulls"] = False
            if series_item.get("area") or series_item.get("stack"):
                entry["areaStyle"] = {"opacity": 0.18}
            if series_item.get("stack"):
                entry["stack"] = series_item["stack"]
        elif series_item["type"] == "bar":
            entry["barMaxWidth"] = 18 if horizontal else 28
            entry["itemStyle"] = {
                "borderRadius": [0, 3, 3, 0] if horizontal else [3, 3, 0, 0],
            }
            if series_item.get("stack"):
                entry["stack"] = series_item["stack"]
            negatives = any(
                isinstance(value, (int, float)) and value < 0
                for value in series_item["data"]
                if value is not None
            )
            if len(series) == 1 and not negatives:
                entry["label"] = {
                    "show": True,
                    "position": "right" if horizontal else "top",
                    "formatter": "{c}",
                    "color": MUTED,
                    "fontSize": 10,
                }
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


def build_option(spec: dict[str, Any]) -> dict[str, Any]:
    """把归一化后的 spec 补成前端可直接 setOption 的完整 option。"""
    kind = spec["kind"]
    if kind == "pie":
        return _pie_option(spec)
    if kind == "funnel":
        return _funnel_option(spec)
    if kind == "gauge":
        return _gauge_option(spec)
    if kind == "radar":
        return _radar_option(spec)
    return _cartesian_option(spec)


def load_chart(path: Path) -> tuple[dict[str, Any], ChartMeta]:
    """读取沙箱写出的 spec，校验并返回最终 option 与元信息。"""
    raw_bytes = path.read_bytes()
    if len(raw_bytes) > MAX_BYTES:
        raise ChartSpecError(
            "(file)",
            f"超过 {MAX_BYTES // 1024} KB（当前 {len(raw_bytes) // 1024} KB）",
            "减少点数或系列",
        )
    try:
        raw = json.loads(raw_bytes.decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ChartSpecError(
            "(file)", f"不是合法 JSON：{exc}", "检查 json.dump 的写法与编码 utf-8"
        ) from exc

    spec = validate_spec(raw)
    option = build_option(spec)
    payload = json.dumps(option, ensure_ascii=False).encode("utf-8")
    if len(payload) > MAX_BYTES:
        raise ChartSpecError("(option)", f"生成的 option 超过 {MAX_BYTES // 1024} KB", "减少点数")
    path.write_bytes(payload)
    return option, ChartMeta(title=spec["title"], points=spec["points"], kind="chart")
