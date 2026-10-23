"""ClickHouse 连接配置：Settings 优先，其次回落裸 CLICKHOUSE_* 环境变量。

为什么要回落：用户手上已有一份 Claude Desktop 风格的 ``CLICKHOUSE_*`` 环境变量，
没必要为了接入再抄一遍。裸变量只读不写，且不参与子进程继承（本模块不开子进程）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from ..config import Settings

# 与 mcp-clickhouse / clickhouse-client 的习惯保持一致
_FALLBACK = {
    "host": "CLICKHOUSE_HOST",
    "port": "CLICKHOUSE_PORT",
    "user": "CLICKHOUSE_USER",
    "password": "CLICKHOUSE_PASSWORD",
    "database": "CLICKHOUSE_DATABASE",
    "secure": "CLICKHOUSE_SECURE",
}


@dataclass(frozen=True, slots=True)
class ChConfig:
    host: str
    port: int
    user: str
    password: str
    database: str
    secure: bool
    verify: bool
    connect_timeout: int
    query_timeout: int
    send_receive_timeout: int
    max_rows: int
    max_chars: int
    export_timeout: int
    export_max_rows: int
    export_max_mb: int

    @property
    def endpoint(self) -> str:
        """给日志与错误提示用的脱敏地址（不含凭据）。"""
        scheme = "https" if self.secure else "http"
        return f"{scheme}://{self.host}:{self.port}"

    @property
    def masked(self) -> dict[str, object]:
        return {
            "host": self.host,
            "port": self.port,
            "user": self.user,
            "password": "***" if self.password else "(空)",
            "database": self.database,
            "secure": self.secure,
        }


def _env_str(name: str, default: str | None = None) -> str | None:
    value = os.getenv(name)
    return value if value not in (None, "") else default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def resolve_config(settings: Settings) -> ChConfig:
    """合成连接参数。``SANDBOX_AGENT_CH_*`` 优先，缺项回落裸 ``CLICKHOUSE_*``。"""
    host = settings.ch_host or _env_str(_FALLBACK["host"]) or "localhost"

    port = settings.ch_port
    if port is None:
        port = _env_int(_FALLBACK["port"], 8443 if settings.ch_secure else 8123)

    user = settings.ch_user or _env_str(_FALLBACK["user"]) or "default"
    password = settings.ch_password if settings.ch_password is not None else _env_str(_FALLBACK["password"], "")
    database = settings.ch_database or _env_str(_FALLBACK["database"]) or "default"

    return ChConfig(
        host=host,
        port=int(port),
        user=user,
        password=password or "",
        database=database,
        secure=settings.ch_secure,
        verify=settings.ch_verify,
        connect_timeout=settings.ch_connect_timeout_s,
        query_timeout=settings.ch_query_timeout_s,
        send_receive_timeout=max(settings.ch_query_timeout_s + 5, 30),
        max_rows=settings.ch_max_rows,
        max_chars=settings.ch_max_chars,
        export_timeout=settings.ch_export_timeout_s,
        export_max_rows=settings.ch_export_max_rows,
        export_max_mb=settings.ch_export_max_mb,
    )


def is_configured(settings: Settings) -> bool:
    """是否有任何可用的连接线索（显式开启时才为真，避免默认探测公网）。"""
    return bool(settings.ch_enabled)
