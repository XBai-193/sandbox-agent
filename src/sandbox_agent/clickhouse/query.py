"""取数与类型还原：把网关返回的 JSON 变成渲染/落盘能用的形态。

为什么必须做类型还原：db-hub 用 JSON 承载结果，ClickHouse 的 ``Decimal`` / ``Int64``
会被序列化成**字符串**（实测 ``sales_amount`` → ``"812.71"``），而 ``String`` 类型的纯数字
编号（如 ``device_id``）必须保持字符串。**只看值区分不了两者**，所以先 ``DESCRIBE``
拿列类型，再按类型还原。

为什么不缓存 DESCRIBE：查询是一轮几次的量级，每条多一次轻量元数据调用
（不扫数据）远比重连或猜类型便宜；猜错的代价是模型拿字符串去做算术。
"""

from __future__ import annotations

import logging
import re
from typing import Any

from .mcp import SqlGateway

logger = logging.getLogger(__name__)

_INT_TYPES = frozenset({"Int8", "Int16", "Int32", "Int64", "UInt8", "UInt16", "UInt32", "UInt64"})
_FLOAT_TYPES = frozenset({"Float32", "Float64"})
_DATETIME_TYPES = frozenset({"Date", "Date32", "DateTime", "DateTime64"})
# 128/256 位整数在 pandas 里没有原生 dtype，转 float 会丢精度 → 以字符串保真
_STRING_PASSTHROUGH = frozenset({"Int128", "Int256", "UInt128", "UInt256"})


def _strip_wrapper(ch_type: str, name: str) -> str:
    prefix = f"{name}("
    text = ch_type.strip()
    while text.startswith(prefix) and text.endswith(")"):
        text = text[len(prefix) : -1].strip()
    return text


def classify_type(ch_type: str | None) -> str:
    """把 ClickHouse 类型归成 ``int`` / ``float`` / ``datetime`` / ``string`` / ``unknown``。"""
    text = (ch_type or "").strip()
    if not text:
        return "unknown"
    text = _strip_wrapper(text, "Nullable")
    text = _strip_wrapper(text, "LowCardinality")
    base = re.sub(r"\(.*$", "", text).strip()
    if base in _INT_TYPES:
        return "int"
    if base in _FLOAT_TYPES or base == "Decimal":
        return "float"
    if base in _DATETIME_TYPES:
        return "datetime"
    if base in _STRING_PASSTHROUGH:
        return "string"
    # String / FixedString / Enum / UUID / IPv4 / IPv6 等：一律按字符串（保真优先）
    return "string" if base else "unknown"


def normalize_payload(payload: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
    """把各种网关返回形态统一成 ``(列名, 行字典列表)``。

    主形态（db-hub）：``{"data": {"statements": [{"rows": [{...}], "columns": [...]}]}}``；
    兼容 ``{"rows": [...]}`` 这种更朴素的网关。
    """
    data = payload.get("data")
    statements = data.get("statements") if isinstance(data, dict) else None
    if isinstance(statements, list) and statements:
        last = statements[-1]
        if isinstance(last, dict) and isinstance(last.get("rows"), list):
            return _normalize_rows(last["rows"], last.get("columns"))
    rows = payload.get("rows")
    if isinstance(rows, list):
        return _normalize_rows(rows, payload.get("columns"))
    return [], []


def _normalize_rows(rows: list[Any], columns: Any) -> tuple[list[str], list[dict[str, Any]]]:
    if rows and isinstance(rows[0], dict):
        names: list[str] = []
        for row in rows:
            for key in row:
                if key not in names:
                    names.append(str(key))
        return names, [dict(row) for row in rows]

    if isinstance(columns, list) and columns:
        names = [str(name) for name in columns]
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, (list, tuple)):
                out.append({name: (row[index] if index < len(row) else None) for index, name in enumerate(names)})
            elif isinstance(row, dict):
                out.append(row)
        return names, out

    if not rows:
        return [], []
    # 只有列表行、又没有列名：无法安全还原，交给调用方当成空结果
    return [], []


def describe_types(gateway: SqlGateway, sql: str, *, timeout: float) -> dict[str, str]:
    """``DESCRIBE (<sql>)`` → ``{列名: ClickHouse 类型}``；失败返回空表（不阻断主查询）。"""
    try:
        payload = gateway.call(
            gateway.config.tool_query,
            {"sql": f"DESCRIBE ({sql})"},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 类型信息是增强项，失败不该毁掉查询
        logger.debug("DESCRIBE 失败，跳过类型还原：%s", exc)
        return {}

    _columns, rows = normalize_payload(payload)
    types: dict[str, str] = {}
    for row in rows:
        name = row.get("name") or row.get("column_name")
        ch_type = row.get("type") or row.get("column_type")
        if name and ch_type:
            types[str(name)] = str(ch_type)
    return types


def count_rows(gateway: SqlGateway, sql: str, *, timeout: float) -> int:
    """精确总行数：``SELECT count() AS _rows FROM (<sql>)``。"""
    payload = gateway.call(
        gateway.config.tool_query,
        {"sql": f"SELECT count() AS _rows FROM (\n{sql}\n) AS _exp"},
        timeout=timeout,
    )
    _columns, rows = normalize_payload(payload)
    if not rows:
        return 0
    value = rows[0].get("_rows")
    if value is None and rows[0]:
        value = next(iter(rows[0].values()))
    try:
        return max(int(value), 0)
    except (TypeError, ValueError):
        return 0


def estimate_rows(gateway: SqlGateway, sql: str, *, timeout: float) -> int:
    """``EXPLAIN ESTIMATE`` 预估扫描行数；失败返回 0（不阻断导出）。"""
    try:
        payload = gateway.call(
            gateway.config.tool_query,
            {"sql": f"EXPLAIN ESTIMATE {sql}"},
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 预估失败不该阻断导出
        logger.debug("EXPLAIN ESTIMATE 失败，跳过预估：%s", exc)
        return 0

    _columns, rows = normalize_payload(payload)
    total = 0
    for row in rows:
        # 返回形如 {database, table, parts, rows, marks}
        value = row.get("rows")
        if isinstance(value, int) and value > total:
            total = value
    return total


def fetch_page(
    gateway: SqlGateway,
    sql: str,
    *,
    limit: int,
    offset: int,
    timeout: float,
) -> tuple[list[str], list[dict[str, Any]]]:
    """分页取一段明细。外层包一层是为了不改写用户的 SQL（尤其是自带的 ORDER BY / LIMIT）。"""
    query = f"SELECT * FROM (\n{sql}\n) AS _exp LIMIT {int(limit)} OFFSET {int(offset)}"
    payload = gateway.call(gateway.config.tool_query, {"sql": query}, timeout=timeout)
    return normalize_payload(payload)


def to_int(value: Any) -> Any:
    """尽可能转成 int；转不了就原样返回（保真优先，不抛异常）。"""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else value
    if isinstance(value, str):
        text = value.strip()
        try:
            return int(text)
        except ValueError:
            return value
    return value


def to_float(value: Any) -> Any:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip())
        except ValueError:
            return value
    return value


def render_value(value: Any, ch_type: str | None) -> Any:
    """按列类型还原成"能直接参与算术"的值，供文本表格渲染。

    ``datetime`` 保持字符串：旧实现（driver）给的是 ``date`` 对象、渲染后同样带引号，
    模型据此知道不是数字；导出时再统一转成 pandas 时间类型。
    """
    if value is None:
        return None
    kind = classify_type(ch_type)
    if kind == "int":
        return to_int(value)
    if kind == "float":
        return to_float(value)
    if kind == "string":
        return value if isinstance(value, str) else str(value)
    return value


def render_rows(rows: list[dict[str, Any]], columns: list[str], types: dict[str, str]) -> list[tuple[Any, ...]]:
    """把行字典摊成按列顺序的元组，交给 ``guard.render_table``。"""
    return [tuple(render_value(row.get(column), types.get(column)) for column in columns) for row in rows]
