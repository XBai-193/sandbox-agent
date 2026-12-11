"""错误翻译：网关结构化 code 优先，其次 ClickHouse 的 Code: N，最后文本规则。"""

from __future__ import annotations

import pytest

from sandbox_agent.clickhouse.errors import classify, explain_clickhouse_error
from sandbox_agent.clickhouse.mcp import McpToolFailure, McpToolMissing, McpTransportError


@pytest.mark.parametrize(
    "code,needle,category",
    [
        (516, "鉴权失败", "ch_code_516"),
        (62, "语法错", "ch_code_62"),
        (60, "表不存在", "ch_code_60"),
        (81, "库不存在", "ch_code_81"),
        (47, "列名不存在", "ch_code_47"),
        (164, "只读", "ch_code_164"),
        (159, "超时", "ch_code_159"),
        (241, "内存超限", "ch_code_241"),
    ],
)
def test_clickhouse_code_inside_gateway_message(code: int, needle: str, category: str) -> None:
    """db-hub 把 driver 的报错原文透传，Code: N 嵌在文本里。"""
    failure = McpToolFailure(f"Code: {code}. DB::Exception: boom", code="EXECUTION_ERROR")
    diagnosis = explain_clickhouse_error(failure)
    assert diagnosis is not None
    assert needle in diagnosis.model_text
    assert diagnosis.category == category


def test_clickhouse_code_wins_over_misleading_text() -> None:
    failure = McpToolFailure("connection timed out. Code: 516", code="EXECUTION_ERROR")
    diagnosis = explain_clickhouse_error(failure)
    assert diagnosis is not None
    assert "鉴权" in diagnosis.model_text


@pytest.mark.parametrize(
    "code,needle",
    [
        ("SCHEMA_NOT_FOUND", "ch_list_tables"),
        ("TABLE_NOT_FOUND", "ch_list_tables"),
        ("COLUMN_NOT_FOUND", "列名"),
        ("CONNECTION_ERROR", "连不上"),
        ("TIMEOUT", "超时"),
    ],
)
def test_gateway_codes_map_to_actions(code: str, needle: str) -> None:
    diagnosis = explain_clickhouse_error(McpToolFailure("failed", code=code))
    assert diagnosis is not None
    assert needle in diagnosis.model_text
    assert diagnosis.category == f"mcp_{code.lower()}"


def test_missing_tool_names_config_and_available() -> None:
    diagnosis = explain_clickhouse_error(McpToolMissing("run_sql", ["execute_sql", "search_objects"]))
    assert diagnosis is not None
    assert diagnosis.category == "mcp_tool_missing"
    assert "run_sql" in diagnosis.model_text
    assert "execute_sql" in diagnosis.model_text
    assert "CH_MCP_TOOL_QUERY" in diagnosis.user_hint


def test_transport_timeout_is_its_own_category() -> None:
    diagnosis = explain_clickhouse_error(McpTransportError("调用 MCP 工具 execute_sql 超时（30 秒）"))
    assert diagnosis is not None
    assert diagnosis.category == "mcp_timeout"
    assert "超时" in diagnosis.model_text


def test_transport_failure_tells_user_where_to_look() -> None:
    diagnosis = explain_clickhouse_error(McpTransportError("无法连接 MCP 网关 http://localhost:8080/mcp：ConnectError"))
    assert diagnosis is not None
    assert diagnosis.category == "mcp_transport"
    assert "连不上" in diagnosis.model_text
    assert "SANDBOX_AGENT_CH_MCP_URL" in diagnosis.user_hint


@pytest.mark.parametrize(
    "message,needle",
    [
        ("Connection refused", "连不上"),
        ("Failed to connect to server", "连不上"),
        ("Authentication failed for user", "鉴权失败"),
        ("Timeout exceeded", "超时"),
        ("Syntax error near FROM", "语法错"),
        ("Unknown table expression identifier 'x'", "不存在"),
        ("Unknown identifier 'x'", "列名不存在"),
        ("Memory limit exceeded", "内存超限"),
    ],
)
def test_text_fallback_when_no_code(message: str, needle: str) -> None:
    diagnosis = explain_clickhouse_error(RuntimeError(message))
    assert diagnosis is not None
    assert needle in diagnosis.model_text


def test_secrets_are_scrubbed() -> None:
    password = explain_clickhouse_error(McpToolFailure("auth failed password=hunter2", code="EXECUTION_ERROR"))
    assert password is not None
    assert "hunter2" not in password.model_text

    token = explain_clickhouse_error(McpTransportError("GET http://analyst:s3cret@gw.internal/mcp failed"))
    assert token is not None
    assert "s3cret" not in token.model_text


def test_unknown_error_returns_none() -> None:
    assert explain_clickhouse_error(RuntimeError("something entirely unexpected")) is None


def test_gateway_failure_without_known_code_still_reports() -> None:
    diagnosis = explain_clickhouse_error(McpToolFailure("boom", code="WEIRD_CODE"))
    assert diagnosis is not None
    assert diagnosis.category == "mcp_weird_code"
    assert "boom" in diagnosis.model_text


def test_classify_returns_category() -> None:
    assert classify(McpToolFailure("Code: 62. boom", code="EXECUTION_ERROR")) == "ch_code_62"
    assert classify(RuntimeError("something entirely unexpected")) == "RuntimeError"


def test_user_hint_only_when_actionable() -> None:
    auth = explain_clickhouse_error(McpToolFailure("Code: 516. boom", code="EXECUTION_ERROR"))
    syntax = explain_clickhouse_error(McpToolFailure("Code: 62. boom", code="EXECUTION_ERROR"))
    assert auth is not None and auth.user_hint
    assert syntax is not None and not syntax.user_hint
