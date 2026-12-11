"""SQL 限额与结果渲染：纯函数，无 IO，方便单测。

这里的 ``cap_sql`` 是**唯一可靠**的行数控制手段（网关没有 ``query_limit`` 这类兜底），
而 :func:`ensure_single_statement` 是**唯一**的语句数控制手段：
db-hub 的 ``execute_sql`` 支持 ``;`` 分隔的多语句，只看首关键字会让
``SELECT 1; DROP TABLE x`` 直接通过——所有入口都必须先过这一关。

再强调一次（ADR-004）：这不是安全边界，只是把明显危险的写法挡在网关之前。
真正的隔离在容器；数据库侧的只读应由网关使用只读账号兜底。
"""

from __future__ import annotations

import re
from typing import Any

# 这些语句不返回数据集，包 LIMIT 反而会语法错。
# 刻意不含 use / set：前者能改默认库、后者能覆盖服务端限额，没有放行的必要
PASSTHROUGH_KEYWORDS = ("describe", "desc", "explain", "show", "exists")

# 这些写法能绕过行数控制、把结果写到库端，或从网关宿主读/连外部资源，直接拒绝
FORBIDDEN_PATTERNS = (
    (re.compile(r"\binto\s+outfile\b", re.IGNORECASE), "INTO OUTFILE 会把结果写到服务端文件，不允许"),
    (re.compile(r"\bformat\s+\w+", re.IGNORECASE), "FORMAT 子句会改变返回形态，无法做行数控制，请去掉"),
    (
        re.compile(r"\bsettings\b", re.IGNORECASE),
        "SETTINGS 子句能覆盖服务端限额（如 max_execution_time / max_memory_usage），不允许",
    ),
    (
        re.compile(
            r"\b(?:file|url|remote|remotesecure|mysql|postgresql|jdbc|odbc|s3|hdfs|"
            r"azureblobstorage|gcs)\s*\(",
            re.IGNORECASE,
        ),
        "外部表函数（file/url/remote/s3/…）会从网关宿主读文件或发起网络请求，不允许",
    ),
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


def _mask(sql: str) -> str:
    """把注释与字符串/标识符字面量抹成空格，供关键字与分号扫描。

    只用于分析，执行/包裹的永远是原 SQL：否则 ``WHERE note = 'a;b'`` 会被当成两条语句。
    """
    out: list[str] = []
    index = 0
    length = len(sql)
    while index < length:
        char = sql[index]
        if char in ("'", '"', "`"):
            quote = char
            out.append(" ")
            index += 1
            while index < length:
                current = sql[index]
                if current == "\\" and quote != "`":
                    index += 2
                    continue
                if current == quote:
                    if index + 1 < length and sql[index + 1] == quote:
                        index += 2
                        continue
                    index += 1
                    break
                index += 1
            continue
        if char == "-" and sql.startswith("--", index):
            newline = sql.find("\n", index)
            index = length if newline < 0 else newline + 1
            out.append(" ")
            continue
        if char == "/" and sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            index = length if end < 0 else end + 2
            out.append(" ")
            continue
        out.append(char)
        index += 1
    return "".join(out)


def ensure_single_statement(sql: str) -> str:
    """只允许一条语句，返回原 SQL（便于链式调用）。

    为什么必须做：db-hub 的 ``execute_sql`` 会把 ``;`` 分隔的语句全部执行，
    而 guard 只检查首个关键字——``SELECT 1; DROP TABLE x`` 会原样通过。
    """
    masked = _mask(sql)
    body = masked.rstrip()
    while body.endswith(";"):
        body = body[:-1].rstrip()
    if ";" in body:
        raise SqlRejected(
            "只允许一条 SQL 语句（检测到语句分隔符 `;`）。"
            "本工具一次只执行一条查询；DDL/DML 与多语句一律拒绝。"
        )
    return sql


def _check_forbidden(sql: str) -> None:
    masked = _mask(sql)
    for pattern, reason in FORBIDDEN_PATTERNS:
        if pattern.search(masked):
            raise SqlRejected(reason)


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

    ensure_single_statement(sql)
    _check_forbidden(sql)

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

    ensure_single_statement(sql)
    _check_forbidden(sql)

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
