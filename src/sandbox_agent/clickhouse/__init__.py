"""ClickHouse 数据源：宿主直连 clickhouse-connect。

为什么不接 MCP：mcp-clickhouse 的 4 个工具本质都是 ``system.*`` 查询（约 30 行 SQL），
而它拿不到 driver 的三项关键能力——``query_limit`` 兜底、``query_df_stream`` 分块、
``exc.code`` 结构化错误码；反过来还要多一个进程、多一个端口、一套认证与 Host 白名单。
详见 docs/adr.md 的 ADR-011。
"""

from .config import ChConfig, resolve_config
from .errors import Diagnosis, explain_clickhouse_error
from .guard import cap_sql, render_result_text
from .tools import build_clickhouse_tools

__all__ = [
    "ChConfig",
    "Diagnosis",
    "build_clickhouse_tools",
    "cap_sql",
    "explain_clickhouse_error",
    "render_result_text",
    "resolve_config",
]
