#!/usr/bin/env python3
"""ai-to-echarts 宿主编译器：把图表请求编译成 sandbox-agent 的受限 ``.chart.json``。

上游 skill 的职责是"把已经算好的数据翻译成图"，本文件把这一步落成确定性代码：

    request.json  →  校验/选型/排版决策  →  /sandbox/out/<name>.chart.json

刻意不做的事：
- 不聚合、不排序、不补 0、不四舍五入——图上的值必须逐字等于输入；
- 不直接产出完整 ECharts option——主题、安全白名单、dataZoom 由宿主
  （``sandbox_agent.charts``）统一注入，技能只交付"受限 spec"；
- 不依赖任何第三方库，容器里直接 ``python chart.py`` 就能跑。

入口约定：``main()`` 可被 ``runpy`` 调用，也可命令行执行；
返回值 0=成功，1=拒绝（拒绝时只打印三段式原因，不写半成品文件）。
"""

from __future__ import annotations

import argparse
import json
import math
import re
from dataclasses import dataclass, field
from itertools import pairwise
from pathlib import Path
from typing import Any

CONTRACT_VERSION = "1"
DEFAULT_OUT = "/sandbox/out"

MAX_CATEGORIES = 50
MAX_SERIES = 8
MAX_RADAR_SERIES = 6
MAX_POINTS_PER_SERIES = 500
MAX_POINTS_TOTAL = 2000
MAX_PIE_SLICES = 30
MAX_TITLE = 80
MAX_SUBTITLE = 80
MAX_SOURCE = 120
MAX_SERIES_NAME = 40
MAX_UNIT = 20
MAX_BYTES = 256 * 1024

# 宿主只支持这些交互图。其余类型明确拒绝，不静默降级。
# combo 是宿主扩展（柱+线混合），用于接入时延这类固定报告；普通图表优先单一类型。
CHART_TYPES = {
    "bar",
    "stackedBar",
    "line",
    "pie",
    "donut",
    "scatter",
    "radar",
    "funnel",
    "gauge",
    "combo",
}
COMBO_SERIES_TYPES = {"bar", "line"}
CARTESIAN_TYPES = {"bar", "stackedBar", "line", "scatter"}
SLICE_TYPES = {"pie", "donut", "funnel", "gauge"}

# 与 charts/spec.py 保持一致：出现即拒绝，避免把图表变成外部请求入口。
FORBIDDEN_PREFIXES = ("image://", "path://", "http://", "https://", "javascript:", "data:")
PII_PATTERNS = (
    re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),  # 身份证
    re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),  # 手机号
)

_NULL_LIKE = {"", "-", "--", "n/a", "na", "null", "none", "nan", "infinity", "+infinity", "-infinity"}
_TIME_PATTERNS = (
    re.compile(r"^\d{4}$"),
    re.compile(r"^\d{4}[-/.]\d{1,2}$"),
    re.compile(r"^\d{4}[-/.]\d{1,2}[-/.]\d{1,2}$"),
    re.compile(r"^\d{4}年(\d{1,2}月)?$"),
    re.compile(r"^\d{1,2}月$"),
    re.compile(r"^(\d{4})?Q[1-4]$", re.I),
    re.compile(r"^第?[1-4一二三四]季度$"),
    re.compile(r"^第?\d{1,2}周$"),
    re.compile(r"^\d{1,2}/\d{1,2}$"),
)
_TIME_FIELD = re.compile(r"^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d{1,6}))?)?(Z|[+-]\d{2}:?\d{2})?$")

_ALIASES = {
    "bar": "bar",
    "bar chart": "bar",
    "柱状图": "bar",
    "柱形图": "bar",
    "条形图": "bar",
    "stackedbar": "stackedBar",
    "stacked bar": "stackedBar",
    "堆叠柱": "stackedBar",
    "堆叠柱状图": "stackedBar",
    "line": "line",
    "line chart": "line",
    "折线图": "line",
    "曲线图": "line",
    "pie": "pie",
    "pie chart": "pie",
    "饼图": "pie",
    "donut": "donut",
    "donut chart": "donut",
    "环形图": "donut",
    "圆环图": "donut",
    "scatter": "scatter",
    "散点图": "scatter",
    "radar": "radar",
    "雷达图": "radar",
    "funnel": "funnel",
    "漏斗图": "funnel",
    "gauge": "gauge",
    "仪表盘": "gauge",
    "仪表图": "gauge",
    "combo": "combo",
    "柱线组合": "combo",
    "组合图": "combo",
}


class CompileError(Exception):
    """带定位与修复建议的拒绝。"""

    def __init__(self, message: str, reason: str, fix: str) -> None:
        super().__init__(message)
        self.message = message
        self.reason = reason
        self.fix = fix

    def as_text(self) -> str:
        return f"无法生成图表：{self.message}\n原因：{self.reason}\n上游需要：{self.fix}"


@dataclass
class Request:
    title: str
    subtitle: str
    source: str
    unit: str
    chart_type: str
    chart_type_source: str
    categories: list[str] = field(default_factory=list)
    time: list[str | int | float] = field(default_factory=list)
    series: list[dict[str, Any]] = field(default_factory=list)
    horizontal: bool | None = None
    area: bool = False
    axis_names: dict[str, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    repairs: list[str] = field(default_factory=list)
    horizontal_effective: bool = False

    @property
    def points(self) -> int:
        return sum(len(item["data"]) for item in self.series)


# --------------------------------------------------------------------------- 基础校验


def _fail(message: str, reason: str, fix: str) -> CompileError:
    return CompileError(message, reason, fix)


def _check_top_keys(raw: dict[str, Any]) -> None:
    allowed = {
        "contractVersion",
        "title",
        "subtitle",
        "source",
        "categories",
        "time",
        "series",
        "chartType",
        "unit",
        "horizontal",
        "area",
        "axisNames",
    }
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise _fail(
            f"请求里出现未知字段 {unknown[0]!r}",
            "契约外的字段会被静默忽略，看起来成功、实际没生效",
            f"删除该字段；可用字段：{', '.join(sorted(allowed))}",
        )


def _text(value: Any, field_name: str, limit: int, *, required: bool = False) -> str:
    if value is None:
        if required:
            raise _fail(f"{field_name} 缺失", "该字段是宿主生成图表所必需的", "补上非空字符串")
        return ""
    if not isinstance(value, str):
        raise _fail(
            f"{field_name} 必须是字符串，实际是 {type(value).__name__}",
            "类型不符会让下游静默丢弃该字段",
            "改成字符串",
        )
    text = value.strip()
    if required and not text:
        raise _fail(f"{field_name} 不能为空", "该字段是宿主生成图表所必需的", "补上非空字符串")
    if len(text) > limit:
        raise _fail(
            f"{field_name} 超过 {limit} 字符（当前 {len(text)}）",
            "标题 / 名称过长会挤压绘图区",
            "精简后再试",
        )
    lowered = text.lower()
    for prefix in FORBIDDEN_PREFIXES:
        if prefix in lowered:
            raise _fail(
                f"{field_name} 包含不允许的内容 {prefix}",
                "图表会原样进入浏览器，外部资源与脚本前缀是注入入口",
                "删除 URL / data: / javascript: 等内容",
            )
    for pattern in PII_PATTERNS:
        if pattern.search(text):
            raise _fail(
                f"{field_name} 疑似包含个人身份信息",
                "图表只放聚合结果，明细会原样发到浏览器",
                "先在 pandas 里脱敏或汇总",
            )
    return text


def _normalize_chart_type(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _fail("chartType 必须是字符串", "类型不符会导致选型歧义", "用合法枚举值或省略该字段")
    text = value.strip()
    if not text:
        return None
    key = text.casefold()
    canonical = _ALIASES.get(key)
    if canonical is None:
        raise _fail(
            f"chartType={text!r} 不受支持",
            "技能不做模糊推断，未知类型不会自动降级",
            f"改用：{', '.join(sorted(CHART_TYPES))}，或省略让技能在 bar / line 之间自动选型",
        )
    return canonical


def _repair_number(value: Any, field_name: str, repairs: list[str]) -> float | int | None:
    """无损修复：字符串数字、千分位、缺失标记；布尔与对象一律拒绝。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise _fail(
            f"{field_name} 是布尔值",
            "true/false 不是数值，补 0/1 会凭空造数据",
            "改成数值；缺失请用 null",
        )
    if isinstance(value, (int, float)):
        number = value
    elif isinstance(value, str):
        text = value.strip()
        if text.casefold() in _NULL_LIKE:
            repairs.append(f"{field_name} 的 {value!r} 视为 null")
            return None
        text = text.replace(",", "").replace("，", "")
        try:
            number = float(text)
        except ValueError as exc:
            raise _fail(
                f"{field_name} 不是数值：{value!r}",
                "数值列里混入了单位或说明文字，技能不能替你拆",
                "只传数值；单位放 unit 字段",
            ) from exc
        repairs.append(f"{field_name} 的字符串 {value!r} 转为数值")
    else:
        raise _fail(
            f"{field_name} 必须是数值或 null，实际是 {type(value).__name__}",
            "对象 / 数组无法确定对应哪个类目",
            "改成数值;缺失用 null",
        )

    if isinstance(number, float) and (math.isnan(number) or math.isinf(number)):
        repairs.append(f"{field_name} 的 NaN/Infinity 视为 null")
        return None
    if isinstance(number, float) and number.is_integer():
        return int(number)
    return number


def _number(value: Any, field_name: str, repairs: list[str]) -> float | int:
    number = _repair_number(value, field_name, repairs)
    if number is None:
        raise _fail(
            f"{field_name} 不能为 null",
            "该图型要求每个位置都有确定数值",
            "补齐数值；无法补齐时改用允许 null 的折线 / 柱状图",
        )
    return number


def _normalize_categories(raw: Any, repairs: list[str]) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise _fail(
            "categories 缺失或为空",
            "类目轴图表至少需要一个类目",
            "提供非空字符串数组",
        )
    if len(raw) > MAX_CATEGORIES:
        raise _fail(
            f"categories 有 {len(raw)} 项，超过上限 {MAX_CATEGORIES}",
            "这通常说明上游还没聚合，画出来是明细墙而不是图",
            "先聚合 / 取 TopN 到 50 项以内；不规则时间请用 time 数组",
        )
    result: list[str] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            raise _fail(
                f"categories[{index}] 必须是字符串，实际是 {type(item).__name__}",
                "类目名会原样作为轴标签",
                "改成字符串",
            )
        text = _text(item, f"categories[{index}]", MAX_SERIES_NAME, required=True)
        if text in seen:
            raise _fail(
                f"categories 出现重复项 {text!r}",
                "同一类目画两根柱子会被误读为两组数据",
                "先合并或改名；重复通常意味着数据尚未聚合",
            )
        seen.add(text)
        result.append(text)
    return result


def _normalize_time(raw: Any, repairs: list[str]) -> list[str | int | float]:
    if not isinstance(raw, list) or not raw:
        raise _fail(
            "time 缺失或为空",
            "时间轴折线需要至少一个时间点",
            "提供 ISO 8601 字符串或 epoch 毫秒数组",
        )
    if len(raw) > MAX_POINTS_PER_SERIES:
        raise _fail(
            f"time 有 {len(raw)} 个点，超过上限 {MAX_POINTS_PER_SERIES}",
            "交互图点数过多会卡顿，也不利于阅读",
            "先降采样或按时间聚合",
        )
    result: list[str | int | float] = []
    previous: float | None = None
    for index, item in enumerate(raw):
        if isinstance(item, bool) or not isinstance(item, (str, int, float)):
            raise _fail(
                f"time[{index}] 必须是字符串或数字，实际是 {type(item).__name__}",
                "时间点类型不一致无法比较先后",
                "统一用 ISO 8601 字符串或 epoch 毫秒",
            )
        if isinstance(item, (int, float)):
            if isinstance(item, float) and (math.isnan(item) or math.isinf(item)):
                raise _fail(f"time[{index}] 不是有限数值", "时间点无效", "改成合法时间")
            key = float(item)
            value: str | int | float = int(item) if isinstance(item, float) and item.is_integer() else item
        else:
            text = item.strip()
            if not text:
                raise _fail(f"time[{index}] 为空", "时间点不能缺失", "补齐时间或删除该位置")
            parsed = _parse_time(text)
            if parsed is None:
                raise _fail(
                    f"time[{index}] 无法解析：{text!r}",
                    "技能不按模糊格式猜时间",
                    "用 ISO 8601（如 2024-01-05）或 epoch 毫秒",
                )
            key = parsed.timestamp()
            value = text
        if previous is not None and not key > previous:
            raise _fail(
                f"time 在第 {index} 项不是严格递增",
                "时间轴必须由上游排好序；技能不排序、不合并重复时间",
                "按时间升序排列，重复时间点先合并或拆分",
            )
        previous = key
        result.append(value)
    return result


def _parse_time(text: str) -> Any | None:
    """返回可比较的 datetime；只认 ISO 日期 / 日期时间，不做模糊推断。"""
    from datetime import date, datetime, time

    if _TIME_FIELD.match(text):
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}", text):
        try:
            return datetime(int(text), 1, 1)
        except ValueError:
            return None
    if re.fullmatch(r"\d{4}-\d{2}", text):
        try:
            return datetime.strptime(text, "%Y-%m")
        except ValueError:
            return None
    try:
        return datetime.combine(date.fromisoformat(text), time.min)
    except ValueError:
        return None


def _normalize_series(raw: Any, repairs: list[str]) -> list[dict[str, Any]]:
    if not isinstance(raw, list) or not raw:
        raise _fail("series 缺失或为空", "至少需要一条系列", "提供 1-8 条 {name, data}")
    if len(raw) > MAX_SERIES:
        raise _fail(
            f"series 有 {len(raw)} 条，超过上限 {MAX_SERIES}",
            "主题只有 8 种颜色，第 9 条会与第 1 条撞色",
            "合并系列，或拆成多张图",
        )
    result: list[dict[str, Any]] = []
    names: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, dict):
            raise _fail(f"series[{index}] 必须是对象", "系列定义类型不符", "改成 {name, data}")
        unknown = sorted(set(item) - {"name", "data", "type", "smooth"})
        if unknown:
            raise _fail(
                f"series[{index}] 出现未知字段 {unknown[0]!r}",
                "系列级字段同样受白名单约束，避免传了却没生效",
                "只保留 name / data；combo 可再加 type / smooth",
            )
        series_type = item.get("type")
        if series_type is not None and series_type not in COMBO_SERIES_TYPES:
            raise _fail(
                f"series[{index}].type={series_type!r} 不受支持",
                "combo 的每条系列只能是 bar 或 line",
                "改成 bar / line；普通图型请删除 type",
            )
        smooth = item.get("smooth")
        if smooth is not None and not isinstance(smooth, bool):
            raise _fail(f"series[{index}].smooth 必须是布尔值", "字符串不会生效", "改成 true / false")
        name = _text(item.get("name"), f"series[{index}].name", MAX_SERIES_NAME, required=True)
        if name in names:
            raise _fail(
                f"系列名重复：{name!r}",
                "图例无法区分同名系列",
                "给每条系列起唯一名字",
            )
        names.add(name)
        data = item.get("data")
        if not isinstance(data, list) or not data:
            raise _fail(
                f"series[{index}].data 缺失或为空",
                "系列没有数据无法成图",
                "提供非空数组",
            )
        if len(data) > MAX_POINTS_PER_SERIES:
            raise _fail(
                f"series[{index}] 有 {len(data)} 个点，超过单系列上限 {MAX_POINTS_PER_SERIES}",
                "点数过多不适合交互图阅读",
                "先聚合或降采样",
            )
        entry: dict[str, Any] = {"name": name, "data": data}
        if series_type is not None:
            entry["type"] = series_type
        if smooth is not None:
            entry["smooth"] = smooth
        result.append(entry)
    return result


def _assert_lengths(categories: list[str], series: list[dict[str, Any]], field_prefix: str = "series") -> None:
    expected = len(categories)
    for index, item in enumerate(series):
        actual = len(item["data"])
        if actual != expected:
            if actual < expected:
                fix = f"补齐 {expected - actual} 个值（缺失用 null）"
            else:
                fix = f"删除多余的 {actual - expected} 个值"
            raise _fail(
                f"{field_prefix}[{index}].data 有 {actual} 个值，类目有 {expected} 项",
                "类目与系列必须一一对应，缺值不能被推断",
                fix,
            )


def _assert_total_points(series: list[dict[str, Any]]) -> None:
    total = sum(len(item["data"]) for item in series)
    if total > MAX_POINTS_TOTAL:
        raise _fail(
            f"全部系列合计 {total} 点，超过上限 {MAX_POINTS_TOTAL}",
            "交互图承载不了这么多点",
            "先聚合，或拆成多张图",
        )


def _all_null(series: list[dict[str, Any]]) -> bool:
    return all(value is None for item in series for value in item["data"])


def _repair_series_values(series: list[dict[str, Any]], repairs: list[str]) -> None:
    """把所有系列的数据就地修成 number / null；不做任何缩放或取整。"""
    for index, item in enumerate(series):
        item["data"] = [
            _repair_number(value, f"series[{index}].data[{point}]", repairs)
            for point, value in enumerate(item["data"])
        ]


# --------------------------------------------------------------------------- 类型专属校验


def _validate_cartesian(request: Request) -> None:
    kind = request.chart_type
    _repair_series_values(request.series, request.repairs)
    if request.time:
        if kind != "line":
            raise _fail(
                f"time 只能用于 line，当前 chartType={kind}",
                "真实时间轴只有折线能正确表达",
                "改用 line，或删除 time 后提供 categories",
            )
        if request.categories:
            raise _fail("time 与 categories 不能同时出现", "两种 x 轴形状互斥", "只保留 time")
        _assert_lengths(request.time, request.series)  # type: ignore[arg-type]
        for index, item in enumerate(request.series):
            for point, value in enumerate(item["data"]):
                if value is None:
                    raise _fail(
                        f"series[{index}].data[{point}] 为 null",
                        "时间轴上的 null 会让 ECharts 丢弃整条线，而不是断线",
                        "补齐该时间点；或改用 categories 模式保留断线",
                    )
        request.series = [
            {
                "name": item["name"],
                "data": [[request.time[i], value] for i, value in enumerate(item["data"])],
                **({"smooth": item["smooth"]} if item.get("smooth") is not None else {}),
            }
            for item in request.series
        ]
        _assert_total_points(request.series)
        return

    if not request.categories:
        raise _fail("categories 缺失", "类目轴图表需要类目", "提供 categories，或改用 time")

    if kind in {"bar", "stackedBar"} and any(item.get("smooth") is not None for item in request.series):
        raise _fail(
            "柱状图不支持 smooth",
            "平滑曲线只属于折线图",
            "删除 series[].smooth，或改用 line",
        )
    _assert_lengths(request.categories, request.series)
    _assert_total_points(request.series)
    if _all_null(request.series):
        raise _fail("所有数值都是 null", "没有可绘制的内容", "检查数据源，或先补齐数值")


def _validate_scatter(request: Request) -> None:
    if request.categories:
        raise _fail(
            "scatter 不能带 categories",
            "散点图使用二维数值坐标，类目轴会让 x 位置失去意义",
            "删除 categories，把 data 改成 [[x, y], ...]",
        )
    if request.time:
        raise _fail("scatter 不能带 time", "散点图每个点自带 x/y 坐标", "删除 time")
    if request.axis_names:
        unknown = sorted(set(request.axis_names) - {"x", "y"})
        if unknown:
            raise _fail(
                f"axisNames 出现未知字段 {unknown[0]!r}",
                "只支持 x / y 两个轴名",
                "删除多余字段",
            )
    cleaned: list[dict[str, Any]] = []
    skipped = 0
    total = 0
    for index, item in enumerate(request.series):
        points: list[list[float | int]] = []
        for point_index, pair in enumerate(item["data"]):
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise _fail(
                    f"series[{index}].data[{point_index}] 不是 [x, y] 对",
                    "散点图需要二维数值坐标",
                    "改成 [[x, y], ...]",
                )
            x = _repair_number(pair[0], f"series[{index}].data[{point_index}][0]", request.repairs)
            y = _repair_number(pair[1], f"series[{index}].data[{point_index}][1]", request.repairs)
            if x is None or y is None:
                skipped += 1
                continue
            points.append([x, y])
        if not points:
            raise _fail(
                f"series[{index}] 没有有效散点",
                "该系列全部为 null 或空",
                "补齐坐标，或删除该系列",
            )
        total += len(points)
        cleaned.append({"name": item["name"], "data": points})
    if skipped:
        request.warnings.append(f"散点跳过 {skipped} 个含 null 的坐标")
    if total > MAX_POINTS_TOTAL:
        raise _fail(
            f"散点合计 {total} 点，超过上限 {MAX_POINTS_TOTAL}",
            "交互图承载不了这么多点",
            "先抽样或聚合",
        )
    request.series = cleaned


def _validate_slices(request: Request) -> None:
    kind = request.chart_type
    if request.time:
        raise _fail(f"{kind} 不能带 time", "占比 / 转化类图表使用类目", "删除 time，提供 categories")
    if not request.categories:
        raise _fail(f"{kind} 需要 categories", "扇区 / 阶段名来自类目", "提供 categories")
    if len(request.series) != 1:
        raise _fail(
            f"{kind} 只接受 1 条 series，当前 {len(request.series)} 条",
            "饼图 / 漏斗图表达单一整体，多条系列会被误读为多个整体",
            "保留 1 条，或改用 stackedBar / bar 做对比",
        )
    _assert_lengths(request.categories, request.series)
    values = request.series[0]["data"]
    slices: list[dict[str, Any]] = []
    skipped = 0
    for index, (name, raw_value) in enumerate(zip(request.categories, values, strict=True)):
        value = _repair_number(raw_value, f"series[0].data[{index}]", request.repairs)
        if value is None:
            skipped += 1
            continue
        if isinstance(value, (int, float)) and value < 0:
            raise _fail(
                f"series[0].data[{index}] 为负数 {value}",
                f"{kind} 表达部分-整体 / 转化关系，负值没有意义",
                "修正数值，或改用柱状图",
            )
        slices.append({"name": name, "value": value})
    if skipped:
        request.warnings.append(f"{kind} 跳过 {skipped} 个 null 扇区 / 阶段")
    if kind == "gauge":
        if len(slices) != 1:
            raise _fail(
                "gauge 只能有 1 个指标",
                "仪表盘只表示单一百分比",
                "保留 1 个类目与 1 个值",
            )
        value = slices[0]["value"]
        if not isinstance(value, (int, float)) or not 0 <= value <= 100:
            raise _fail(
                f"gauge 的值 {value!r} 不在 0-100",
                "仪表盘的值域是百分比",
                "改用柱状图 / 折线图；仪表盘只表示完成率",
            )
        if request.unit and request.unit != "%":
            raise _fail(
                f"gauge 的 unit={request.unit!r} 不合法",
                "仪表盘固定表示百分比",
                "删除 unit，或改用柱状图 / 折线图",
            )
        request.series = [{"name": request.series[0]["name"], "data": slices}]
        return

    if len(slices) < 2:
        raise _fail(
            f"{kind} 有效项只剩 {len(slices)} 个",
            "至少需要 2 个扇区 / 阶段才能表达占比或转化",
            "补齐数据，或改用柱状图",
        )
    if all(item["value"] == 0 for item in slices):
        raise _fail(f"{kind} 全部为 0", "没有可表达的占比", "检查数据")
    if len(slices) > MAX_PIE_SLICES:
        raise _fail(
            f"{kind} 有 {len(slices)} 个扇区 / 阶段，超过上限 {MAX_PIE_SLICES}",
            "扇区过多无法阅读",
            "合并到更少的项；技能不会自动合并为'其他'",
        )
    if len(slices) > 7 and kind in {"pie", "donut"}:
        request.warnings.append(f"{kind} 有 {len(slices)} 个扇区，颜色区分度下降，建议上游合并到 7 项以内")
    if kind == "funnel":
        for previous, current in pairwise(slices):
            if current["value"] > previous["value"]:
                request.warnings.append("漏斗后一阶段的值大于前一阶段，阶段顺序或数据可能有问题")
                break
    request.series = [{"name": request.series[0]["name"], "data": slices}]


def _validate_radar(request: Request) -> None:
    if request.time:
        raise _fail("radar 不能带 time", "雷达图使用维度名", "删除 time，提供 categories")
    if not request.categories:
        raise _fail("radar 需要 categories 作为维度名", "雷达图的每个轴是一个维度", "提供 ≥3 个维度名")
    if len(request.categories) < 3:
        raise _fail(
            f"radar 只有 {len(request.categories)} 个维度",
            "少于 3 个维度无法形成雷达图",
            "补齐维度；二维数据请用折线 / 柱状图",
        )
    if len(request.series) > MAX_RADAR_SERIES:
        raise _fail(
            f"radar 有 {len(request.series)} 条系列，超过上限 {MAX_RADAR_SERIES}",
            "雷达面积会互相遮挡",
            "减少对比对象，或拆成多张图",
        )
    _assert_lengths(request.categories, request.series)
    _repair_series_values(request.series, request.repairs)
    for index, item in enumerate(request.series):
        for point, value in enumerate(item["data"]):
            if value is None:
                raise _fail(
                    f"series[{index}].data[{point}] 为 null",
                    "雷达图缺失维度无法成图",
                    "补齐该维度；或改用折线 / 柱状图",
                )
    _assert_total_points(request.series)
    if _all_null(request.series):
        raise _fail("所有数值都是 null", "没有可绘制的内容", "检查数据")


# --------------------------------------------------------------------------- 编译


def _validate_combo(request: Request) -> None:
    """宿主扩展：柱 + 线混合系列。只允许类目轴，至少各一条 bar / line。"""
    if request.time:
        raise _fail("combo 不能带 time", "混合图需要类目轴", "删除 time，提供 categories")
    if not request.categories:
        raise _fail("combo 需要 categories", "混合图的 x 轴是类目", "提供 categories")
    if len(request.series) < 2:
        raise _fail(
            "combo 至少需要 2 条系列",
            "柱线组合就是两种图型叠加；只有一条请改用 bar 或 line",
            "补一条不同 type 的系列，或改用 bar / line",
        )
    _repair_series_values(request.series, request.repairs)
    _assert_lengths(request.categories, request.series)
    _assert_total_points(request.series)
    if _all_null(request.series):
        raise _fail("所有数值都是 null", "没有可绘制的内容", "检查数据源")

    kinds: set[str] = set()
    for index, item in enumerate(request.series):
        series_type = item.get("type")
        if series_type is None:
            raise _fail(
                f"series[{index}].type 缺失",
                "combo 的每条系列必须声明画成柱还是线",
                "补 type: bar / line",
            )
        kinds.add(series_type)
        if series_type == "bar" and item.get("smooth") is not None:
            raise _fail(
                f"series[{index}] 是 bar，不能带 smooth",
                "平滑只属于折线",
                "删除 smooth，或把 type 改成 line",
            )
    missing = COMBO_SERIES_TYPES - kinds
    if missing:
        raise _fail(
            f"combo 缺少 {' / '.join(sorted(missing))} 系列",
            "柱线组合必须同时有柱和线",
            "补一条对应 type 的系列，或改用单一图型",
        )


def _orientation(request: Request) -> bool:
    """返回是否横向；显式值优先，自动规则只用于 bar / stackedBar。"""
    kind = request.chart_type
    if kind not in {"bar", "stackedBar"}:
        if request.horizontal is not None:
            raise _fail(
                f"horizontal 只能用于 bar / stackedBar，当前是 {kind}",
                "其他图型没有横向概念，传了也不会生效",
                "删除 horizontal，或改用柱状图",
            )
        return False

    longest = max((len(name) for name in request.categories), default=0)
    auto_horizontal = len(request.categories) > 12 or (
        len(request.categories) > 6 and longest > 6
    )
    if request.horizontal is True:
        if not auto_horizontal:
            request.warnings.append("显式 horizontal=true：类目不多也按横向输出")
        return True
    if request.horizontal is False:
        if auto_horizontal:
            request.warnings.append("显式 horizontal=false：类目较多，竖向标签会旋转 30°")
        return False
    return auto_horizontal


def _build_spec(request: Request) -> dict[str, Any]:
    kind = request.chart_type
    spec: dict[str, Any] = {
        "schema": 1,
        "title": request.title,
        "subtitle": request.subtitle,
        "source": request.source,
    }

    if kind == "combo":
        spec["xAxis"] = {"type": "category", "data": request.categories}
        if request.axis_names.get("x"):
            spec["xAxis"]["name"] = request.axis_names["x"]
        spec["yAxis"] = {}
        if request.unit:
            spec["yAxis"]["name"] = request.unit
        elif request.axis_names.get("y"):
            spec["yAxis"]["name"] = request.axis_names["y"]
        series = []
        for item in request.series:
            entry: dict[str, Any] = {
                "type": item["type"],
                "name": item["name"],
                "data": item["data"],
            }
            if item.get("smooth") is not None:
                entry["smooth"] = item["smooth"]
            series.append(entry)
        spec["series"] = series
        return spec

    if kind in {"bar", "stackedBar"}:
        horizontal = _orientation(request)
        request.horizontal_effective = horizontal
        series: list[dict[str, Any]] = []
        for item in request.series:
            entry: dict[str, Any] = {"type": "bar", "name": item["name"], "data": item["data"]}
            if kind == "stackedBar":
                entry["stack"] = "total"
            series.append(entry)
        if kind == "stackedBar" and len(series) == 1:
            request.warnings.append("stackedBar 只有 1 条系列，堆叠没有意义")
        negatives = [value for item in request.series for value in item["data"] if isinstance(value, (int, float)) and value < 0]
        if negatives:
            request.warnings.append("柱状图含负值，宿主会关闭数据标签；数值请看 tooltip")
        if horizontal:
            spec["xAxis"] = {"type": "value"}
            spec["yAxis"] = {"type": "category", "data": request.categories}
        else:
            spec["xAxis"] = {"type": "category", "data": request.categories}
            spec["yAxis"] = {}
        if request.unit:
            (spec["xAxis"] if horizontal else spec["yAxis"])["name"] = request.unit
        spec["series"] = series
        return spec

    if kind == "line":
        series = []
        for item in request.series:
            entry = {"type": "line", "name": item["name"], "data": item["data"]}
            if request.area:
                entry["area"] = True
            if item.get("smooth") is not None:
                entry["smooth"] = item["smooth"]
            series.append(entry)
        spec["series"] = series
        if request.time:
            spec["xAxis"] = {"type": "time"}
            spec["yAxis"] = {}
            if request.unit:
                spec["yAxis"]["name"] = request.unit
        else:
            spec["xAxis"] = {"type": "category", "data": request.categories}
            spec["yAxis"] = {}
            if request.unit:
                spec["yAxis"]["name"] = request.unit
            if len(request.categories) == 1:
                request.warnings.append("折线只有 1 个类目，单点无法表达趋势，建议改用柱状图")
            time_like = all(_looks_time_like(name) for name in request.categories)
            if time_like and len(request.categories) >= 3:
                request.warnings.append("显式 line + 时间序类目：不规则时间请改用 time 数组，否则会按类目等距显示")
            elif not time_like:
                request.warnings.append("显式 line + 非时间序类目：折线可能暗示不存在的趋势")
        return spec

    if kind in {"pie", "donut"}:
        spec["series"] = [
            {"type": "pie", "name": request.series[0]["name"], "data": request.series[0]["data"]}
        ]
        return spec

    if kind == "scatter":
        spec["xAxis"] = {"type": "value"}
        spec["yAxis"] = {"type": "value"}
        if request.axis_names.get("x"):
            spec["xAxis"]["name"] = request.axis_names["x"]
        if request.axis_names.get("y"):
            spec["yAxis"]["name"] = request.axis_names["y"]
        spec["series"] = [
            {"type": "scatter", "name": item["name"], "data": item["data"]}
            for item in request.series
        ]
        return spec

    if kind == "radar":
        spec["xAxis"] = {"type": "category", "data": request.categories}
        spec["series"] = [
            {"type": "radar", "name": item["name"], "data": item["data"]}
            for item in request.series
        ]
        return spec

    if kind == "funnel":
        spec["series"] = [
            {"type": "funnel", "name": request.series[0]["name"], "data": request.series[0]["data"]}
        ]
        return spec

    if kind == "gauge":
        spec["series"] = [
            {"type": "gauge", "name": request.series[0]["name"], "data": request.series[0]["data"]}
        ]
        return spec

    raise _fail(f"未处理的 chartType={kind!r}", "技能内部错误", "报告给技能维护者")


def _looks_time_like(name: str) -> bool:
    return any(pattern.match(name) for pattern in _TIME_PATTERNS)


def _subtitle(request: Request) -> str:
    if request.subtitle:
        return request.subtitle
    if request.unit and request.chart_type in {"pie", "donut", "funnel"}:
        return f"单位：{request.unit}"
    return ""


def compile_request(raw: Any) -> tuple[dict[str, Any], Request]:
    """校验并编译；成功返回 (spec, request)，失败抛 CompileError。"""
    if not isinstance(raw, dict):
        raise _fail("请求必须是 JSON 对象", "技能只接受一个对象", "提供 {} 形式的请求")

    _check_top_keys(raw)
    version = raw.get("contractVersion", CONTRACT_VERSION)
    if version != CONTRACT_VERSION:
        raise _fail(
            f"contractVersion={version!r} 不受支持",
            "技能只认识契约版本 1",
            "省略该字段，或改为 \"1\"",
        )

    repairs: list[str] = []
    warnings: list[str] = []

    title = _text(raw.get("title"), "title", MAX_TITLE)
    subtitle = _text(raw.get("subtitle"), "subtitle", MAX_SUBTITLE)
    source = _text(raw.get("source"), "source", MAX_SOURCE)
    unit = _text(raw.get("unit"), "unit", MAX_UNIT)

    chart_type = _normalize_chart_type(raw.get("chartType"))
    chart_type_source = "explicit" if chart_type else "auto"

    categories_raw = raw.get("categories")
    time_raw = raw.get("time")
    if categories_raw is not None and time_raw is not None:
        raise _fail("time 与 categories 不能同时出现", "两种 x 轴形状互斥", "只保留一种")
    categories = _normalize_categories(categories_raw, repairs) if categories_raw is not None else []
    time_values = _normalize_time(time_raw, repairs) if time_raw is not None else []

    if chart_type is None:
        if time_values or (len(categories) >= 3 and all(_looks_time_like(name) for name in categories)):
            chart_type = "line"
        else:
            chart_type = "bar"
        chart_type_source = "auto"

    series = _normalize_series(raw.get("series"), repairs)

    horizontal: bool | None = None
    if raw.get("horizontal") is not None:
        if not isinstance(raw["horizontal"], bool):
            raise _fail("horizontal 必须是布尔值", "字符串 'yes' 不会被当成 true", "改成 true / false，或删除")
        horizontal = raw["horizontal"]

    area = False
    if raw.get("area") is not None:
        if not isinstance(raw["area"], bool):
            raise _fail("area 必须是布尔值", "字符串 'true' 不会被当成 true", "改成 true / false，或删除")
        area = raw["area"]

    axis_names: dict[str, str] = {}
    if raw.get("axisNames") is not None:
        if not isinstance(raw["axisNames"], dict):
            raise _fail("axisNames 必须是对象", "例如 {\"x\": \"投入\", \"y\": \"产出\"}", "改成对象")
        for key, value in raw["axisNames"].items():
            if key not in {"x", "y"}:
                raise _fail(
                    f"axisNames 出现未知字段 {key!r}",
                    "只支持 x / y 两个轴名",
                    "删除多余字段",
                )
            axis_names[key] = _text(value, f"axisNames.{key}", MAX_TITLE)

    request = Request(
        title=title,
        subtitle=subtitle,
        source=source,
        unit=unit,
        chart_type=chart_type,
        chart_type_source=chart_type_source,
        categories=categories,
        time=time_values,
        series=series,
        horizontal=horizontal,
        area=area,
        axis_names=axis_names,
        warnings=warnings,
        repairs=repairs,
    )

    if request.area and request.chart_type != "line":
        raise _fail(
            f"area 只能用于 line，当前是 {request.chart_type}",
            "面积填充只属于折线图",
            "删除 area，或改用折线图",
        )
    if request.axis_names and request.chart_type not in {"scatter", "combo"}:
        raise _fail(
            f"axisNames 只能用于 scatter / combo，当前是 {request.chart_type}",
            "其他图型的轴含义由数据本身决定",
            "删除 axisNames，或改用散点图 / 柱线组合",
        )
    if request.chart_type != "combo" and any("type" in item for item in request.series):
        raise _fail(
            "series[].type 只用于 combo",
            "普通图型由 chartType 决定系列类型；逐系列指定会被忽略",
            "删除 series[].type，或把 chartType 改成 combo",
        )
    if request.horizontal is not None and request.chart_type not in {"bar", "stackedBar"}:
        raise _fail(
            f"horizontal 只能用于 bar / stackedBar，当前是 {request.chart_type}",
            "其他图型没有横向概念",
            "删除 horizontal，或改用柱状图",
        )
    if request.unit and request.chart_type in {"radar", "scatter"}:
        warnings.append(f"{request.chart_type} 忽略 unit；请用维度名 / axisNames 表达含义")
        request.unit = ""

    if request.chart_type in {"bar", "stackedBar", "line"}:
        _validate_cartesian(request)
    elif request.chart_type == "scatter":
        _validate_scatter(request)
    elif request.chart_type in {"pie", "donut", "funnel", "gauge"}:
        _validate_slices(request)
    elif request.chart_type == "radar":
        _validate_radar(request)
    elif request.chart_type == "combo":
        _validate_combo(request)

    if not request.title:
        request.title = request.series[0]["name"] if len(request.series) == 1 else "多系列对比"
        warnings.append("缺少 title，已用系列名 / '多系列对比' 兜底；标题是用户语义，建议显式提供")
    if len(request.title) > MAX_TITLE:
        raise _fail(f"title 超过 {MAX_TITLE} 字符", "标题过长会挤压绘图区", "精简标题")
    if not request.source:
        request.source = "未注明数据源"
        warnings.append("缺少 source，已写'未注明数据源'；图表应交代数据出处")
    if len(warnings) > 6:
        warnings[:] = [*warnings[:6], "（其余告警已省略）"]

    spec = _build_spec(request)
    spec["subtitle"] = _subtitle(request)

    # 防御性检查：确保写出的 spec 不会因为空字符串字段被宿主拒绝
    for key in ("title", "source"):
        if not str(spec.get(key, "")).strip():
            raise _fail(f"内部错误：spec.{key} 为空", "编译器不应产出空必填字段", "报告给技能维护者")

    return spec, request


# --------------------------------------------------------------------------- 输出


def _slug(value: str) -> str:
    text = value.strip()
    text = re.sub(r"[\\/:*?\"<>|\s]+", "-", text)
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff_-]+", "", text)
    text = text.strip("-_")
    return (text[:60] or "chart").lower()


def _resolve_output(out_dir: str, name: str | None, title: str) -> Path:
    directory = Path(out_dir).expanduser()
    raw_name = re.sub(r"\.chart\.json$", "", (name or title).strip(), flags=re.IGNORECASE)
    filename = _slug(raw_name)
    if not filename.endswith(".chart.json"):
        filename = f"{filename}.chart.json"
    return directory / filename


def _summary(request: Request, path: Path) -> dict[str, Any]:
    return {
        "ok": True,
        "chartType": request.chart_type,
        "chartTypeSource": request.chart_type_source,
        "series": len(request.series),
        "points": request.points,
        "orientation": (
            ("horizontal" if request.horizontal_effective else "vertical")
            if request.chart_type in {"bar", "stackedBar"}
            else None
        ),
        "warnings": len(request.warnings),
        "repairs": len(request.repairs),
        "file": str(path),
    }


def run(input_path: Path, out_dir: str, name: str | None) -> int:
    try:
        raw = json.loads(input_path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        print(f"无法生成图表：找不到请求文件 {input_path}\n原因：--input 指向的文件不存在\n上游需要：先用 run_python 把请求 JSON 写到该路径")
        return 1
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        print(f"无法生成图表：请求不是合法 JSON\n原因：{exc}\n上游需要：用 json.dump(..., ensure_ascii=False) 写出请求")
        return 1

    try:
        spec, request = compile_request(raw)
    except CompileError as exc:
        print(exc.as_text())
        return 1

    payload = json.dumps(spec, ensure_ascii=False, indent=2)
    if len(payload.encode("utf-8")) > MAX_BYTES:
        print(
            f"无法生成图表：生成的 spec 超过 {MAX_BYTES // 1024} KB\n"
            "原因：点数或类目过多\n"
            "上游需要：先聚合或降采样"
        )
        return 1

    path = _resolve_output(out_dir, name, request.title)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload + "\n", encoding="utf-8")

    reason = "显式指定" if request.chart_type_source == "explicit" else {
        "line": "自动：时间序类目 / time 数组",
        "bar": "自动：类目非时间序",
    }.get(request.chart_type, "自动")
    print(f"[ai-to-echarts] 选型：{request.chart_type}（{reason}）")
    print(f"[ai-to-echarts] 产物：{path}")
    if request.repairs:
        print(f"⚠️ 已修复 {len(request.repairs)} 处输入：")
        for item in request.repairs[:5]:
            print(f"   - {item}")
        if len(request.repairs) > 5:
            print(f"   - 其余 {len(request.repairs) - 5} 处省略")
    for item in request.warnings:
        print(f"⚠️ {item}")
    print("SUMMARY " + json.dumps(_summary(request, path), ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chart.py",
        description="ai-to-echarts 宿主编译器：request JSON → sandbox-agent .chart.json",
    )
    parser.add_argument("--input", required=True, help="请求 JSON 路径（通常在 /sandbox/work）")
    parser.add_argument("--out", default=DEFAULT_OUT, help=f"输出目录，默认 {DEFAULT_OUT}")
    parser.add_argument("--name", default=None, help="输出文件名（不含 .chart.json）；默认取标题")
    args = parser.parse_args(argv)
    return run(Path(args.input), args.out, args.name)


if __name__ == "__main__":
    raise SystemExit(main())
