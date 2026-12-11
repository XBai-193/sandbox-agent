"""网关自定义请求头：`SANDBOX_AGENT_MODEL_HEADERS` → ChatOpenAI.default_headers。

背景：OpenCode Go 这类网关靠 `x-opencode-session` 做路由与缓存，缺了直接 400
（`MissingSessionID`），而只用 `Authorization` 的普通 OpenAI 兼容端点不需要。
配置留空时必须一个头都不多发，否则会把别人的网关搞坏。
"""

from __future__ import annotations

import pytest

from sandbox_agent.agent import build_chat_model
from sandbox_agent.config import Settings


def test_model_headers_reach_the_client(settings: Settings) -> None:
    model = build_chat_model(
        settings.model_copy(update={"model_headers": {"x-opencode-session": "conv-1"}})
    )
    assert model.default_headers["x-opencode-session"] == "conv-1"


def test_no_headers_by_default(settings: Settings) -> None:
    model = build_chat_model(settings.model_copy(update={"model_headers": {}}))
    assert not model.default_headers


def test_headers_are_read_from_env_as_json(monkeypatch: pytest.MonkeyPatch, settings: Settings) -> None:
    """env 里是 JSON 字符串，必须能被解析成 dict；写错了启动就该报错。"""
    monkeypatch.setenv(
        "SANDBOX_AGENT_MODEL_HEADERS",
        '{"x-opencode-session": "from-env", "user-agent": "sandbox-agent/1.0"}',
    )
    parsed = Settings(
        data_dir=settings.data_dir,
        workspace_dir=settings.workspace_dir,
        skills_dir=settings.skills_dir,
        pg_enabled=False,
        pg_dsn=None,
    )
    assert parsed.model_headers == {
        "x-opencode-session": "from-env",
        "user-agent": "sandbox-agent/1.0",
    }
