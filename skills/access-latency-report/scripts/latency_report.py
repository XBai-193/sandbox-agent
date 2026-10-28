#!/usr/bin/env python3
"""接入时延分析报告生成器。

一次执行完成「取数 → 统计 → 出图 → 写正文」，三节口径全部写死在这里，
模型只需要跑脚本、抄 SUMMARY，不允许自己算——这是"固定口径"的唯一实现方式。

用法（容器内，由 run_skill_script 调起）::

    python latency_report.py --input /sandbox/data/ntn1.json ... \\
        --emit spec --spec-dir /sandbox/out --md /sandbox/out/latency_report.md

用法（宿主机出单文件 HTML）::

    python latency_report.py --input data/宽演终端接入时延分析.xlsx --emit html --out ./latency_report.html

统计口径见 references/metrics.md，数据陷阱见 references/data-sources.md。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

STAGES: tuple[str, ...] = ("search", "random", "biz", "nas")
STAGE_LABELS = {"search": "搜网", "random": "随机接入", "biz": "业务", "nas": "NAS"}
STAGE_FULL = {"search": "搜网阶段", "random": "随机接入（随遇流程）", "biz": "业务波束", "nas": "NAS 交互"}
# 平台阈值（--baseline fixed 时使用）：搜网 / 随机接入 / 业务波束 / NAS
STAGE_FIXED_MS = {"search": 10_000.0, "random": 2_500.0, "biz": 400.0, "nas": 2_100.0}

T1_MAX_MS = 15_000.0
T2_MAX_MS = 50_000.0
TIER_LABELS = ("达标(≤15s)", "高(15-50s]", "超高(>50s)")

# 字段别名：把中文列名 / 接口驼峰 / ClickHouse 下划线三种写法收敛到一处，
# 少一处映射，模型就多一次猜错的机会。
ALIASES: dict[str, tuple[str, ...]] = {
    "search": ("searchlatency", "搜网阶段", "搜网"),
    "random": ("randomlatency", "随遇流程", "随遇", "随机接入"),
    "biz": ("bizlatency", "业务波束交互流程", "业务波束", "业务交互"),
    "nas": ("naslatency", "nas交互流程", "nas"),
    "total": ("totallatency", "总时延"),
    "success": ("accesssuccess", "是否成功"),
    "access_type": ("accesstype", "接入方式"),
    "device": ("deviceid", "终端id"),
    "start": ("starttime", "接入开始时间"),
    "cause": ("主因", "maincause"),
    "conclusion": ("conclusion", "结论"),
}

_BRACKETS_RE = re.compile(r"[（(][^)）]*[)）]")


# --------------------------------------------------------------------------- 取数


@dataclass(slots=True)
class Record:
    """一条接入记录。阶段时延一律换算成毫秒，负数/空值统一成 0。"""

    device_id: str
    start_time: str
    access_type: str
    success: bool
    stages: dict[str, float]
    total_ms: float
    cause_label: str = ""
    conclusion: str = ""
    # 整行指纹：去重要按"原始行完全相同"，不能按归一化字段——接口返回里同一个
    # 终端同一秒可能有多条不同流程的记录，字段级去重会把它们误合并（实测 999 → 417）。
    raw: str = ""

    def key(self) -> tuple[Any, ...]:
        return (
            self.device_id,
            self.start_time,
            self.access_type,
            self.success,
            self.total_ms,
            *(self.stages[name] for name in STAGES),
            self.cause_label,
            self.conclusion,
        )


def _norm(name: Any) -> str:
    text = _BRACKETS_RE.sub("", str(name)).strip().lower()
    return text.replace("_", "").replace(" ", "").replace("-", "")


def _pick(columns: Sequence[Any], field_name: str) -> Any | None:
    """先找完全相等，再找包含；顺序稳定，避免"成功次数"抢走"是否成功"。"""
    wanted = ALIASES[field_name]
    normalized = {column: _norm(column) for column in columns}
    for alias in wanted:
        for column, key in normalized.items():
            if key == alias:
                return column
    for alias in wanted:
        for column, key in normalized.items():
            if alias in key:
                return column
    return None


def _num(value: Any) -> float:
    """把单元格/字段转成非负数毫秒。空值、'-'、-1 一律当 0（= 该阶段无数据）。"""
    if value is None:
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        number = float(value)
    else:
        text = str(value).strip().replace(",", "")
        if not text or text in {"-", "—", "null", "None", "nan", "NaN"}:
            return 0.0
        try:
            number = float(text)
        except ValueError:
            return 0.0
    if number != number or number in {float("inf"), float("-inf")}:  # NaN / inf
        return 0.0
    return max(number, 0.0)


def _canonical(row: Any) -> str:
    """原始行的稳定指纹（字段排序 + 非 JSON 值转字符串）。"""
    return json.dumps(row, default=str, sort_keys=True, ensure_ascii=False)


def _is_number_cell(value: Any) -> bool:
    """判断单元格是不是数字。

    Excel 的第 2 行是「≤10000」这类阈值说明，必须剔除；但**失败记录的总时延是 -1，
    那是有意义的数值**，不能一起丢掉——否则"尝试次数"会少算 13 次，成功率虚高。
    """
    if isinstance(value, bool) or value is None:
        return False
    if isinstance(value, (int, float)):
        return True
    text = str(value).strip().replace(",", "")
    if not text:
        return False
    try:
        float(text)
    except ValueError:
        return False
    return True


def _truthy(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value == 1
    text = str(value).strip().lower()
    return text in {"1", "true", "成功", "success", "y", "yes", "是"}


def _read_frame(path: Path):
    try:
        import pandas as pd  # 只在真正读表时导入，纯 JSON 场景不需要
    except ModuleNotFoundError as exc:
        # 搬到别的 Agent 时最常卡在这里：宿主默认 python 往往没装 pandas
        raise SystemExit(
            "读取 xlsx / csv / parquet 需要 pandas，当前 Python 没装。\n"
            "  解决一：换用装了依赖的解释器，例如 .venv/Scripts/python.exe（Windows）\n"
            "          或 .venv/bin/python（macOS/Linux），也可 uv run python\n"
            "  解决二：pip install pandas openpyxl（读 parquet 另需 pyarrow）\n"
            "  注意：纯 JSON 输入不需要 pandas，当前解释器可以直接跑。"
        ) from exc

    suffix = path.suffix.lower()
    if suffix in {".xlsx", ".xls"}:
        frame = pd.read_excel(path, sheet_name=0)
    elif suffix in {".csv", ".tsv"}:
        sep = "\t" if suffix == ".tsv" else None
        last: Exception | None = None
        for encoding in ("utf-8-sig", "utf-8", "gbk"):
            try:
                frame = pd.read_csv(path, sep=sep, encoding=encoding, low_memory=False)
                break
            except UnicodeDecodeError as exc:
                last = exc
        else:
            raise SystemExit(f"无法解码 {path.name}：{last}")
    elif suffix == ".parquet":
        frame = pd.read_parquet(path)
    else:
        raise SystemExit(f"不支持的文件类型：{path.name}")
    return frame


def _records_from_frame(path: Path) -> list[Record]:
    frame = _read_frame(path)
    columns = list(frame.columns)
    mapping = {name: _pick(columns, name) for name in ("search", "random", "biz", "nas", "total", "success")}
    missing = [name for name, column in mapping.items() if column is None]
    if missing:
        raise SystemExit(
            f"{path.name} 缺少必要字段 {missing}；实际列名：{', '.join(map(str, columns))}"
        )

    optional = {name: _pick(columns, name) for name in ("access_type", "device", "start", "cause", "conclusion")}
    records: list[Record] = []
    for row in frame.to_dict("records"):
        if not _is_number_cell(row.get(mapping["total"])):
            continue  # 阈值行 / 表尾合计行
        total = _num(row.get(mapping["total"]))
        success = _truthy(row.get(mapping["success"]))
        records.append(
            Record(
                device_id=str(row.get(optional["device"]) or "") if optional["device"] else "",
                start_time=str(row.get(optional["start"]) or "") if optional["start"] else "",
                access_type=str(row.get(optional["access_type"]) or "") if optional["access_type"] else "",
                success=success,
                stages={name: _num(row.get(mapping[name])) for name in STAGES},
                total_ms=total,
                cause_label=str(row.get(optional["cause"]) or "") if optional["cause"] else "",
                conclusion=str(row.get(optional["conclusion"]) or "") if optional["conclusion"] else "",
                raw=_canonical(row),
            )
        )
    return records


def _records_from_json(path: Path) -> list[Record]:
    payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    rows: list[dict[str, Any]]
    if isinstance(payload, list):
        rows = [row for row in payload if isinstance(row, dict)]
    elif isinstance(payload, dict):
        data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        rows = [row for row in (data.get("records") or data.get("rows") or []) if isinstance(row, dict)]
    else:
        rows = []
    if not rows:
        raise SystemExit(f"{path.name} 里没有解析到 records")

    columns = list(rows[0].keys())
    mapping = {name: _pick(columns, name) for name in ("search", "random", "biz", "nas", "total", "success")}
    missing = [name for name, column in mapping.items() if column is None]
    if missing:
        raise SystemExit(f"{path.name} 缺少必要字段 {missing}；实际字段：{', '.join(columns)}")
    optional = {name: _pick(columns, name) for name in ("access_type", "device", "start", "cause", "conclusion")}

    records: list[Record] = []
    for row in rows:
        if not _is_number_cell(row.get(mapping["total"])):
            continue
        total = _num(row.get(mapping["total"]))
        success = _truthy(row.get(mapping["success"]))
        records.append(
            Record(
                device_id=str(row.get(optional["device"]) or "") if optional["device"] else "",
                start_time=str(row.get(optional["start"]) or "") if optional["start"] else "",
                access_type=str(row.get(optional["access_type"]) or "") if optional["access_type"] else "",
                success=success,
                stages={name: _num(row.get(mapping[name])) for name in STAGES},
                total_ms=total,
                cause_label=str(row.get(optional["cause"]) or "") if optional["cause"] else "",
                conclusion=str(row.get(optional["conclusion"]) or "") if optional["conclusion"] else "",
                raw=_canonical(row),
            )
        )
    return records


def load_records(paths: Sequence[Path], *, dedupe: str) -> tuple[list[Record], int, list[str]]:
    """读入全部输入并（按需）去重。返回 (记录, 去重前条数, 数据源标签)。"""
    collected: list[Record] = []
    labels: list[str] = []
    raw_total = 0
    for path in paths:
        if not path.is_file():
            raise SystemExit(f"输入文件不存在：{path}")
        records = _records_from_json(path) if path.suffix.lower() == ".json" else _records_from_frame(path)
        raw_total += len(records)
        collected.extend(records)
        labels.append(path.name)

    if dedupe == "auto":
        # 分页接口与手工 Excel 会有重叠行；数据库导出的 csv/parquet 是唯一表，不去重
        dedupe = "on" if all(p.suffix.lower() in {".json", ".xlsx", ".xls"} for p in paths) else "off"
    if dedupe == "on":
        seen: set[str] = set()
        unique: list[Record] = []
        for record in collected:
            key = record.raw or _canonical(record.key())
            if key in seen:
                continue
            seen.add(key)
            unique.append(record)
        collected = unique
    return collected, raw_total, labels


# --------------------------------------------------------------------------- 统计


@dataclass(slots=True)
class Stats:
    attempt: int
    success: int
    fail: int
    rate: float
    tiers: list[int]
    tier_pcts: list[float]
    avg_s: float
    high: int
    high_pct: float
    baselines: dict[str, float]
    causes: list[tuple[str, int, float]]
    degraded: int
    missing: dict[str, int] = field(default_factory=dict)


def pct(part: float, whole: float) -> float:
    return round(100.0 * part / whole, 1) if whole else 0.0


def compute(records: Sequence[Record], *, baseline: str) -> Stats:
    attempt = len(records)
    # 时延统计的分母：成功 且 总时延有效。失败记录 total=-1/0，计入成功率、不计入时延。
    valid = [record for record in records if record.success and record.total_ms > 0]
    success = len(valid)
    fail = attempt - success

    totals = [record.total_ms for record in valid]
    t1 = [value for value in totals if value <= T1_MAX_MS]
    t2 = [value for value in totals if T1_MAX_MS < value <= T2_MAX_MS]
    t3 = [value for value in totals if value > T2_MAX_MS]

    if baseline == "fixed":
        baselines = dict(STAGE_FIXED_MS)
    else:
        baselines = {}
        for name in STAGES:
            values = sorted(
                record.stages[name] for record in valid if record.stages[name] > 0
            )
            baselines[name] = float(_median(values)) if values else 0.0

    high_records = [record for record in valid if record.total_ms > T1_MAX_MS]
    counts = {name: 0 for name in STAGES}
    degraded = 0
    for record in high_records:
        best: str | None = None
        best_ratio = float("-inf")
        for name in STAGES:
            value = record.stages[name]
            base = baselines[name]
            if value <= 0 or base <= 0:
                continue
            ratio = (value - base) / base
            if ratio > best_ratio:
                best_ratio, best = ratio, name
        if best is None:
            # 全部阶段都没超基准（理论上不会发生）：退化为"绝对时延最大"并统计，供口径说明
            best = max(STAGES, key=lambda name: record.stages[name])
            degraded += 1
        counts[best] += 1

    total_high = len(high_records)
    causes = [
        (name, counts[name], pct(counts[name], total_high))
        for name in sorted(STAGES, key=lambda name: (-counts[name], STAGES.index(name)))
    ]
    missing = {
        STAGE_LABELS[name]: sum(1 for record in valid if record.stages[name] <= 0) for name in STAGES
    }

    return Stats(
        attempt=attempt,
        success=success,
        fail=fail,
        rate=pct(success, attempt),
        tiers=[len(t1), len(t2), len(t3)],
        tier_pcts=[pct(len(t1), success), pct(len(t2), success), pct(len(t3), success)],
        avg_s=round(sum(totals) / success / 1000.0, 1) if success else 0.0,
        high=total_high,
        high_pct=pct(total_high, success),
        baselines=baselines,
        causes=causes,
        degraded=degraded,
        missing=missing,
    )


def _median(values: list[float]) -> float:
    size = len(values)
    if not size:
        return 0.0
    middle = size // 2
    if size % 2:
        return values[middle]
    return (values[middle - 1] + values[middle]) / 2.0


# --------------------------------------------------------------------------- 渲染


def _secs(ms: float) -> str:
    return f"{ms / 1000.0:.1f}s"


def build_chart_requests(stats: Stats, source: str) -> dict[str, dict[str, Any]]:
    """三张图的**技能请求**。图表口径与排版交给 ai-to-echarts，脚本不手写 spec。"""
    dist_subtitle = (
        f"成功接入 {stats.success} 次 · 柱=次数，折线=占比% · 平均 {stats.avg_s}s"
    )
    cause_subtitle = (
        f"高时延 {stats.high} 次 · 柱=次数，折线=占比% · "
        f"基准={'固定阈值' if stats.degraded < 0 else '各阶段P50'}"
    )
    return {
        "access_success_pie": {
            "title": "接入成功率",
            "subtitle": (
                f"尝试 {stats.attempt} 次 · 成功 {stats.success} 次 · 失败 {stats.fail} 次 · "
                f"{stats.rate}%"
            ),
            "source": source,
            "chartType": "pie",
            "categories": ["成功", "失败"],
            "series": [{"name": "接入结果", "data": [stats.success, stats.fail]}],
        },
        "latency_dist": {
            "title": "接入时延分布",
            "subtitle": dist_subtitle,
            "source": source,
            "chartType": "combo",
            "categories": list(TIER_LABELS),
            "axisNames": {"x": "时延档位"},
            "unit": "次数 / 占比%",
            "series": [
                {"name": "次数", "type": "bar", "data": list(stats.tiers)},
                {"name": "占比%", "type": "line", "data": list(stats.tier_pcts), "smooth": True},
            ],
        },
        "latency_cause": {
            "title": "高时延(>15s)主因分布",
            "subtitle": cause_subtitle,
            "source": source,
            "chartType": "combo",
            "categories": [STAGE_LABELS[name] for name, _, _ in stats.causes],
            "axisNames": {"x": "主因阶段"},
            "unit": "次数 / 占比%",
            "series": [
                {"name": "次数", "type": "bar", "data": [count for _, count, _ in stats.causes]},
                {
                    "name": "占比%",
                    "type": "line",
                    "data": [rate for _, _, rate in stats.causes],
                    "smooth": True,
                },
            ],
        },
    }


_CHART_COMPILER: Any | None = None


def _load_chart_compiler() -> Any:
    """加载同级 ai-to-echarts 的编译器。

    `--emit spec` 现在由 ai-to-echarts 统一编译；两份技能必须安装在同一父目录
    （sandbox-agent 的 `/sandbox/skills/`、WorkBuddy 的 `.workbuddy/skills/` 都满足）。
    这里用 in-process import，而不是起子进程：容器禁止 subprocess。
    """
    global _CHART_COMPILER
    if _CHART_COMPILER is not None:
        return _CHART_COMPILER

    path = Path(__file__).resolve().parents[2] / "ai-to-echarts" / "scripts" / "chart.py"
    if not path.is_file():
        raise SystemExit(
            "找不到 ai-to-echarts 编译器：\n"
            f"  期望路径：{path}\n"
            "  --emit spec 需要与 access-latency-report 同级安装 ai-to-echarts；\n"
            "  只想要单文件 HTML 时请改用 --emit offline。"
        )

    module_name = "ai_to_echarts_chart_for_latency"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"无法加载 ai-to-echarts 编译器：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    previous = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # 依赖技能坏了要能自解释
        raise SystemExit(f"加载 ai-to-echarts 失败：{type(exc).__name__}: {exc}") from exc
    finally:
        sys.dont_write_bytecode = previous
    _CHART_COMPILER = module
    return module


def build_chart_specs(stats: Stats, source: str) -> dict[str, dict[str, Any]]:
    """三张图的受限 spec，全部由 ai-to-echarts 的 `compile_request` 生成。"""
    compiler = _load_chart_compiler()
    requests = build_chart_requests(stats, source)
    kinds = " / ".join(request["chartType"] for request in requests.values())
    # 显式打印，方便在 run_skill_script 的 stdout 里确认没有绕过图表技能
    print(f"[access-latency-report] 图表编译：ai-to-echarts（{kinds}）")
    specs: dict[str, dict[str, Any]] = {}
    for name, request in requests.items():
        try:
            spec, _ = compiler.compile_request(request)
        except compiler.CompileError as exc:
            raise SystemExit(f"ai-to-echarts 编译失败（{name}）：{exc.as_text()}") from exc
        specs[name] = spec
    return specs


def build_report(
    stats: Stats,
    *,
    title: str,
    source: str,
    baseline: str,
    raw_total: int,
    labels: Sequence[str],
    dedupe: str,
    with_placeholders: bool,
) -> str:
    baseline_label = "固定阈值（搜网 10s / 随机接入 2.5s / 业务 0.4s / NAS 2.1s）" if baseline == "fixed" else "各阶段时延中位数（P50）"
    base_text = "、".join(f"{STAGE_LABELS[name]} {_secs(stats.baselines[name])}" for name in STAGES)
    top = stats.causes[0] if stats.causes else ("search", 0, 0.0)
    second = stats.causes[1] if len(stats.causes) > 1 else None

    def chart(name: str) -> str:
        return f"\n[[chart:{name}.chart.json]]\n" if with_placeholders else ""

    lines = [f"# {title}", "", f"> 数据源：{source} · 生成于 {datetime.now():%Y-%m-%d %H:%M}", ""]

    lines += [
        "## 一、接入统计",
        "",
        f"尝试接入 **{stats.attempt}** 次，成功 **{stats.success}** 次，失败 **{stats.fail}** 次，"
        f"成功率 **{stats.rate}%**。",
        "",
        "| 指标 | 数值 |",
        "| --- | --- |",
        f"| 尝试接入次数 | {stats.attempt} |",
        f"| 成功次数 | {stats.success} |",
        f"| 失败次数 | {stats.fail} |",
        f"| 接入成功率 | {stats.rate}% |",
    ]
    lines.append(chart("access_success_pie"))

    lines += [
        "## 二、接入时延统计",
        "",
        f"以成功接入 {stats.success} 次为分母：时延达标（≤15s）**{stats.tiers[0]}** 次（{stats.tier_pcts[0]}%），"
        f"高时延（15-50s] **{stats.tiers[1]}** 次（{stats.tier_pcts[1]}%），"
        f"超高时延（>50s）**{stats.tiers[2]}** 次（{stats.tier_pcts[2]}%），平均时延 **{stats.avg_s} 秒**。",
        "",
        "| 档位 | 次数 | 占比 |",
        "| --- | --- | --- |",
        f"| 达标（≤15s） | {stats.tiers[0]} | {stats.tier_pcts[0]}% |",
        f"| 高（15-50s] | {stats.tiers[1]} | {stats.tier_pcts[1]}% |",
        f"| 超高（>50s） | {stats.tiers[2]} | {stats.tier_pcts[2]}% |",
        f"| 合计 | {stats.success} | 100.0% |",
        "",
        f"平均时延：**{stats.avg_s} 秒**",
    ]
    lines.append(chart("latency_dist"))

    lines += [
        "## 三、高时延（>15s）原因分析",
        "",
        f"高时延共 **{stats.high}** 次，占成功接入 **{stats.high_pct}%**。逐条比对阶段时延与基准后，"
        f"主因分布如下：",
        "",
        "| 主因阶段 | 次数 | 占比 |",
        "| --- | --- | --- |",
    ]
    for name, count, rate in stats.causes:
        lines.append(f"| {STAGE_LABELS[name]} | {count} | {rate}% |")
    lines += [
        f"| 合计 | {stats.high} | 100.0% |",
        "",
        f"占比最高的主要阶段是**{STAGE_LABELS[top[0]]}**，占高时延 {top[2]}%"
        + (f"；其次是{STAGE_LABELS[second[0]]}（{second[2]}%）。" if second else "。"),
        "",
        "**主因判定规则**：当接入总时延超过 15 秒时，逐阶段比对各阶段是否超出该阶段的时延基准；"
        "对超出基准的阶段计算「时延超出基准值的比例」=(阶段时延−基准)/基准，"
        "取超出比例最大的阶段作为本次高时延的主因。",
        "",
        f"本次基准取**{baseline_label}**（数据中无现成基准字段）：{base_text}；"
        "计算基准时已剔除无数据的阶段值。",
    ]
    lines.append(chart("latency_cause"))

    missing_text = "、".join(f"{name} {count} 条" for name, count in stats.missing.items() if count) or "无"
    sample_text = (
        f"{len(labels)} 个文件（{'、'.join(labels)}）共读入 {raw_total} 条"
        if len(labels) > 1
        else f"{labels[0]} 共读入 {raw_total} 条"
    )
    if dedupe in {"auto", "on"}:
        sample_text += f"，整行去重后 {stats.attempt} 条"
    lines += [
        "## 四、口径说明",
        "",
        f"- 样本：{sample_text}；成功 {stats.success} 条、失败 {stats.fail} 条。",
        "- 时延分档：按总时延 totalLatency 判定，括号不含上限；单位毫秒，正文换算为秒（保留 1 位小数）。",
        f"- 失败计入：{stats.fail} 条失败记录无有效总时延，计入成功率分母、不计入时延统计分母。",
        f"- 占比分母：第二节为成功接入 {stats.success} 次；第三节为高时延 {stats.high} 次。",
        f"- 阶段缺数据：{missing_text}（缺数据视为该阶段无耗时，不参与基准计算）。",
    ]
    if stats.degraded:
        lines.append(f"- 有 {stats.degraded} 条记录所有阶段均未超基准，主因退化为按绝对时延最大阶段判定。")
    return "\n".join(lines) + "\n"


def write_specs(specs: dict[str, dict[str, Any]], directory: Path) -> list[Path]:
    directory.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, spec in specs.items():
        path = directory / f"{name}.chart.json"
        # 每次覆盖写：产物回传按 (size, mtime) 判重，不重写就不会触发前端更新
        path.write_text(json.dumps(spec, ensure_ascii=False, indent=2), encoding="utf-8")
        written.append(path)
    return written


# --------------------------------------------------------------------------- 离线 SVG

# 为什么还要一套 SVG：`--emit html` 的图靠 ECharts CDN，目标环境断网就是一片空白。
# 这套渲染器只用标准库算坐标，产物是**没有任何 <script>** 的单文件 HTML，
# 拷到任何机器双击都能看——这是本技能能"原样搬去别的 Agent"的前提。
SVG_PALETTE = ("#5b8cff", "#4dc9a0", "#e5a06a", "#c792ea", "#9ecb8a", "#e06c75", "#56b6c2")
SVG_TEXT = "#e7ebf2"
SVG_MUTED = "#8b94a7"
SVG_GRID = "#232a36"
SVG_BG = "#141821"
SVG_BORDER = "#2a3140"


def _esc(text: Any) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _svg_pie(
    slices: Sequence[tuple[str, float]],
    *,
    title: str,
    subtitle: str,
    width: int = 560,
    height: int = 300,
) -> str:
    """环形图。两三个扇区足够，不追求通用。"""
    total = sum(value for _, value in slices) or 1.0
    cx, cy, outer, inner = width * 0.34, height * 0.55, min(width, height) * 0.30, min(width, height) * 0.17
    # 成功=蓝、失败=红：语义要一眼看懂，别用绿色表示失败
    colors = (SVG_PALETTE[0], SVG_PALETTE[5], SVG_PALETTE[2], SVG_PALETTE[3])
    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" '
        f'xmlns="http://www.w3.org/2000/svg">',
        f'<text x="0" y="16" fill="{SVG_TEXT}" font-size="13" font-weight="600">{_esc(title)}</text>',
        f'<text x="0" y="34" fill="{SVG_MUTED}" font-size="11">{_esc(subtitle)}</text>',
    ]

    angle = -90.0
    for index, (_label, value) in enumerate(slices):
        if value <= 0:
            continue
        sweep = 360.0 * value / total
        start, end = angle, angle + sweep
        angle = end
        color = colors[index % len(colors)]
        if sweep >= 359.99:  # 整圆无法用单段弧表达，用两个半圆
            parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{outer:.1f}" fill="{color}" />')
        else:
            x1, y1 = _polar(cx, cy, outer, start)
            x2, y2 = _polar(cx, cy, outer, end)
            large = 1 if sweep > 180 else 0
            parts.append(
                f'<path d="M {cx:.1f} {cy:.1f} L {x1:.2f} {y1:.2f} '
                f'A {outer:.1f} {outer:.1f} 0 {large} 1 {x2:.2f} {y2:.2f} Z" fill="{color}" />'
            )
        pct = 100.0 * value / total
        mid = start + sweep / 2
        tx, ty = _polar(cx, cy, outer * 0.78, mid)
        # 第一个扇区的占比已经写在圆心，扇区内再标一次就是重复；太小的扇区也不标，免得压字
        if pct >= 8 and index > 0:
            parts.append(
                f'<text x="{tx:.1f}" y="{ty:.1f}" fill="#0d1117" font-size="11" font-weight="600" '
                f'text-anchor="middle">{pct:.1f}%</text>'
            )

    parts.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="{inner:.1f}" fill="{SVG_BG}" />')
    parts.append(
        f'<text x="{cx:.1f}" y="{cy - 2:.1f}" fill="{SVG_TEXT}" font-size="15" font-weight="600" '
        f'text-anchor="middle">{slices[0][1] / total * 100:.1f}%</text>'
    )
    parts.append(
        f'<text x="{cx:.1f}" y="{cy + 16:.1f}" fill="{SVG_MUTED}" font-size="10" '
        f'text-anchor="middle">{_esc(slices[0][0])}</text>'
    )

    for index, (label, value) in enumerate(slices):
        ly = height * 0.38 + index * 26
        color = colors[index % len(colors)]
        parts.append(f'<rect x="{width * 0.66:.1f}" y="{ly - 8:.1f}" width="9" height="9" rx="2" fill="{color}" />')
        parts.append(
            f'<text x="{width * 0.66 + 16:.1f}" y="{ly:.1f}" fill="{SVG_MUTED}" font-size="11">'
            f"{_esc(label)} {int(value)}（{100.0 * value / total:.1f}%）</text>"
        )
    parts.append("</svg>")
    return "".join(parts)


def _polar(cx: float, cy: float, radius: float, degrees: float) -> tuple[float, float]:
    radians = degrees * 3.141592653589793 / 180.0
    return cx + radius * _cos(radians), cy + radius * _sin(radians)


def _cos(value: float) -> float:
    import math

    return math.cos(value)


def _sin(value: float) -> float:
    import math

    return math.sin(value)


def _nice_max(value: float) -> float:
    """把轴顶取成 1/2/2.5/5 × 10^n 这种"好看"的数，刻度才不会出现 495/371 这种。

    442 → 500，285 → 300，9 → 10。留白由调用方另外乘 1.12 保证。
    """
    if value <= 0:
        return 1.0
    magnitude = 10 ** int(_floor_log10(value))
    for factor in (1.0, 1.2, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        candidate = magnitude * factor
        if candidate >= value:
            return candidate
    return magnitude * 10.0


def _floor_log10(value: float) -> float:
    import math

    return math.floor(math.log10(value))


def _svg_combo(
    categories: Sequence[str],
    counts: Sequence[float],
    rates: Sequence[float],
    *,
    title: str,
    subtitle: str,
    width: int = 720,
    height: int = 320,
) -> str:
    """柱（次数，左轴）+ 折线（占比%，右轴）。

    左轴按 count 归一，右轴按 rate 归一——两轴各自独立缩放，视觉上同高，
    所以坐标轴必须各自标刻度，否则读者会把两条曲线直接比高低。
    """
    left, right, top, bottom = 52, 46, 58, 44
    plot_w, plot_h = width - left - right, height - top - bottom
    # 轴顶取"好看"的数并留 12% 余量：否则最大值那根柱子会顶到边框，视觉上像被裁掉
    max_count = _nice_max(max(counts) if counts else 1.0) * 1.12
    max_rate = _nice_max(max(rates) if rates else 100.0) * 1.12
    step = plot_w / max(len(categories), 1)

    parts = [
        f'<svg viewBox="0 0 {width} {height}" width="100%" height="{height}" role="img" '
        f'xmlns="http://www.w3.org/2000/svg">',
        f'<text x="0" y="16" fill="{SVG_TEXT}" font-size="13" font-weight="600">{_esc(title)}</text>',
        f'<text x="0" y="34" fill="{SVG_MUTED}" font-size="11">{_esc(subtitle)}</text>',
    ]

    for tick in range(5):
        y = top + plot_h * tick / 4
        parts.append(
            f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" '
            f'stroke="{SVG_GRID}" stroke-dasharray="3 3" />'
        )
        parts.append(
            f'<text x="{left - 8}" y="{y + 4:.1f}" fill="{SVG_MUTED}" font-size="10" text-anchor="end">'
            f"{max_count * (4 - tick) / 4:.0f}</text>"
        )
        parts.append(
            f'<text x="{width - right + 8}" y="{y + 4:.1f}" fill="{SVG_MUTED}" font-size="10">'
            f"{max_rate * (4 - tick) / 4:.0f}%</text>"
        )

    bar_w = min(step * 0.46, 42)
    points: list[tuple[float, float]] = []
    for index, category in enumerate(categories):
        cx = left + step * (index + 0.5)
        count = counts[index] if index < len(counts) else 0
        rate = rates[index] if index < len(rates) else 0.0
        bar_h = plot_h * count / max_count
        parts.append(
            f'<rect x="{cx - bar_w / 2:.1f}" y="{top + plot_h - bar_h:.1f}" width="{bar_w:.1f}" '
            f'height="{bar_h:.1f}" rx="3" fill="{SVG_PALETTE[0]}" />'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{top + plot_h - bar_h - 6:.1f}" fill="{SVG_TEXT}" font-size="10" '
            f'text-anchor="middle">{int(count)}</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{height - 22}" fill="{SVG_MUTED}" font-size="10.5" '
            f'text-anchor="middle">{_esc(category)}</text>'
        )
        points.append((cx, top + plot_h - plot_h * rate / max_rate))

    if len(points) > 1:
        path = " ".join(f"{x:.1f},{y:.1f}" for x, y in points)
        parts.append(
            f'<polyline points="{path}" fill="none" stroke="{SVG_PALETTE[2]}" stroke-width="2" '
            f'stroke-linejoin="round" />'
        )
    for (px, py), rate in zip(points, rates, strict=False):
        parts.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="3.4" fill="{SVG_PALETTE[2]}" />')
        parts.append(
            f'<text x="{px:.1f}" y="{py - 8:.1f}" fill="{SVG_PALETTE[2]}" font-size="10" '
            f'text-anchor="middle">{rate:.1f}%</text>'
        )

    legend_y = height - 4
    parts.append(f'<rect x="{left}" y="{legend_y - 9}" width="9" height="9" rx="2" fill="{SVG_PALETTE[0]}" />')
    parts.append(f'<text x="{left + 15}" y="{legend_y}" fill="{SVG_MUTED}" font-size="10">次数（左轴）</text>')
    parts.append(f'<rect x="{left + 92}" y="{legend_y - 9}" width="9" height="9" rx="2" fill="{SVG_PALETTE[2]}" />')
    parts.append(f'<text x="{left + 107}" y="{legend_y}" fill="{SVG_MUTED}" font-size="10">占比%（右轴）</text>')
    parts.append("</svg>")
    return "".join(parts)


OFFLINE_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title}</title>
<style>
  :root {{ --bg:#0d1117; --panel:#141821; --border:#2a3140; --text:#e7ebf2; --muted:#8b94a7; --accent:#5b8cff; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:32px 20px 64px; background:var(--bg); color:var(--text);
         font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:960px; margin:0 auto; }}
  h1 {{ font-size:22px; margin:0 0 6px; }}
  .meta {{ color:var(--muted); font-size:12px; margin-bottom:28px; }}
  section {{ background:var(--panel); border:1px solid var(--border); border-radius:10px;
             padding:20px 22px; margin-bottom:18px; }}
  h2 {{ font-size:15px; margin:0 0 14px; color:var(--accent); }}
  .lead {{ margin:0 0 14px; }}
  table {{ width:100%; border-collapse:collapse; margin:10px 0 4px; font-size:13px; }}
  th,td {{ text-align:left; padding:7px 10px; border-bottom:1px solid var(--border); }}
  th {{ color:var(--muted); font-weight:500; }}
  td:not(:first-child) {{ font-variant-numeric:tabular-nums; }}
  .chart {{ margin-top:10px; }}
  .rule {{ background:#11151d; border-left:3px solid var(--accent); padding:12px 14px;
           border-radius:0 6px 6px 0; color:var(--muted); font-size:13px; }}
  .rule b {{ color:var(--text); }}
  ul {{ margin:8px 0 0; padding-left:20px; color:var(--muted); font-size:13px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{title}</h1>
  <div class="meta">数据源：{source} · 生成于 {generated} · 图表为内联 SVG，无外部依赖</div>

  <section>
    <h2>一、接入统计</h2>
    <p class="lead">尝试接入 <b>{attempt}</b> 次，成功 <b>{success}</b> 次，失败 <b>{fail}</b> 次，成功率 <b>{rate}%</b>。</p>
    <table><tr><th>指标</th><th>数值</th></tr>
      <tr><td>尝试接入次数</td><td>{attempt}</td></tr>
      <tr><td>成功次数</td><td>{success}</td></tr>
      <tr><td>失败次数</td><td>{fail}</td></tr>
      <tr><td>接入成功率</td><td>{rate}%</td></tr>
    </table>
    <div class="chart">{pie_svg}</div>
  </section>

  <section>
    <h2>二、接入时延统计</h2>
    <p class="lead">时延达标（≤15s）<b>{t1}</b> 次（{p1}%），高时延（15-50s] <b>{t2}</b> 次（{p2}%），
      超高时延（&gt;50s）<b>{t3}</b> 次（{p3}%），平均时延 <b>{avg}s</b>。</p>
    <table><tr><th>档位</th><th>次数</th><th>占比</th></tr>
      <tr><td>达标（≤15s）</td><td>{t1}</td><td>{p1}%</td></tr>
      <tr><td>高（15-50s]</td><td>{t2}</td><td>{p2}%</td></tr>
      <tr><td>超高（&gt;50s）</td><td>{t3}</td><td>{p3}%</td></tr>
      <tr><td>合计</td><td>{success}</td><td>100.0%</td></tr>
    </table>
    <div class="chart">{dist_svg}</div>
  </section>

  <section>
    <h2>三、高时延（&gt;15s）原因分析</h2>
    <p class="lead">高时延共 <b>{high}</b> 次，占成功接入 <b>{highpct}%</b>；占比最高的阶段是
      <b>{topname}</b>（{toppct}%）。</p>
    <table><tr><th>主因阶段</th><th>次数</th><th>占比</th></tr>{causerows}
      <tr><td>合计</td><td>{high}</td><td>100.0%</td></tr>
    </table>
    <div class="chart">{cause_svg}</div>
    <p class="rule"><b>主因判定规则</b>：当接入总时延超过 15 秒时，逐阶段比对各阶段是否超出该阶段的
      时延基准；对超出基准的阶段计算「时延超出基准值的比例」=(阶段时延−基准)/基准，
      取超出比例最大的阶段作为本次高时延的主因。<br />本次基准：{baseline_label}（{base_text}）。</p>
  </section>

  <section>
    <h2>四、口径说明</h2>
    <ul>{notes}</ul>
  </section>
</div>
</body>
</html>
"""


def write_offline_html(stats: Stats, path: Path, *, title: str, source: str, notes: list[str]) -> Path:
    """生成零依赖单文件 HTML：图表是内联 SVG，断网/无 JS 都能看。"""
    top = stats.causes[0] if stats.causes else ("search", 0, 0.0)
    baseline_label = "固定阈值" if stats.baselines == STAGE_FIXED_MS else "各阶段时延中位数（P50）"
    base_text = "、".join(f"{STAGE_LABELS[name]} {_secs(stats.baselines[name])}" for name in STAGES)
    rows = "".join(
        f"<tr><td>{STAGE_LABELS[name]}</td><td>{count}</td><td>{rate}%</td></tr>"
        for name, count, rate in stats.causes
    )
    html = OFFLINE_TEMPLATE.format(
        title=_esc(title),
        source=_esc(source),
        generated=f"{datetime.now():%Y-%m-%d %H:%M}",
        attempt=stats.attempt,
        success=stats.success,
        fail=stats.fail,
        rate=stats.rate,
        t1=stats.tiers[0], t2=stats.tiers[1], t3=stats.tiers[2],
        p1=stats.tier_pcts[0], p2=stats.tier_pcts[1], p3=stats.tier_pcts[2],
        avg=stats.avg_s,
        high=stats.high, highpct=stats.high_pct,
        topname=STAGE_LABELS[top[0]], toppct=top[2],
        causerows=rows,
        baseline_label=baseline_label,
        base_text=base_text,
        notes="".join(f"<li>{_esc(note)}</li>" for note in notes),
        pie_svg=_svg_pie(
            [("成功", float(stats.success)), ("失败", float(stats.fail))],
            title="接入成功率",
            subtitle=f"尝试 {stats.attempt} 次 · 成功 {stats.success} 次 · 失败 {stats.fail} 次",
        ),
        dist_svg=_svg_combo(
            list(TIER_LABELS),
            [float(value) for value in stats.tiers],
            [float(value) for value in stats.tier_pcts],
            title="接入时延分布",
            subtitle=f"成功接入 {stats.success} 次 · 柱=次数，折线=占比% · 平均 {stats.avg_s}s",
        ),
        cause_svg=_svg_combo(
            [STAGE_LABELS[name] for name, _, _ in stats.causes],
            [float(count) for _, count, _ in stats.causes],
            [float(rate) for _, _, rate in stats.causes],
            title="高时延(>15s)主因分布",
            subtitle=f"高时延 {stats.high} 次 · 柱=次数，折线=占比%",
        ),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{title}</title>
<script src="https://cdn.jsdelivr.net/npm/echarts@5/dist/echarts.min.js"></script>
<style>
  :root {{ --bg:#0d1117; --panel:#141821; --border:#2a3140; --text:#e7ebf2; --muted:#8b94a7; --accent:#5b8cff; }}
  * {{ box-sizing: border-box; }}
  body {{ margin:0; padding:32px 20px 64px; background:var(--bg); color:var(--text);
         font:14px/1.7 -apple-system,"Segoe UI","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:960px; margin:0 auto; }}
  h1 {{ font-size:22px; margin:0 0 6px; }}
  .meta {{ color:var(--muted); font-size:12px; margin-bottom:28px; }}
  section {{ background:var(--panel); border:1px solid var(--border); border-radius:10px;
             padding:20px 22px; margin-bottom:18px; }}
  h2 {{ font-size:15px; margin:0 0 14px; color:var(--accent); }}
  .lead {{ margin:0 0 14px; }}
  table {{ width:100%; border-collapse:collapse; margin:10px 0 4px; font-size:13px; }}
  th,td {{ text-align:left; padding:7px 10px; border-bottom:1px solid var(--border); }}
  th {{ color:var(--muted); font-weight:500; }}
  td:not(:first-child) {{ font-variant-numeric:tabular-nums; }}
  .chart {{ width:100%; height:340px; margin-top:8px; }}
  .rule {{ background:#11151d; border-left:3px solid var(--accent); padding:12px 14px;
           border-radius:0 6px 6px 0; color:var(--muted); font-size:13px; }}
  .rule b {{ color:var(--text); }}
  ul {{ margin:8px 0 0; padding-left:20px; color:var(--muted); font-size:13px; }}
</style>
</head>
<body>
<div class="wrap">
  <h1>{title}</h1>
  <div class="meta">数据源：{source} · 生成于 {generated}</div>

  <section>
    <h2>一、接入统计</h2>
    <p class="lead">尝试接入 <b>{attempt}</b> 次，成功 <b>{success}</b> 次，失败 <b>{fail}</b> 次，成功率 <b>{rate}%</b>。</p>
    <table><tr><th>指标</th><th>数值</th></tr>
      <tr><td>尝试接入次数</td><td>{attempt}</td></tr>
      <tr><td>成功次数</td><td>{success}</td></tr>
      <tr><td>失败次数</td><td>{fail}</td></tr>
      <tr><td>接入成功率</td><td>{rate}%</td></tr>
    </table>
    <div id="c1" class="chart"></div>
  </section>

  <section>
    <h2>二、接入时延统计</h2>
    <p class="lead">时延达标（≤15s）<b>{t1}</b> 次（{p1}%），高时延（15-50s] <b>{t2}</b> 次（{p2}%），
      超高时延（&gt;50s）<b>{t3}</b> 次（{p3}%），平均时延 <b>{avg}s</b>。</p>
    <table><tr><th>档位</th><th>次数</th><th>占比</th></tr>
      <tr><td>达标（≤15s）</td><td>{t1}</td><td>{p1}%</td></tr>
      <tr><td>高（15-50s]</td><td>{t2}</td><td>{p2}%</td></tr>
      <tr><td>超高（&gt;50s）</td><td>{t3}</td><td>{p3}%</td></tr>
      <tr><td>合计</td><td>{success}</td><td>100.0%</td></tr>
    </table>
    <div id="c2" class="chart"></div>
  </section>

  <section>
    <h2>三、高时延（&gt;15s）原因分析</h2>
    <p class="lead">高时延共 <b>{high}</b> 次，占成功接入 <b>{highpct}%</b>；占比最高的阶段是
      <b>{topname}</b>（{toppct}%）。</p>
    <table><tr><th>主因阶段</th><th>次数</th><th>占比</th></tr>{causerows}
      <tr><td>合计</td><td>{high}</td><td>100.0%</td></tr>
    </table>
    <div id="c3" class="chart"></div>
    <p class="rule"><b>主因判定规则</b>：当接入总时延超过 15 秒时，逐阶段比对各阶段是否超出该阶段的
      时延基准；对超出基准的阶段计算「时延超出基准值的比例」=(阶段时延−基准)/基准，
      取超出比例最大的阶段作为本次高时延的主因。<br />本次基准：{baseline_label}（{base_text}）。</p>
  </section>

  <section>
    <h2>四、口径说明</h2>
    <ul>{notes}</ul>
  </section>
</div>
<script>
const P = ["#5b8cff","#4dc9a0","#e5a06a","#c792ea","#9ecb8a","#e06c75","#56b6c2","#d19a66"];
const AX = {{ axisLine: {{ lineStyle: {{ color: "#2a3140" }} }}, axisLabel: {{ color: "#8b94a7" }} }};
const BASE = {{ backgroundColor: "transparent", color: P, textStyle: {{ color: "#e7ebf2" }},
  tooltip: {{ backgroundColor: "#141821", borderColor: "#2a3140", textStyle: {{ color: "#e7ebf2" }} }} }};
echarts.init(document.getElementById("c1")).setOption(Object.assign({{}}, BASE, {{
  tooltip: Object.assign({{ trigger: "item" }}, BASE.tooltip),
  legend: {{ bottom: 0, textStyle: {{ color: "#8b94a7" }} }},
  series: [{{ type: "pie", radius: ["45%","68%"], center: ["50%","46%"],
    itemStyle: {{ borderColor: "#141821", borderWidth: 2 }},
    label: {{ color: "#e7ebf2", formatter: "{{b}} {{d}}%" }}, data: {pie_data} }}]
}}));
function combo(id, cats, counts, rates) {{
  echarts.init(document.getElementById(id)).setOption(Object.assign({{}}, BASE, {{
    tooltip: Object.assign({{ trigger: "axis" }}, BASE.tooltip),
    legend: {{ top: 0, textStyle: {{ color: "#8b94a7" }} }},
    grid: {{ left: 8, right: 8, top: 44, bottom: 8, containLabel: true }},
    xAxis: Object.assign({{ type: "category", data: cats }}, AX),
    yAxis: [
      Object.assign({{ type: "value", name: "次数", splitLine: {{ lineStyle: {{ color: "#232a36", type: "dashed" }} }} }}, AX),
      Object.assign({{ type: "value", name: "占比%", splitLine: {{ show: false }} }}, AX)
    ],
    series: [
      {{ type: "bar", name: "次数", data: counts, barMaxWidth: 28, itemStyle: {{ borderRadius: [3,3,0,0] }} }},
      {{ type: "line", name: "占比%", yAxisIndex: 1, data: rates, smooth: true, symbolSize: 6 }}
    ]
  }}));
}}
combo("c2", {tier_cats}, {tier_counts}, {tier_rates});
combo("c3", {cause_cats}, {cause_counts}, {cause_rates});
</script>
</body>
</html>
"""


def write_html(stats: Stats, path: Path, *, title: str, source: str, notes: list[str]) -> Path:
    top = stats.causes[0] if stats.causes else ("search", 0, 0.0)
    baseline_label = "固定阈值" if stats.baselines == STAGE_FIXED_MS else "各阶段时延中位数（P50）"
    base_text = "、".join(f"{STAGE_LABELS[name]} {_secs(stats.baselines[name])}" for name in STAGES)
    rows = "".join(
        f"<tr><td>{STAGE_LABELS[name]}</td><td>{count}</td><td>{rate}%</td></tr>"
        for name, count, rate in stats.causes
    )
    html = HTML_TEMPLATE.format(
        title=title,
        source=source,
        generated=f"{datetime.now():%Y-%m-%d %H:%M}",
        attempt=stats.attempt,
        success=stats.success,
        fail=stats.fail,
        rate=stats.rate,
        t1=stats.tiers[0], t2=stats.tiers[1], t3=stats.tiers[2],
        p1=stats.tier_pcts[0], p2=stats.tier_pcts[1], p3=stats.tier_pcts[2],
        avg=stats.avg_s,
        high=stats.high, highpct=stats.high_pct,
        topname=STAGE_LABELS[top[0]], toppct=top[2],
        causerows=rows,
        baseline_label=baseline_label,
        base_text=base_text,
        notes="".join(f"<li>{note}</li>" for note in notes),
        pie_data=json.dumps(
            [{"name": "成功", "value": stats.success}, {"name": "失败", "value": stats.fail}], ensure_ascii=False
        ),
        tier_cats=json.dumps(list(TIER_LABELS), ensure_ascii=False),
        tier_counts=json.dumps(stats.tiers),
        tier_rates=json.dumps(stats.tier_pcts),
        cause_cats=json.dumps([STAGE_LABELS[name] for name, _, _ in stats.causes], ensure_ascii=False),
        cause_counts=json.dumps([count for _, count, _ in stats.causes]),
        cause_rates=json.dumps([rate for _, _, rate in stats.causes]),
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


# --------------------------------------------------------------------------- 入口


def parse_args(argv: Iterable[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="接入时延分析报告生成器")
    parser.add_argument("--input", nargs="+", required=True, help="xlsx / json / csv / parquet，可多个")
    parser.add_argument("--emit", choices=("spec", "html", "offline", "both"), default="spec")
    parser.add_argument("--spec-dir", default="/sandbox/out", help="chart.json 输出目录")
    parser.add_argument("--md", default="", help="Markdown 报告输出路径（空则不写）")
    parser.add_argument(
        "--out",
        default="",
        help="HTML 输出路径（--emit html/offline/both 时必填）",
    )
    parser.add_argument("--title", default="接入时延分析", help="报告标题")
    parser.add_argument("--baseline", choices=("p50", "fixed"), default="p50", help="阶段时延基准来源")
    parser.add_argument("--dedupe", choices=("auto", "on", "off"), default="auto", help="整行去重策略")
    parser.add_argument("--source-label", default="", help="覆盖报告里的数据源描述")
    return parser.parse_args(argv)


def main(argv: Iterable[str] | None = None) -> int:
    args = parse_args(argv)
    paths = [Path(item) for item in args.input]
    records, raw_total, labels = load_records(paths, dedupe=args.dedupe)
    if not records:
        raise SystemExit("没有读到任何接入记录，请检查数据文件与字段名")

    stats = compute(records, baseline=args.baseline)
    source = args.source_label or (
        f"{'、'.join(labels)} · 读入 {raw_total} 条 · 分析 {stats.attempt} 条"
        if len(labels) > 1
        else f"{labels[0]} · 分析 {stats.attempt} 条"
    )

    notes = [
        f"样本：{'、'.join(labels)}，读入 {raw_total} 条，整行去重后 {stats.attempt} 条。",
        "时延分档按总时延判定，括号不含上限；单位毫秒，展示换算为秒（保留 1 位小数）。",
        f"失败 {stats.fail} 条无有效总时延，计入成功率分母，不计入时延统计分母。",
        f"占比分母：第二节为成功接入 {stats.success} 次，第三节为高时延 {stats.high} 次。",
    ]

    written: list[Path] = []
    if args.emit in {"spec", "both"}:
        written += write_specs(build_chart_specs(stats, source), Path(args.spec_dir))
    if args.emit in {"html", "both"}:
        if not args.out:
            raise SystemExit("--emit html/both 时必须给 --out")
        written.append(write_html(stats, Path(args.out), title=args.title, source=source, notes=notes))
    if args.emit == "offline":
        if not args.out:
            raise SystemExit("--emit offline 时必须给 --out")
        written.append(write_offline_html(stats, Path(args.out), title=args.title, source=source, notes=notes))

    report = build_report(
        stats,
        title=args.title,
        source=source,
        baseline=args.baseline,
        raw_total=raw_total,
        labels=labels,
        dedupe=args.dedupe,
        with_placeholders=True,
    )
    if args.md:
        md_path = Path(args.md)
        md_path.parent.mkdir(parents=True, exist_ok=True)
        md_path.write_text(
            build_report(
                stats,
                title=args.title,
                source=source,
                baseline=args.baseline,
                raw_total=raw_total,
                labels=labels,
                dedupe=args.dedupe,
                with_placeholders=False,
            ),
            encoding="utf-8",
        )
        written.append(md_path)

    summary = {
        "attempt": stats.attempt,
        "success": stats.success,
        "fail": stats.fail,
        "success_rate": stats.rate,
        "tiers": {"le15": stats.tiers[0], "m15_50": stats.tiers[1], "gt50": stats.tiers[2]},
        "tier_pct": {"le15": stats.tier_pcts[0], "m15_50": stats.tier_pcts[1], "gt50": stats.tier_pcts[2]},
        "avg_s": stats.avg_s,
        "high": stats.high,
        "high_pct": stats.high_pct,
        "baseline": {name: round(stats.baselines[name] / 1000.0, 1) for name in STAGES},
        "cause": {name: count for name, count, _ in stats.causes},
        "cause_pct": {name: rate for name, _, rate in stats.causes},
        "chart_engine": "ai-to-echarts",
        "charts": 3,
    }

    print(f"[access-latency-report] 数据源：{source}")
    print(f"[access-latency-report] 产物：{', '.join(str(path) for path in written)}")
    print("===== 报告正文（可直接作为回答，[[chart:]] 会被前端替换成图）=====")
    print(report)
    print("SUMMARY " + json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
