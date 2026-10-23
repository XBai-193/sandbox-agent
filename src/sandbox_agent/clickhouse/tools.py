"""ClickHouse 工具：3 个，统一 ch_ 前缀。

为什么只有 3 个：`list_databases` 用 SHOW DATABASES 就能覆盖，不值得占一个工具槽位；
`run_chdb_select_query` 依赖未安装的 [chdb] extra，调用必失败。
"""

from __future__ import annotations

import logging
import time
from typing import TYPE_CHECKING, Annotated, Any

from langchain_core.tools import tool

from .client import make_client, with_close
from .config import ChConfig
from .errors import explain_clickhouse_error
from .export import ExportRejected, export_parquet
from .guard import SqlRejected, cap_sql, render_result_text, truncate, validate_export_sql

if TYPE_CHECKING:
    from ..session import Session

logger = logging.getLogger(__name__)

LIST_DESCRIPTION = """\
列出 ClickHouse 某个数据库里的表：表名、引擎、行数估计、列名与类型。\
在写查询前先调用一次，确认库名、表名与列名——不要凭猜测写 SQL。

参数 database 用 SHOW DATABASES 里看到的库名（常见是 default / demo）。

何时不要使用：已经知道表结构、只是在验证数据时。
"""

QUERY_DESCRIPTION = """\
在 ClickHouse 上执行**只读** SQL 查询，返回文本表格。用于统计、聚合、抽样、看 schema。

限制（服务端强制，绕不过去）：
- 只允许 SELECT / WITH / DESCRIBE / EXPLAIN / SHOW / EXISTS / USE；写入与 DDL 会被拒绝。
- 结果行数上限默认 200 行，超过会被截断并在返回里注明。

何时不要使用：需要几万行以上明细做透视、建模、出图时——改用 ch_export_query 导出 parquet，
再用 run_python 读。把大结果塞进这里只会被截断，结论也会算错。

约定：
1. 先聚合再取数：能用 count() / sum() / GROUP BY 算的，不要拉明细。
2. 时间范围写进 WHERE，能加 PREWHERE 就加，避免全表扫描超时。
3. 金额与计数要留意 NULL；COUNT 与 COUNTIF 的差异会影响结论。
4. **中文别名必须加反引号**：``AS `销售额` `` 可以，``AS 销售额`` 会报 code 62 语法错。
   别名用英文（``AS sales``）也可以，返回后再由你翻译成中文。
   
语句会被自动包一层 `SELECT * FROM (...) LIMIT n+1` 以限制行数，所以别在 SQL 末尾依赖
`ORDER BY` 之外的某些写法（如对外层再套 UNION 时请自己加括号）。
"""

EXPORT_DESCRIPTION = """\
把 ClickHouse 查询结果导出成 parquet 文件放进沙箱 `/sandbox/data/`，供 pandas 分析。\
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


def build_clickhouse_tools(session: Session) -> list[Any]:
    """构造 3 个工具。调用前需确保 settings.ch_enabled 为真。"""
    config: ChConfig = session.settings.ch_config()  # type: ignore[attr-defined]

    def _client():
        return make_client(config)

    @tool("ch_list_tables", description=LIST_DESCRIPTION)
    def ch_list_tables(
        database: Annotated[str, "库名，如 default 或 demo"],
    ) -> str:
        started = time.perf_counter()
        client = None
        try:
            client = _client()
            result = client.query(
                """
                SELECT t.name AS table_name,
                       t.engine AS engine,
                       t.total_rows AS total_rows,
                       groupArray(c.name || ':' || c.type) AS columns
                FROM system.tables AS t
                LEFT JOIN system.columns AS c
                       ON c.database = t.database AND c.table = t.name
                WHERE t.database = {db:String}
                GROUP BY t.name, t.engine, t.total_rows
                ORDER BY t.name
                LIMIT 200
                """,
                parameters={"db": database},
            )
        except Exception as exc:  # noqa: BLE001 - 一律翻译成人话回给模型
            logger.info("ch_list_tables 失败：%s", exc)
            return _render_exception("ch_list_tables", exc)
        finally:
            if client is not None:
                with_close(client)

        elapsed = int((time.perf_counter() - started) * 1000)
        if not result.result_rows:
            return (
                f"[ch_list_tables] 成功 · {elapsed} ms · 库 {database} 里没有表\n"
                "── 下一步 ──\n先用 ch_query 跑 `SHOW DATABASES` 确认库名是否正确。"
            )

        lines = [f"[ch_list_tables] 成功 · {elapsed} ms · 库 {database} 共 {len(result.result_rows)} 张表", "── 表 ──"]
        for name, engine, total_rows, columns in result.result_rows:
            rows_text = f"{total_rows:,} 行" if isinstance(total_rows, int) and total_rows >= 0 else "行数未知"
            lines.append(f"- {name}（{engine}，{rows_text}）")
            cols = list(columns or [])
            if cols:
                lines.append("    列：" + "、".join(cols[:40]))
                if len(cols) > 40:
                    lines.append(f"    （共 {len(cols)} 列，其余省略）")
        return truncate("\n".join(lines), config.max_chars)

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

        client = None
        try:
            client = _client()
            # query_limit=0：限额完全交给 cap_sql（实测 driver 的 query_limit
            # 对自带 LIMIT 的查询不生效，靠它兜底会漏）
            result = client.query(capped)
        except Exception as exc:  # noqa: BLE001
            logger.info("ch_query 失败：%s", exc)
            return _render_exception("ch_query", exc)
        finally:
            if client is not None:
                with_close(client)

        elapsed = int((time.perf_counter() - started) * 1000)
        rows = result.result_rows
        # 透传型语句（DESCRIBE/EXPLAIN/SHOW）不加 LIMIT，也不会有截断
        note = "" if wrapped else "本条是 DESCRIBE/EXPLAIN/SHOW 一类语句，未做行数包裹。"
        text = render_result_text(
            tool="ch_query",
            elapsed_ms=elapsed,
            columns=list(result.column_names),
            rows=rows,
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
            outcome = export_parquet(config, capped, target, safe)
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
