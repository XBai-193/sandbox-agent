"""ClickHouse 数据源配置：只描述"MCP 网关在哪、怎么调"，不含数据库凭据。

为什么不再有 host/port/user/password：接入 db-hub-mcp 的动机之一就是**凭据集中托管**
（ADR-011 的触发条件，见 ADR-026）。凭据属于网关进程，应用侧只需要端点、工具名与限额。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..config import Settings

# 适配器同时接受这三种写法；这里只允许 HTTP 系列，避免把 stdio/sse 误配成 ch_mcp_url
TRANSPORTS = ("streamable-http", "streamable_http", "http")


@dataclass(frozen=True, slots=True)
class McpConfig:
    """一次会话用的 MCP 参数快照。"""

    server: str
    url: str
    transport: str
    headers: tuple[tuple[str, str], ...]
    trust_env: bool
    tool_query: str
    tool_objects: str
    database: str
    query_timeout: int
    max_rows: int
    max_chars: int
    export_timeout: int
    export_max_rows: int
    export_max_mb: int
    export_page_rows: int
    list_max_tables: int

    @property
    def endpoint(self) -> str:
        """给日志与错误提示用的地址（不含 header 值）。"""
        return self.url

    @property
    def header_dict(self) -> dict[str, str]:
        return dict(self.headers)

    @property
    def masked(self) -> dict[str, Any]:
        """可安全写日志的形态：header 只显示键名。"""
        return {
            "server": self.server,
            "url": self.url,
            "transport": self.transport,
            "headers": {name: "***" for name, _ in self.headers} or "(空)",
            "trust_env": self.trust_env,
            "tool_query": self.tool_query,
            "tool_objects": self.tool_objects,
        }


def resolve_config(settings: Settings) -> McpConfig:
    """把 ``Settings`` 合成 ``McpConfig``，顺手做启动期校验（配错立即报，别等第一次查询）。"""
    url = (settings.ch_mcp_url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"SANDBOX_AGENT_CH_MCP_URL 必须以 http:// 或 https:// 开头，收到 {url!r}")

    transport = (settings.ch_mcp_transport or "streamable-http").strip()
    if transport not in TRANSPORTS:
        raise ValueError(f"SANDBOX_AGENT_CH_MCP_TRANSPORT 只支持 {TRANSPORTS}，收到 {transport!r}")

    server = (settings.ch_mcp_server or "").strip()
    if not server:
        raise ValueError("SANDBOX_AGENT_CH_MCP_SERVER 不能为空")

    headers = tuple(
        sorted(
            (str(name).strip(), str(value))
            for name, value in (settings.ch_mcp_headers or {}).items()
            if str(name).strip()
        )
    )

    return McpConfig(
        server=server,
        url=url,
        transport=transport,
        headers=headers,
        trust_env=settings.ch_mcp_trust_env,
        tool_query=settings.ch_mcp_tool_query.strip() or "execute_sql",
        tool_objects=settings.ch_mcp_tool_objects.strip() or "search_objects",
        database=settings.ch_database.strip() or "default",
        query_timeout=settings.ch_query_timeout_s,
        max_rows=settings.ch_max_rows,
        max_chars=settings.ch_max_chars,
        export_timeout=settings.ch_export_timeout_s,
        export_max_rows=settings.ch_export_max_rows,
        export_max_mb=settings.ch_export_max_mb,
        export_page_rows=settings.ch_export_page_rows,
        list_max_tables=settings.ch_list_max_tables,
    )


def is_configured(settings: Settings) -> bool:
    """是否启用数据库数据源（显式开启才为真，避免默认去探测一个不存在的网关）。"""
    return bool(settings.ch_enabled)
