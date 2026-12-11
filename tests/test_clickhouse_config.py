"""MCP 网关配置：默认值、校验、脱敏。"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from sandbox_agent.clickhouse.config import McpConfig, is_configured, resolve_config
from sandbox_agent.config import Settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "SANDBOX_AGENT_CH_MCP_URL",
        "SANDBOX_AGENT_CH_MCP_TRANSPORT",
        "SANDBOX_AGENT_CH_MCP_SERVER",
        "SANDBOX_AGENT_CH_MCP_HEADERS",
        "SANDBOX_AGENT_CH_MCP_TRUST_ENV",
        "SANDBOX_AGENT_CH_MCP_TOOL_QUERY",
        "SANDBOX_AGENT_CH_MCP_TOOL_OBJECTS",
        "SANDBOX_AGENT_CH_ENABLED",
    ):
        monkeypatch.delenv(name, raising=False)


def test_defaults_built_in_db_hub_mcp() -> None:
    """默认就指向本机 db-hub-mcp：用户只开 ch_enabled 即可用。"""
    config = resolve_config(Settings(_env_file=None))
    assert config.server == "db-hub-mcp"
    assert config.url == "http://localhost:8080/mcp"
    assert config.transport == "streamable-http"
    assert config.tool_query == "execute_sql"
    assert config.tool_objects == "search_objects"
    assert config.trust_env is False
    assert config.database == "default"


def test_limits_are_read_from_settings() -> None:
    config = resolve_config(
        Settings(
            _env_file=None,
            ch_max_rows=50,
            ch_max_chars=4000,
            ch_query_timeout_s=12,
            ch_export_timeout_s=99,
            ch_export_max_rows=500_000,
            ch_export_max_mb=8,
            ch_export_page_rows=2000,
            ch_list_max_tables=7,
        )
    )
    assert config.max_rows == 50
    assert config.max_chars == 4000
    assert config.query_timeout == 12
    assert config.export_timeout == 99
    assert config.export_max_rows == 500_000
    assert config.export_max_mb == 8
    assert config.export_page_rows == 2000
    assert config.list_max_tables == 7


def test_env_overrides_url_and_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANDBOX_AGENT_CH_MCP_URL", "http://10.0.0.9:9000/mcp")
    monkeypatch.setenv("SANDBOX_AGENT_CH_MCP_SERVER", "analytics-hub")
    monkeypatch.setenv("SANDBOX_AGENT_CH_MCP_TOOL_QUERY", "run_sql")
    monkeypatch.setenv("SANDBOX_AGENT_CH_MCP_TRUST_ENV", "1")
    config = resolve_config(Settings(_env_file=None))
    assert config.url == "http://10.0.0.9:9000/mcp"
    assert config.server == "analytics-hub"
    assert config.tool_query == "run_sql"
    assert config.trust_env is True


@pytest.mark.parametrize("transport", ["streamable-http", "streamable_http", "http"])
def test_transport_accepts_adapter_literals(transport: str) -> None:
    config = resolve_config(Settings(_env_file=None, ch_mcp_transport=transport))
    assert config.transport == transport


def test_invalid_url_is_rejected_at_startup() -> None:
    with pytest.raises(ValueError, match="http"):
        resolve_config(Settings(_env_file=None, ch_mcp_url="localhost:8080/mcp"))


def test_invalid_transport_is_rejected_at_startup() -> None:
    # Literal 类型在 Settings 校验阶段就拦住了（ValidationError 是 ValueError 的子类）
    with pytest.raises(ValueError, match="streamable-http"):
        resolve_config(Settings(_env_file=None, ch_mcp_transport="sse"))


def test_empty_server_is_rejected() -> None:
    with pytest.raises(ValueError, match="SERVER"):
        resolve_config(Settings(_env_file=None, ch_mcp_server="   "))


def test_masked_hides_header_values() -> None:
    config = resolve_config(
        Settings(_env_file=None, ch_mcp_headers={"Authorization": "Bearer hunter2", "X-Tenant": "acme"})
    )
    masked = config.masked
    assert masked["headers"] == {"Authorization": "***", "X-Tenant": "***"}
    assert "hunter2" not in str(masked)
    # 真实值仍可用（给 httpx 用）
    assert config.header_dict["Authorization"] == "Bearer hunter2"


def test_masked_says_empty_headers_explicitly() -> None:
    assert resolve_config(Settings(_env_file=None)).masked["headers"] == "(空)"


def test_endpoint_is_url_without_secrets() -> None:
    config = resolve_config(
        Settings(_env_file=None, ch_mcp_url="https://gw.internal/mcp", ch_mcp_headers={"Authorization": "x"})
    )
    assert config.endpoint == "https://gw.internal/mcp"
    assert "x" not in config.endpoint


def test_settings_mcp_config_returns_mcp_config() -> None:
    settings = Settings(_env_file=None)
    assert isinstance(settings.mcp_config(), McpConfig)


def test_ch_enabled_defaults_off() -> None:
    """默认不注册 ch_* 工具：没配网关的会话不该凭空多 3 个必失败工具。"""
    settings = Settings(_env_file=None)
    assert settings.ch_enabled is False
    assert is_configured(settings) is False
    assert is_configured(Settings(_env_file=None, ch_enabled=True)) is True


@pytest.mark.parametrize("value", [999, 200_001])
def test_export_page_rows_bounds(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ch_export_page_rows=value)


@pytest.mark.parametrize("value", [0, 1001])
def test_list_max_tables_bounds(value: int) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, ch_list_max_tables=value)
