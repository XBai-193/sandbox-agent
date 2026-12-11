"""ClickHouse 数据源：经宿主 MCP 网关（db-hub-mcp）取数。

为什么改走 MCP：ADR-011 当年拒绝 MCP 的理由是"没有统一网关、没有工具能兜住行数与流式导出"。
现在 db-hub-mcp 作为统一网关已经存在（ADR-011 列出的第一条回退触发条件达成），
代价是行数控制与分页导出要由宿主自己做——这正是 ``guard`` 与 ``export`` 的职责。
传输层用 ``langchain-mcp-adapters``（LangChain 官方 MCP 协议），不手写 JSON-RPC。
详见 docs/adr.md 的 ADR-026（取代 ADR-011）。
"""

from .config import McpConfig, resolve_config
from .errors import Diagnosis, explain_clickhouse_error
from .guard import cap_sql, render_result_text
from .mcp import McpGateway, McpToolFailure, McpToolMissing, McpTransportError, SqlGateway
from .tools import build_clickhouse_tools

__all__ = [
    "Diagnosis",
    "McpConfig",
    "McpGateway",
    "McpToolFailure",
    "McpToolMissing",
    "McpTransportError",
    "SqlGateway",
    "build_clickhouse_tools",
    "cap_sql",
    "explain_clickhouse_error",
    "render_result_text",
    "resolve_config",
]
