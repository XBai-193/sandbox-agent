"""连接配置优先级与脱敏。"""

from __future__ import annotations

import pytest

from sandbox_agent.clickhouse.config import resolve_config
from sandbox_agent.config import Settings


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "CLICKHOUSE_HOST",
        "CLICKHOUSE_PORT",
        "CLICKHOUSE_USER",
        "CLICKHOUSE_PASSWORD",
        "CLICKHOUSE_DATABASE",
        "CLICKHOUSE_SECURE",
    ):
        monkeypatch.delenv(name, raising=False)


def test_defaults_when_nothing_configured() -> None:
    config = resolve_config(Settings(_env_file=None))
    assert config.host == "localhost"
    assert config.port == 8123
    assert config.user == "default"
    assert config.password == ""
    assert config.database == "default"


def test_bare_clickhouse_env_is_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLICKHOUSE_HOST", "172.16.6.253")
    monkeypatch.setenv("CLICKHOUSE_PORT", "8123")
    monkeypatch.setenv("CLICKHOUSE_USER", "analyst")
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "secret")
    config = resolve_config(Settings(_env_file=None))
    assert config.host == "172.16.6.253"
    assert config.user == "analyst"
    assert config.password == "secret"


def test_explicit_settings_beat_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLICKHOUSE_HOST", "10.0.0.1")
    config = resolve_config(Settings(_env_file=None, ch_host="172.16.6.253"))
    assert config.host == "172.16.6.253"


def test_empty_password_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLICKHOUSE_PASSWORD", "from-env")
    config = resolve_config(Settings(_env_file=None, ch_password=""))
    # 显式传空串表示"就要空密码"，不能被环境变量覆盖
    assert config.password == ""


def test_secure_changes_default_port() -> None:
    assert resolve_config(Settings(_env_file=None, ch_secure=True)).port == 8443
    assert resolve_config(Settings(_env_file=None, ch_secure=False)).port == 8123


def test_masked_hides_password() -> None:
    config = resolve_config(Settings(_env_file=None, ch_password="hunter2"))
    masked = config.masked
    assert masked["password"] == "***"
    assert "hunter2" not in str(masked)


def test_masked_shows_empty_password_explicitly() -> None:
    config = resolve_config(Settings(_env_file=None, ch_password=""))
    assert config.masked["password"] == "(空)"


def test_endpoint_has_no_credentials() -> None:
    config = resolve_config(Settings(_env_file=None, ch_host="db.internal", ch_port=8123, ch_password="x"))
    assert config.endpoint == "http://db.internal:8123"
    assert "x" not in config.endpoint


def test_export_limits_are_independent_of_query_limits() -> None:
    config = resolve_config(Settings(_env_file=None, ch_max_rows=200, ch_export_max_rows=500_000))
    assert config.max_rows == 200
    assert config.export_max_rows == 500_000


def test_ch_enabled_defaults_off() -> None:
    """默认不注册 ch_* 工具：没配 ClickHouse 的会话不该凭空多 3 个必失败工具。"""
    assert Settings(_env_file=None).ch_enabled is False
