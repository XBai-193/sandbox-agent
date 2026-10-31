"""PostgreSQL 后端装配：连接池、checkpointer、业务表 DDL。

**必须用同步版 `PostgresSaver`**：一轮请求跑在 `server/app.py` 的
``threading.Thread(target=work)`` 里（SSE 的同步生成器），`execute_turn` 整条链路都是
同步的，`AsyncPostgresSaver` 在这个线程里根本拿不到 event loop。别看到 FastAPI 就换。

连接参数与包内 `PostgresSaver.from_conn_string` 的默认一致（已核对 3.2.0 源码）：
``autocommit=True``、``prepare_threshold=0``、``row_factory=dict_row``。
`setup()` 里直接 ``row["v"]`` 取列，row_factory 不对会当场 TypeError。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ...config import Settings

logger = logging.getLogger(__name__)

_SCHEMA_FILE = Path(__file__).with_name("schema.sql")
# 业务表 DDL 的 advisory lock：多进程同时启动时只让一个真正建表，
# 否则并发 CREATE TABLE IF NOT EXISTS 会撞上 pg_type 的唯一约束
_SCHEMA_LOCK = "sandbox_agent.schema"


def build_pool(settings: Settings) -> Any:
    """按配置造连接池（线程安全，可被 checkpointer 与业务写入共享）。"""
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    if settings.pg_dsn is None:
        raise ValueError("启用 PostgreSQL 时必须配置 SANDBOX_AGENT_PG_DSN")
    return ConnectionPool(
        conninfo=settings.pg_dsn.get_secret_value(),
        min_size=settings.pg_pool_min_size,
        max_size=settings.pg_pool_max_size,
        timeout=settings.pg_pool_timeout_s,
        kwargs={
            "autocommit": True,
            "prepare_threshold": 0,
            "row_factory": dict_row,
            "application_name": settings.pg_app_name,
        },
        open=True,
        name="sandbox-agent",
    )


@dataclass
class PgBackend:
    """一个进程一份：池与 checkpointer 共享，thread 之间靠 thread_id 隔离。"""

    pool: Any
    checkpointer: Any

    def close(self) -> None:
        self.pool.close()


def build_pg_backend(settings: Settings) -> PgBackend:
    from langgraph.checkpoint.postgres import PostgresSaver

    pool = build_pool(settings)
    # checkpointer 自带 threading.Lock，多线程共享单例是安全的（已核对包内源码）
    checkpointer = PostgresSaver(pool)
    if settings.pg_setup_on_start:
        # 顺序固定：先建框架的 4 张表，再建业务表。setup() 幂等（checkpoint_migrations）
        checkpointer.setup()
        ensure_schema(pool)
    return PgBackend(pool=pool, checkpointer=checkpointer)


def ensure_schema(pool: Any) -> None:
    """执行业务表 DDL。失败直接抛：配置/权限问题必须启动即暴露，不能 warn 后带病运行。"""
    statements = _statements(_SCHEMA_FILE.read_text(encoding="utf-8"))
    with pool.connection() as conn, conn.transaction():
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (_SCHEMA_LOCK,))
        for statement in statements:
            conn.execute(statement)
    logger.info("业务表已就绪（%d 条 DDL）", len(statements))


def _statements(sql: str) -> list[str]:
    """把 DDL 文件切成单条语句。

    只处理本项目 schema.sql 的形态：没有函数体、没有美元引用、字符串里没有分号。
    注释先剥掉，避免 ``-- xxx;`` 把语句切错。
    """
    without_comments = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    )
    return [item.strip() for item in without_comments.split(";") if item.strip()]
