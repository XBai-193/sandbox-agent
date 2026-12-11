"""错误翻译：把网关与 ClickHouse 的错误变成"下一步做什么"。

三层来源，按可信度从高到低读：
1. 网关给的结构化 ``code``（``SCHEMA_NOT_FOUND`` / ``EXECUTION_ERROR`` …）；
2. ClickHouse 嵌在文本里的 ``Code: 62``（db-hub 原样透传 driver 的报错）；
3. 纯文本规则（表不存在、语法错、内存超限…）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .mcp import McpToolFailure, McpToolMissing, McpTransportError

# ClickHouse 错误码 → (给模型的动作, 给用户的配置指引)
_CODE_TABLE: dict[int, tuple[str, str]] = {
    516: ("鉴权失败，不要重试同一连接；需要网关侧的正确凭据", "核对 db-hub-mcp 的 ClickHouse 连接配置"),
    62: ("SQL 语法错，按错误信息改写，不要原样重试", ""),
    60: ("表不存在，先用 ch_list_tables 确认库名与表名", ""),
    81: ("库不存在，先用 ch_list_tables 或 SHOW DATABASES 确认", ""),
    47: ("列名不存在，先用 ch_list_tables 看列名", ""),
    164: ("数据库连接是只读的，写入被服务端拒绝；本工具不支持写入", "readonly 是有意配置，不建议放开"),
    159: ("查询超时已被中断；缩小时间范围、加 PREWHERE 或先聚合", "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S"),
    241: ("内存超限；先聚合或减少 JOIN", ""),
    158: ("查询被中止（可能超过客户端时限）", "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S"),
}

# 网关自己的错误码（db-hub 的 code 字段）
_DB_CODE_HINTS: dict[str, tuple[str, str]] = {
    "SCHEMA_NOT_FOUND": ("库名不存在。先用 ch_list_tables 不传库名列出可用库", ""),
    "TABLE_NOT_FOUND": ("表名不存在。先用 ch_list_tables 确认库名与表名", ""),
    "COLUMN_NOT_FOUND": ("列名不存在。先用 ch_list_tables 看列名与类型", ""),
    "INVALID_PATTERN": ("搜索模式不合法：pattern 用完整表名或 % 通配", ""),
    "INVALID_OBJECT_TYPE": ("object_type 不合法：使用 schema / table / column", ""),
    "CONNECTION_ERROR": (
        "网关连不上数据库，不要原样重试；告知用户检查网关的数据库连接",
        "检查 db-hub-mcp 的 ClickHouse 连接配置与网络",
    ),
    "TIMEOUT": ("网关调用超时；缩小范围或先聚合", "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S"),
}

# 无 code 时按文本判定
_TEXT_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (
        (
            "connection refused",
            "connection reset",
            "connection error",
            "failed to connect",
            "timed out connecting",
            "max retries",
            "name or service not known",
        ),
        "数据库连不上，不要原样重试；告知用户检查网关与数据库",
        "确认 db-hub-mcp 已启动、SANDBOX_AGENT_CH_MCP_URL 正确",
    ),
    (
        ("authentication failed", "invalid password", "unauthorized", "auth failed"),
        "鉴权失败，不要重试",
        "核对网关的数据库凭据 / SANDBOX_AGENT_CH_MCP_HEADERS",
    ),
    (
        ("timeout exceeded", "timed out", "timeout", "killed"),
        "查询超时；缩小范围或先聚合",
        "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S / CH_EXPORT_TIMEOUT_S",
    ),
    (
        ("unknown table expression", "unknown table", "unknown database", "doesn't exist", "does not exist"),
        "表/库不存在，先用 ch_list_tables 确认命名",
        "",
    ),
    (("unknown identifier", "missing columns"), "列名不存在，先用 ch_list_tables 看列名", ""),
    (("syntax error",), "SQL 语法错，改写后重试", ""),
    (("memory limit",), "内存超限；先聚合或减少 JOIN", ""),
    (("readonly",), "数据库只读，写操作被拒绝；本工具不支持写入", ""),
)

_CH_CODE_RE = re.compile(r"(?:Code:\s*|code=)(\d{1,6})", re.IGNORECASE)
_SECRET_HINT = re.compile(r"(?i)((?:password|token|secret|authorization)\s*[=:]\s*)\S+")
_URL_CREDENTIAL = re.compile(r"(?i)(\w+://)[^/@\s]+@")


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """错误的三段式表达：类别、给模型、给用户。"""

    category: str
    model_text: str
    user_hint: str

    def for_model(self) -> str:
        return f"── 失败原因 ──\n{self.model_text}"


def _scrub(message: str) -> str:
    text = _SECRET_HINT.sub(r"\1***", message)
    return _URL_CREDENTIAL.sub(r"\1***@", text)


def _from_ch_code(code: int) -> Diagnosis:
    model_text, user_hint = _CODE_TABLE[code]
    return Diagnosis(category=f"ch_code_{code}", model_text=model_text, user_hint=user_hint)


def explain_clickhouse_error(exc: BaseException) -> Diagnosis | None:
    """把异常翻译成三段式；完全不认识的返回 None（调用方再兜底）。"""
    if isinstance(exc, McpToolMissing):
        return Diagnosis(
            category="mcp_tool_missing",
            model_text=f"网关没有暴露工具 {exc.tool}；现有工具：{', '.join(exc.available) or '（空）'}",
            user_hint=(
                "检查 SANDBOX_AGENT_CH_MCP_TOOL_QUERY / CH_MCP_TOOL_OBJECTS 是否与网关一致，"
                "或先 curl 一下网关的 tools/list"
            ),
        )

    if isinstance(exc, McpTransportError):
        message = _scrub(str(exc))
        if "超时" in message or "timeout" in message.lower():
            return Diagnosis(
                category="mcp_timeout",
                model_text="网关调用超时，查询已被放弃；缩小时间范围或先聚合再查",
                user_hint="可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S / CH_EXPORT_TIMEOUT_S",
            )
        return Diagnosis(
            category="mcp_transport",
            model_text=f"连不上数据库网关：{message[:200]}",
            user_hint=(
                "确认 db-hub-mcp 已启动、SANDBOX_AGENT_CH_MCP_URL 正确；"
                "本机访问内网网关若被系统代理劫持，保持 SANDBOX_AGENT_CH_MCP_TRUST_ENV=0"
            ),
        )

    message = _scrub(str(exc))

    if isinstance(exc, McpToolFailure):
        matched = _CH_CODE_RE.search(message)
        if matched:
            code = int(matched.group(1))
            if code in _CODE_TABLE:
                return _from_ch_code(code)
        if exc.code in _DB_CODE_HINTS:
            model_text, user_hint = _DB_CODE_HINTS[exc.code]
            return Diagnosis(category=f"mcp_{exc.code.lower()}", model_text=model_text, user_hint=user_hint)

    matched = _CH_CODE_RE.search(message)
    if matched:
        code = int(matched.group(1))
        if code in _CODE_TABLE:
            return _from_ch_code(code)

    lowered = message.lower()
    for needles, model_text, user_hint in _TEXT_RULES:
        if any(needle in lowered for needle in needles):
            return Diagnosis(category=needles[0].replace(" ", "_"), model_text=model_text, user_hint=user_hint)

    if isinstance(exc, McpToolFailure):
        return Diagnosis(
            category=f"mcp_{exc.code.lower() or 'failure'}",
            model_text=f"网关报告失败：{message[:300]}",
            user_hint="",
        )
    return None


def classify(exc: BaseException) -> str:
    """给 trace 用的粗分类。"""
    diagnosis = explain_clickhouse_error(exc)
    return diagnosis.category if diagnosis else type(exc).__name__
