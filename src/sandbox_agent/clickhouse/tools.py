"""ClickHouse 工具：3 个，统一 ch_ 前缀。

数据经宿主 MCP 网关（默认 db-hub-mcp）代取，容器里既没有数据库驱动也没有网络。
工具名、参数名与成功文案前缀都保持不变——前端标签、SSE 摘要与轨迹字段都按名字匹配，
换传输层不该影响它们。

为什么只有 3 个：列库用 ``search_objects(object_type="schema")`` 就能覆盖，不值得占一个
工具槽位；"跑 SQL" 与 "导出全量" 语义差别足够大，值得分开（前者受行数上限，后者落 parquet）。
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Annotated, Any

from langchain_core.tools import tool

from .config import McpConfig
from .errors import explain_clickhouse_error
from .export import ExportRejected, export_parquet
from .guard import SqlRejected, cap_sql, render_result_text, truncate, validate_export_sql
from .mcp import McpGateway, SqlGateway
from .query import describe_types, normalize_payload, render_rows

if TYPE_CHECKING:
    from ..session import Session

logger = logging.getLogger(__name__)

LIST_DESCRIPTION = """\\
列出 ClickHouse 的库与表：库名、表名、行数、列名与类型。\\
写查询前先调用一次，确认库名、表名与列名——不要凭猜测写 SQL。

参数：
- database 留空：列出所有可用库。
- database 填库名：列出该库的表与列。

何时不要使用：已经知道表结构、只是在验证数据时。
"""

QUERY_DESCRIPTION = """\\
在 ClickHouse 上执行**只读** SQL 查询，返回文本表格。用于统计、聚合、抽样、看 schema。

限制（宿主校验，绕不过去）：
- 只允许单条 SELECT / WITH / DESCRIBE / EXPLAIN / SHOW / EXISTS 语句；写入、DDL 与多语句会被拒绝。
- 结果行数上限默认 200 行，超过会被截断并在返回里注明。

何时不要使用：需要几万行以上明细做透视、建模、出图时——改用 ch_export_query 导出 parquet，
再用 run_python 读。把大结果塞进这里只会被截断，结论也会算错。

约定：
1. 先聚合再取数：能用 count() / sum() / GROUP BY 算的，不要拉明细。
2. 时间范围写进 WHERE，能加 PREWHERE 就加，避免全表扫描超时。
3. 金额与计数要留意 NULL；COUNT 与 COUNTIF 的差异会影响结论。
4. **中文别名必须加反引号**：``AS `销售额` `` 可以，``AS 销售额`` 会报 code 62 语法错。
   别名用英文（``AS sales``）也可以，返回后再由你翻译成中文。
"""

EXPORT_DESCRIPTION = """\\
把 ClickHouse 查询结果导出成 parquet 文件放进沙箱 `/sandbox/data/`，供 pandas 分析。\\
这是**取全量明细的唯一通道**：几万到上百万行走这里，不要让 ch_query 去扛。

参数：
- sql：SELECT 查询。只 SELECT 需要的列，列越少越快。
- name：文件名，建议语义化，如 `orders_2024.parquet`。

限额：默认 100 万行 / 50 MB，超出会被拒绝（提示先聚合）。导出后文件与会话同生命周期，
容器重建时会自动重放，不会丢。

约定：导出后先用 run_python 打 `df.shape` / `df.dtypes` 确认，再开始分析。
"""


def _render_exception(tool_name: str, exc: BaseException) -> str:
    diagnosis = explain_clickhouse_error(exc)
    if diagnosis is None:
        return f"[{tool_name}] 失败 · {type(exc).__name__}: {str(exc)[:300]}"
    text = f"[{tool_name}] 失败 · {diagnosis.model_text}"
    if diagnosis.user_hint:
        text += f"\n── 给用户 ──\n{diagnosis.user_hint}"
    return text


def _results(payload: dict[str, Any]) -> list[Any]:
    data = payload.get("data")
    results = data.get("results") if isinstance(data, dict) else None
    if isinstance(results, list):
        return results
    if isinstance(data, list):
        return data
    return []


def _object_name(item: Any) -> str:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        for key in ("name", "table_name", "schema", "column_name", "object_name"):
            value = item.get(key)
            if value:
                return str(value)
    return ""


def _column_text(columns: Any, limit: int = 40) -> str:
    parts: list[str] = []
    for column in columns if isinstance(columns, list) else []:
        if isinstance(column, dict):
            name = column.get("name") or column.get("column_name") or ""
            ch_type = column.get("type") or column.get("column_type") or ""
            parts.append(f"{name} {ch_type}".strip())
        else:
            parts.append(str(column))
    if len(parts) > limit:
        return "、".join(parts[:limit]) + f"（共 {len(parts)} 列，其余省略）"
    return "、".join(parts)


def _render_tables(payload: dict[str, Any], *, database: str, pattern: str, elapsed: int, max_chars: int) -> str:
    items = _results(payload)
    if not items:
        return truncate(
            f"[ch_list_tables] 成功 · {elapsed} ms · 库 {database} 里没有匹配 {pattern} 的表\n"
            "── 下一步 ──\n用 ch_query 跑 `SHOW TABLES FROM " + database + "` 核对表名，或换个 pattern。",
            max_chars,
        )

    lines = [f"[ch_list_tables] 成功 · {elapsed} ms · 库 {database} 共 {len(items)} 张表", "── 表 ──"]
    for item in items:
        name = _object_name(item) or "（未命名）"
        detail = f"- {name}"
        if isinstance(item, dict):
            rows = item.get("row_count") or item.get("rows") or item.get("total_rows")
            if isinstance(rows, int) and rows >= 0:
                detail += f"（{rows:,} 行）"
            comment = item.get("comment") or item.get("description")
            if comment:
                detail += f" — {comment}"
            columns = _column_text(item.get("columns"))
            if columns:
                detail += f"\n    列：{columns}"
        lines.append(detail)
    return truncate("\n".join(lines), max_chars)


def _render_schemas(payload: dict[str, Any], *, elapsed: int, max_chars: int) -> str:
    names = [name for name in (_object_name(item) for item in _results(payload)) if name]
    if not names:
        return truncate(
            f"[ch_list_tables] 成功 · {elapsed} ms · 没有查到你可见的库\n"
            "── 下一步 ──\n用 ch_query 跑 `SHOW DATABASES` 再确认一次。",
            max_chars,
        )
    lines = [
        f"[ch_list_tables] 成功 · {elapsed} ms · 共 {len(names)} 个库",
        "── 库 ──",
        "、".join(names),
        "── 下一步 ──",
        f'传 database 列出表，例如 ch_list_tables(database="{names[0]}")。',
    ]
    return truncate("\n".join(lines), max_chars)


def build_clickhouse_tools(session: Session, *, gateway: SqlGateway | None = None) -> list[Any]:
    """构造 3 个工具。调用前需确保 settings.ch_enabled 为真。

    ``gateway`` 只给测试注入假实现；生产走 :class:`McpGateway`（懒加载原生工具）。
    """
    config: McpConfig = session.settings.mcp_config()  # type: ignore[attr-defined]
    active: SqlGateway = gateway if gateway is not None else McpGateway(config)

    @tool("ch_list_tables", description=LIST_DESCRIPTION)
    def ch_list_tables(
        database: Annotated[str, "库名，如 default；留空则列出所有库"] = "",
        table: Annotated[str, "表名或 % 通配，默认全部"] = "%",
    ) -> str:
        started = time.perf_counter()
        try:
            if not database.strip():
                payload = active.call(
                    config.tool_objects,
                    {
                        "object_type": "schema",
                        "pattern": "%",
                        "detail_level": "names",
                        "limit": config.list_max_tables,
                    },
                    timeout=config.query_timeout,
                )
                elapsed = int((time.perf_counter() - started) * 1000)
                return _render_schemas(payload, elapsed=elapsed, max_chars=config.max_chars)

            payload = active.call(
                config.tool_objects,
                {
                    "object_type": "table",
                    "schema": database.strip(),
                    "pattern": table.strip() or "%",
                    "detail_level": "full",
                    "limit": config.list_max_tables,
                },
                timeout=config.query_timeout,
            )
        except Exception as exc:  # noqa: BLE001 - 一律翻译成人话回给模型
            logger.info("ch_list_tables 失败：%s", exc)
            return _render_exception("ch_list_tables", exc)

        elapsed = int((time.perf_counter() - started) * 1000)
        return _render_tables(
            payload,
            database=database.strip(),
            pattern=table.strip() or "%",
            elapsed=elapsed,
            max_chars=config.max_chars,
        )

    @tool("ch_query", description=QUERY_DESCRIPTION)
    def ch_query(
        sql: Annotated[str, "完整 SELECT 查询，不要带 FORMAT 子句，不要写 INTO OUTFILE"],
        purpose: Annotated[str, "一句话说明这个查询要回答什么，便于审计"] = "",
    ) -> str:
        started = time.perf_counter()
        try:
            capped, wrapped = cap_sql(sql, config.max_rows)
        except SqlRejected as exc:
            return f"[ch_query] 已拒绝 · {exc}\n── 下一步 ──\n改写查询后重试；只读工具不支持写入与 DDL。"

        try:
            payload = active.call(config.tool_query, {"sql": capped}, timeout=config.query_timeout)
            columns, rows = normalize_payload(payload)
            # 只有自己包了 LIMIT 的查询才需要还原类型；DESCRIBE/SHOW 之类原样返回
            types = describe_types(active, capped, timeout=config.query_timeout) if wrapped else {}
        except Exception as exc:  # noqa: BLE001
            logger.info("ch_query 失败：%s", exc)
            return _render_exception("ch_query", exc)

        elapsed = int((time.perf_counter() - started) * 1000)
        shown = render_rows(rows, columns, types)
        # 透传型语句（DESCRIBE/EXPLAIN/SHOW）不加 LIMIT，也不会有截断
        note = "" if wrapped else "本条是 DESCRIBE/EXPLAIN/SHOW 一类语句，未做行数包裹。"
        text = render_result_text(
            tool="ch_query",
            elapsed_ms=elapsed,
            columns=columns,
            rows=shown,
            max_rows=config.max_rows,
            max_chars=config.max_chars,
            extra_note=note,
        )
        session.tracer.event(
            "ch_query",
            purpose=purpose[:120],
            rows=len(rows),
            duration_ms=elapsed,
            truncated=len(rows) > config.max_rows,
        )
        return text

    @tool("ch_export_query", description=EXPORT_DESCRIPTION)
    def ch_export_query(
        sql: Annotated[str, "完整 SELECT 查询，只选需要的列"],
        name: Annotated[str, "导出文件名，如 orders_2024.parquet"] = "export.parquet",
        purpose: Annotated[str, "一句话说明这次导出的用途，便于审计"] = "",
    ) -> str:
        started = time.perf_counter()
        try:
            # 导出要的是全量，所以只校验安全性、不加 LIMIT
            capped = validate_export_sql(sql)
        except SqlRejected as exc:
            return f"[ch_export_query] 已拒绝 · {exc}\n── 下一步 ──\n改写成 SELECT 查询后重试。"

        safe = name if name.endswith(".parquet") else f"{name}.parquet"
        target = session.directory / "exports" / safe

        try:
            outcome = export_parquet(active, config, capped, target, safe)
        except ExportRejected as exc:
            return f"[ch_export_query] 已拒绝 · {exc}\n── 下一步 ──\n缩小范围或先聚合，再导出。"
        except SqlRejected as exc:
            return f"[ch_export_query] 已拒绝 · {exc}"
        except Exception as exc:  # noqa: BLE001
            logger.info("ch_export_query 失败：%s", exc)
            return _render_exception("ch_export_query", exc)

        # 进沙箱 + 登记，让 inspect_data_file / /api/files 都看得到
        try:
            session.register_exported(outcome.staged)
        except Exception as exc:  # noqa: BLE001
            logger.warning("导出文件送入沙箱失败：%s", exc)
            return _render_exception("ch_export_query", exc)

        elapsed = int((time.perf_counter() - started) * 1000)
        session.tracer.event(
            "ch_export",
            purpose=purpose[:120],
            file=outcome.staged.name,
            rows=outcome.rows,
            size_bytes=outcome.staged.size_bytes,
            duration_ms=elapsed,
        )
        return (
            f"[ch_export_query] 成功 · {elapsed} ms · {outcome.rows:,} 行 · "
            f"{outcome.staged.size_human}\n"
            f"── 产物 ──\n{outcome.staged.name} → /sandbox/data/{outcome.staged.name}\n"
            "── 下一步 ──\n"
            f"用 run_python 读它：`df = pd.read_parquet('/sandbox/data/{outcome.staged.name}')`，"
            "先打 df.shape 与 df.dtypes 确认，再做透视或出图。"
        )

    return [ch_list_tables, ch_query, ch_export_query]
