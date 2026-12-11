"""MCP 通道：用 LangChain 官方适配器发现并调用 db-hub-mcp 的工具。

为什么适配器产出的工具不能直接挂给模型：适配器的 ``StructuredTool`` 只有 ``coroutine``
（见 ``langchain_mcp_adapters/tools.py``），而 ``langchain_core`` 在 ``func`` 为空时
``_run()`` 会直接抛 ``NotImplementedError``；本项目的轮次执行是**同步**的
（``runner.py`` 的 ``execute_turn`` 跑在 CLI 主线程或 Web 的后台线程里，ADR-023），
所以必须在外面包一层同步门面（``ch_*`` 工具），由 :func:`run_sync` 驱动异步工具。

为什么每个调用都会新建一个 MCP session：这是 ``MultiServerMCPClient`` 的设计
（源码注释 "A new session will be created for each tool call"）。调用量是"每轮几次查询"，
握手开销可以忽略；换来的是不需要维护长连接与重连逻辑。
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
from collections.abc import Callable, Coroutine, Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Protocol, runtime_checkable

import httpx

from .config import McpConfig

logger = logging.getLogger(__name__)


class McpTransportError(RuntimeError):
    """网关连不上、握手失败、调用超时——都不是模型改写 SQL 能解决的。"""


class McpToolFailure(RuntimeError):
    """网关明确报告失败（``isError`` 或 ``success: false``），message 原样回给模型。"""

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.code = code


class McpToolMissing(RuntimeError):
    """网关没有暴露我们配置的工具名（换了网关或工具改名）。"""

    def __init__(self, tool: str, available: Sequence[str]) -> None:
        self.tool = tool
        self.available = tuple(available)
        shown = ", ".join(self.available) or "（空）"
        super().__init__(f"网关没有暴露工具 {tool}；现有工具：{shown}")


def run_sync(coro: Coroutine[Any, Any, Any]) -> Any:
    """在同步上下文里跑协程。

    调用方（CLI 主线程 / Web 后台线程）通常没有事件循环，``asyncio.run`` 直接可用；
    万一将来被放进已有 loop 的上下文（例如异步服务器里），就换一个专用线程跑，
    而不是把 ``asyncio.run`` 的 RuntimeError 透给模型。
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="mcp-sync") as pool:
        return pool.submit(asyncio.run, coro).result()


def message_text(message: Any) -> str:
    """从 ``ToolMessage`` 里拼出文本内容（可能是 str，也可能是内容块列表）。"""
    content = getattr(message, "content", message)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text") or ""))
        return "\n".join(part for part in parts if part)
    return str(content or "")


def parse_payload(text: str) -> dict[str, Any]:
    """把网关返回的 JSON 文本解析成 dict；失败一律翻译成 ``McpToolFailure``。"""
    stripped = (text or "").strip()
    if not stripped:
        raise McpToolFailure("网关返回了空内容")
    try:
        payload = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise McpToolFailure(f"网关返回的不是 JSON：{stripped[:200]}") from exc
    if not isinstance(payload, dict):
        raise McpToolFailure(f"网关返回了未知结构：{stripped[:200]}")

    if payload.get("success") is False:
        raise McpToolFailure(
            str(payload.get("error") or "网关报告失败"),
            code=str(payload.get("code") or ""),
        )
    return payload


def _failure_from_text(text: str, tool: str) -> McpToolFailure:
    """``isError=true`` 时内容可能是 JSON（db-hub）也可能是纯文本（别的网关）。"""
    try:
        payload = json.loads((text or "").strip())
    except json.JSONDecodeError:
        return McpToolFailure(text.strip()[:800] or f"{tool} 调用失败（网关未给原因）")
    if isinstance(payload, dict):
        return McpToolFailure(
            str(payload.get("error") or payload.get("message") or text.strip()[:800]),
            code=str(payload.get("code") or ""),
        )
    return McpToolFailure(text.strip()[:800])


@runtime_checkable
class SqlGateway(Protocol):
    """取数门面依赖的最小接口；测试用假实现替换，不碰网络。"""

    config: McpConfig

    def call(self, tool: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]: ...


class McpGateway:
    """同步门面：懒加载原生工具，并把每次调用跑成一次 MCP session。"""

    def __init__(
        self,
        config: McpConfig,
        *,
        loader: Callable[[], Sequence[Any]] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config
        self._loader = loader
        self._transport = transport
        self._tools: dict[str, Any] | None = None
        self._lock = threading.Lock()

    # ---------- 连接 ----------
    def _connection(self) -> dict[str, Any]:
        return {
            "transport": self.config.transport,
            "url": self.config.url,
            "headers": self.config.header_dict,
            # 连接级的读超时按"导出总时限"取上界，单次调用再用 asyncio.wait_for 收紧
            "timeout": float(self.config.export_timeout),
            "sse_read_timeout": float(self.config.export_timeout),
            # 网关是无状态服务：退出时发 DELETE 只会换来 405/404
            "terminate_on_close": False,
            "httpx_client_factory": self._http_client,
        }

    def _http_client(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx.Timeout | None = None,
        auth: Any = None,
    ) -> httpx.AsyncClient:
        """自定义 httpx 客户端。

        本机与内网服务常被系统 HTTP 代理劫持（``HTTP_PROXY``），默认 ``trust_env=False``
        绕过；需要走代理访问网关时把 ``SANDBOX_AGENT_CH_MCP_TRUST_ENV`` 打开。
        """
        kwargs: dict[str, Any] = {
            "headers": headers,
            "timeout": timeout,
            "auth": auth,
            "follow_redirects": True,
            "trust_env": self.config.trust_env,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    def _client(self) -> Any:
        from langchain_mcp_adapters.client import MultiServerMCPClient

        return MultiServerMCPClient({self.config.server: self._connection()})

    def _load_from_gateway(self) -> Sequence[Any]:
        return run_sync(self._client().get_tools(server_name=self.config.server))

    # ---------- 工具发现 ----------
    def tools(self) -> dict[str, Any]:
        """懒加载并缓存原生工具；加载失败不缓存，下次调用会重试。"""
        if self._tools is not None:
            return self._tools
        with self._lock:
            if self._tools is not None:
                return self._tools
            try:
                loaded = self._loader() if self._loader is not None else self._load_from_gateway()
            except (McpTransportError, McpToolFailure):
                raise
            except Exception as exc:
                raise McpTransportError(f"无法连接 MCP 网关 {self.config.url}：{type(exc).__name__}: {exc}") from exc

            mapping = {str(getattr(tool, "name", "")): tool for tool in loaded if getattr(tool, "name", "")}
            if not mapping:
                raise McpTransportError(f"MCP 网关 {self.config.url} 没有返回任何工具（tools/list 为空）")
            logger.info("MCP 网关 %s 可用工具：%s", self.config.url, ", ".join(sorted(mapping)))
            self._tools = mapping
            return mapping

    # ---------- 调用 ----------
    def call(self, tool: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        available = self.tools()
        native = available.get(tool)
        if native is None:
            raise McpToolMissing(tool, sorted(available))

        try:
            message = run_sync(asyncio.wait_for(native.ainvoke(arguments), timeout))
        except (McpToolFailure, McpToolMissing, McpTransportError):
            raise
        except TimeoutError as exc:
            raise McpTransportError(f"调用 MCP 工具 {tool} 超时（{timeout:.0f} 秒）") from exc
        except Exception as exc:
            raise McpTransportError(f"调用 MCP 工具 {tool} 失败：{type(exc).__name__}: {exc}") from exc

        text = message_text(message)
        if getattr(message, "status", None) == "error":
            raise _failure_from_text(text, tool)
        return parse_payload(text)

    def close(self) -> None:
        """无状态网关没有需要关闭的长连接；保留方法是为了和旧 client 的调用点对齐。"""
        self._tools = None
