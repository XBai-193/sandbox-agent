"""MCP 通道：run_sync 桥、工具发现缓存、错误归类。不连真实网关。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from langchain_core.messages import ToolMessage

from sandbox_agent.clickhouse.config import resolve_config
from sandbox_agent.clickhouse.mcp import (
    McpGateway,
    McpToolFailure,
    McpToolMissing,
    McpTransportError,
    message_text,
    parse_payload,
    run_sync,
)
from sandbox_agent.config import Settings


def settings(tmp_path: Path, **overrides: Any) -> Settings:
    return Settings(
        _env_file=None,
        ch_enabled=True,
        skills_dir=tmp_path / "skills",
        **overrides,
    )


def config(tmp_path: Path, **overrides: Any) -> Any:
    return resolve_config(settings(tmp_path, **overrides))


class FakeNative:
    """替代适配器产出的 ``StructuredTool``：只有 name 与异步调用。"""

    def __init__(self, name: str, *, result: Any = None, error: BaseException | None = None, delay: float = 0.0) -> None:
        self.name = name
        self._result = result
        self._error = error
        self._delay = delay
        self.calls: list[dict[str, Any]] = []

    async def ainvoke(self, arguments: dict[str, Any]) -> Any:
        self.calls.append(dict(arguments))
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._error is not None:
            raise self._error
        return self._result


def text_message(payload: dict[str, Any]) -> ToolMessage:
    return ToolMessage(content=[{"type": "text", "text": json.dumps(payload)}], tool_call_id="call-1")


def gateway_with(tmp_path: Path, tools: list[FakeNative], **overrides: Any) -> tuple[McpGateway, list[int]]:
    loads: list[int] = []

    def loader() -> list[FakeNative]:
        loads.append(1)
        return tools

    return McpGateway(config(tmp_path, **overrides), loader=loader), loads


# ---------- run_sync ----------


def test_run_sync_without_running_loop() -> None:
    async def answer() -> str:
        await asyncio.sleep(0, result=None)
        return "ok"

    assert run_sync(answer()) == "ok"


def test_run_sync_inside_running_loop() -> None:
    """Web 侧将来若在事件循环里调用，也要能跑，而不是把 RuntimeError 透给模型。"""

    async def outer() -> str:
        return run_sync(asyncio.sleep(0, result="nested"))

    assert asyncio.run(outer()) == "nested"


# ---------- 工具发现 ----------


def test_tools_loaded_once_and_cached(tmp_path: Path) -> None:
    gateway, loads = gateway_with(tmp_path, [FakeNative("execute_sql"), FakeNative("search_objects")])
    assert set(gateway.tools()) == {"execute_sql", "search_objects"}
    gateway.tools()
    assert loads == [1]


def test_tools_retry_after_failure(tmp_path: Path) -> None:
    """首次 tools/list 失败不能缓存空结果，否则一轮网络抖动会毁掉整个会话。"""
    calls: list[int] = []

    def loader() -> list[FakeNative]:
        calls.append(1)
        raise ConnectionError("refused")

    gateway = McpGateway(config(tmp_path), loader=loader)
    with pytest.raises(McpTransportError, match="无法连接 MCP 网关"):
        gateway.tools()
    with pytest.raises(McpTransportError):
        gateway.tools()
    assert len(calls) == 2


def test_empty_tool_list_is_transport_error(tmp_path: Path) -> None:
    gateway, _ = gateway_with(tmp_path, [])
    with pytest.raises(McpTransportError, match="没有返回任何工具"):
        gateway.tools()


def test_missing_tool_reports_available(tmp_path: Path) -> None:
    gateway, _ = gateway_with(tmp_path, [FakeNative("execute_sql")])
    with pytest.raises(McpToolMissing) as excinfo:
        gateway.call("nope", {}, timeout=5)
    assert excinfo.value.tool == "nope"
    assert excinfo.value.available == ("execute_sql",)
    assert "execute_sql" in str(excinfo.value)


# ---------- 调用 ----------


def test_call_returns_payload_and_passes_arguments(tmp_path: Path) -> None:
    native = FakeNative("execute_sql", result=text_message({"success": True, "data": {"rows": [{"a": 1}]}}))
    gateway, _ = gateway_with(tmp_path, [native])
    payload = gateway.call("execute_sql", {"sql": "SELECT 1"}, timeout=5)
    assert payload["data"]["rows"] == [{"a": 1}]
    assert native.calls == [{"sql": "SELECT 1"}]


def test_call_success_false_raises_tool_failure(tmp_path: Path) -> None:
    native = FakeNative(
        "execute_sql",
        result=text_message({"success": False, "error": "Unknown table expression identifier 'x'", "code": "EXECUTION_ERROR"}),
    )
    gateway, _ = gateway_with(tmp_path, [native])
    with pytest.raises(McpToolFailure) as excinfo:
        gateway.call("execute_sql", {"sql": "SELECT * FROM x"}, timeout=5)
    assert excinfo.value.code == "EXECUTION_ERROR"
    assert "Unknown table" in excinfo.value.message


def test_call_is_error_status_raises_tool_failure(tmp_path: Path) -> None:
    native = FakeNative("execute_sql", result=ToolMessage(content="boom", tool_call_id="c", status="error"))
    gateway, _ = gateway_with(tmp_path, [native])
    with pytest.raises(McpToolFailure, match="boom"):
        gateway.call("execute_sql", {"sql": "SELECT 1"}, timeout=5)


def test_call_timeout_becomes_transport_error(tmp_path: Path) -> None:
    native = FakeNative("execute_sql", delay=5.0)
    gateway, _ = gateway_with(tmp_path, [native])
    with pytest.raises(McpTransportError, match="超时"):
        gateway.call("execute_sql", {"sql": "SELECT 1"}, timeout=0.05)


def test_call_unexpected_exception_becomes_transport_error(tmp_path: Path) -> None:
    native = FakeNative("execute_sql", error=RuntimeError("session broke"))
    gateway, _ = gateway_with(tmp_path, [native])
    with pytest.raises(McpTransportError, match="session broke"):
        gateway.call("execute_sql", {"sql": "SELECT 1"}, timeout=5)


def test_parse_payload_rejects_garbage() -> None:
    with pytest.raises(McpToolFailure, match="空内容"):
        parse_payload("  ")
    with pytest.raises(McpToolFailure, match="不是 JSON"):
        parse_payload("<html>")
    with pytest.raises(McpToolFailure, match="未知结构"):
        parse_payload("[1, 2]")


def test_message_text_handles_blocks() -> None:
    message = ToolMessage(
        content=[{"type": "text", "text": "a"}, {"type": "text", "text": "b"}, "c"],
        tool_call_id="x",
    )
    assert message_text(message) == "a\nb\nc"
    assert message_text("plain") == "plain"


# ---------- 连接参数 ----------


def test_connection_uses_config_and_disables_terminate(tmp_path: Path) -> None:
    gateway = McpGateway(config(tmp_path, ch_mcp_url="http://gw.example:9000/mcp", ch_export_timeout_s=42))
    connection = gateway._connection()
    assert connection["url"] == "http://gw.example:9000/mcp"
    assert connection["transport"] == "streamable-http"
    assert connection["terminate_on_close"] is False
    assert connection["timeout"] == 42.0
    assert connection["sse_read_timeout"] == 42.0
    assert connection["httpx_client_factory"] == gateway._http_client


def test_http_client_bypasses_proxy_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class Recorder(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)
            super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(204)))

    monkeypatch.setattr(httpx, "AsyncClient", Recorder)
    gateway = McpGateway(config(tmp_path))
    gateway._http_client(headers={"X-Test": "1"})
    assert captured["trust_env"] is False
    assert captured["follow_redirects"] is True
    assert captured["headers"] == {"X-Test": "1"}


def test_http_client_can_opt_into_proxy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class Recorder(httpx.AsyncClient):
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)
            super().__init__(transport=httpx.MockTransport(lambda request: httpx.Response(204)))

    monkeypatch.setattr(httpx, "AsyncClient", Recorder)
    McpGateway(config(tmp_path, ch_mcp_trust_env=True))._http_client()
    assert captured["trust_env"] is True
