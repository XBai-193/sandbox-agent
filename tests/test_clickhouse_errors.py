"""错误翻译：优先结构化 code，其次文本。"""

from __future__ import annotations

import pytest

from sandbox_agent.clickhouse.errors import explain_clickhouse_error


class FakeChError(Exception):
    """复刻 clickhouse-connect 的 DatabaseError：message 里带 code，属性上有 code。"""

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code


@pytest.mark.parametrize(
    "code,needle",
    [
        (516, "鉴权失败"),
        (62, "语法错"),
        (60, "表或库不存在"),
        (81, "库不存在"),
        (47, "列名不存在"),
        (164, "只读"),
        (159, "超时"),
        (241, "内存超限"),
    ],
)
def test_code_is_primary_signal(code: int, needle: str) -> None:
    diagnosis = explain_clickhouse_error(FakeChError("boom", code=code))
    assert diagnosis is not None
    assert needle in diagnosis.model_text
    assert diagnosis.category == f"ch_code_{code}"


def test_code_wins_over_misleading_text() -> None:
    """文案里出现 timeout，但 code 是鉴权失败 —— 以 code 为准。"""
    diagnosis = explain_clickhouse_error(FakeChError("connection timed out", code=516))
    assert diagnosis is not None
    assert "鉴权" in diagnosis.model_text


def test_unknown_code_still_reports() -> None:
    diagnosis = explain_clickhouse_error(FakeChError("weird", code=9999))
    assert diagnosis is not None
    assert "9999" in diagnosis.model_text


@pytest.mark.parametrize(
    "message,needle",
    [
        ("Connection refused", "连不上"),
        ("Failed to connect to server", "连不上"),
        ("Authentication failed for user", "鉴权失败"),
        ("Timeout exceeded", "超时"),
        ("Syntax error near FROM", "语法错"),
        ("Unknown table expression identifier", "不存在"),
        ("Memory limit exceeded", "内存超限"),
    ],
)
def test_text_fallback_when_no_code(message: str, needle: str) -> None:
    diagnosis = explain_clickhouse_error(RuntimeError(message))
    assert diagnosis is not None
    assert needle in diagnosis.model_text


def test_password_is_scrubbed() -> None:
    diagnosis = explain_clickhouse_error(RuntimeError("auth failed password=hunter2"))
    assert diagnosis is not None
    assert "hunter2" not in diagnosis.model_text


def test_unknown_error_returns_none() -> None:
    assert explain_clickhouse_error(RuntimeError("something entirely unexpected")) is None


def test_user_hint_only_when_actionable() -> None:
    auth = explain_clickhouse_error(FakeChError("x", code=516))
    syntax = explain_clickhouse_error(FakeChError("x", code=62))
    assert auth is not None and auth.user_hint
    assert syntax is not None and not syntax.user_hint
