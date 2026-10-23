"""SQL 限额与结果渲染：纯函数，无 IO，方便单测。

这里的 ``cap_sql`` 是**唯一可靠**的行数控制手段。
实测 clickhouse-connect 的 ``query_limit`` 参数只对"没有自带 LIMIT"的查询生效
（``SELECT ... LIMIT 1000`` 配 ``query_limit=5`` 仍返回 1000 行），
所以不能依赖它兜底——必须自己包一层 LIMIT。
"""

from __future__ import annotations

import re
from typing import Any

# 这些语句不返回数据集，包 LIMIT 反而会语法错
PASSTHROUGH_KEYWORDS = ("describe", "desc", "explain", "show", "exists", "use", "set")

# 这些写法能绕过行数控制或把结果写到库端，直接拒绝
FORBIDDEN_PATTERNS = (
    (re.compile(r"\binto\s+outfile\b", re.IGNORECASE), "INTO OUTFILE 会把结果写到服务端文件，不允许"),
    (re.compile(r"\bformat\s+\w+", re.IGNORECASE), "FORMAT 子句会改变返回形态，无法做行数控制，请去掉"),
)

MAX_COLUMNS = 20
MAX_CELL_CHARS = 60


class SqlRejected(ValueError):
    """SQL 被 guard 拒绝，原因要原样回给模型。"""


def _strip_leading_noise(sql: str) -> str:
    """去掉开头空白与注释，用于判断首关键字。"""
    text = sql.lstrip()
    while True:
        if text.startswith("--"):
            newline = text.find("\n")
            if newline < 0:
                return ""
            text = text[newline + 1 :].lstrip()
            continue
        if text.startswith("/*"):
            end = text.find("*/")
            if end < 0:
                return ""
            text = text[end + 2 :].lstrip()
            continue
        return text


def first_keyword(sql: str) -> str:
    head = _strip_leading_noise(sql)
    match = re.match(r"[A-Za-z_]+", head)
    return match.group(0).lower() if match else ""


def _strip_trailing(sql: str) -> str:
    """去掉尾部空白与分号（包进子查询时必须去掉）。"""
    text = sql.rstrip()
    while text.endswith(";"):
        text = text[:-1].rstrip()
    return text


def cap_sql(sql: str, limit: int) -> tuple[str, bool]:
    """给查询加上行数上限，返回 ``(可执行 SQL, 是否被包裹)``。

    包裹形式 ``SELECT * FROM (原查询) AS _cap LIMIT n+1``：
    多取一行是为了判断"是否还有更多"，以便告诉模型结果被截断了。
    实测可叠加到本身带 LIMIT 的查询上，不会报错。
    """
    if not sql or not sql.strip():
        raise SqlRejected("SQL 为空")

    for pattern, reason in FORBIDDEN_PATTERNS:
        if pattern.search(sql):
            raise SqlRejected(reason)

    keyword = first_keyword(sql)
    if keyword in PASSTHROUGH_KEYWORDS:
        return _strip_trailing(sql), False
    if keyword not in {"select", "with"}:
        raise SqlRejected(
            f"只允许 SELECT / WITH 查询（收到 {keyword or '空语句'}）。"
            "写入与 DDL 由数据库账号权限控制，本工具只读。"
        )

    body = _strip_trailing(sql)
    return f"SELECT * FROM (\n{body}\n) AS _cap LIMIT {limit + 1}", True


def validate_export_sql(sql: str) -> str:
    """导出用的校验：只做安全性检查，**不加 LIMIT**（导出就是要全量）。"""
    if not sql or not sql.strip():
        raise SqlRejected("SQL 为空")

    for pattern, reason in FORBIDDEN_PATTERNS:
        if pattern.search(sql):
            raise SqlRejected(reason)

    keyword = first_keyword(sql)
    if keyword not in {"select", "with"}:
        raise SqlRejected(
            f"导出只支持 SELECT / WITH 查询（收到 {keyword or '空语句'}）。"
            "要导出某张表的全量，请写 `SELECT * FROM 库.表`。"
        )
    return _strip_trailing(sql)


def _cell(value: Any) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        # 数字不加引号：模型据此判断能否直接参与算术
        return f"{value:.6g}" if isinstance(value, float) else str(value)
    text = str(value)
    if len(text) > MAX_CELL_CHARS:
        return text[:MAX_CELL_CHARS] + "…"
    # 字符串加引号：device_id 这类"看起来像数字的 ID"若不加引号，
    # 模型会误当整数去算平均/求和，得出无意义结论
    return "'" + text.replace("\n", " ").replace("\t", " ") + "'"


def render_table(columns: list[str], rows: list[tuple[Any, ...]], *, keep: int) -> str:
    """渲染成等宽文本表格。

    为什么不用 JSON：每行都要重复键名，200 行 × 10 列约 3 倍 token。
    """
    shown_rows = rows[:keep]
    shown_cols = columns[:MAX_COLUMNS]
    col_index = list(range(len(shown_cols)))

    body = [[_cell(row[i] if i < len(row) else None) for i in col_index] for row in shown_rows]

    widths = []
    for pos, name in enumerate(shown_cols):
        width = len(name)
        for line in body:
            width = max(width, len(line[pos]))
        widths.append(min(width, MAX_CELL_CHARS))

    def fmt(values: list[str]) -> str:
        return "  ".join(value.ljust(widths[i]) for i, value in enumerate(values)).rstrip()

    lines = [fmt(shown_cols), fmt(["-" * w for w in widths])]
    lines.extend(fmt(line) for line in body)

    if len(columns) > MAX_COLUMNS:
        lines.append(f"（共 {len(columns)} 列，仅显示前 {MAX_COLUMNS} 列；请只 SELECT 需要的列）")
    lines.append("（字符串带单引号，数字不带；NULL 表示空值）")
    return "\n".join(lines)


def render_result_text(
    *,
    tool: str,
    elapsed_ms: int,
    columns: list[str],
    rows: list[tuple[Any, ...]],
    max_rows: int,
    max_chars: int,
    extra_note: str = "",
) -> str:
    """把查询结果渲染成稳定协议（仿 tools/execute.py 的 render_result）。"""
    truncated = len(rows) > max_rows
    # rows 里可能多取了 1 行（cap_sql 的 +1 探针），显示时按真实返回行数-1 说明
    if truncated:
        header = f"[{tool}] 成功 · {elapsed_ms} ms · 返回 ≥{max_rows} 行，已截断为 {max_rows} 行"
    else:
        header = f"[{tool}] 成功 · {elapsed_ms} ms · 返回 {len(rows)} 行"

    parts = [header, "── 结果 ──"]
    if not rows:
        parts.append("（空结果）确认 WHERE 条件与库名/表名是否正确。")
    else:
        parts.append(render_table(columns, rows, keep=max_rows))

    text = "\n".join(parts)

    if len(text) > max_chars:
        omitted = len(text) - max_chars
        text = text[:max_chars] + f"\n…[已省略 {omitted} 字符，列过多或单元格过长]…"
        parts_note = "结果按字符数截断，请只 SELECT 需要的列。"
    else:
        parts_note = ""

    notes = [n for n in (extra_note, parts_note) if n]
    if truncated or notes:
        text += "\n── 下一步 ──"
        if truncated:
            text += (
                f"\n1) 结果已截断，不要据此算总计或排名；先用 WHERE / GROUP BY 把结果压到 ≤{max_rows} 行再查。"
                "\n2) 需要全量明细 → 调 ch_export_query 导出 parquet，再用 run_python 分析。"
            )
        for note in notes:
            text += f"\n- {note}"
    return text


def truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"\n…[已省略 {len(text) - limit} 字符]…"
