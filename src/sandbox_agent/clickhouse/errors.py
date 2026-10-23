"""错误翻译：把 ClickHouse 异常变成"下一步做什么"。

仿 errors.py 的 explain_model_error，但返回三项而不是字符串：
模型需要"别原样重试 + 改什么"，用户需要"改哪个配置"。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# ClickHouse 错误码 → (给模型的动作, 给用户的配置指引)
_CODE_TABLE: dict[int, tuple[str, str]] = {
    516: ("鉴权失败，不要重试同一连接；需要正确的用户名/密码", "核对 SANDBOX_AGENT_CH_USER / CH_PASSWORD"),
    62: ("SQL 语法错，按错误信息改写，不要原样重试", ""),
    60: ("表或库不存在，先用 ch_list_tables 确认库名与表名", ""),
    81: ("库不存在，先用 SHOW DATABASES 或 ch_list_tables 确认", ""),
    47: ("列名不存在，先用 ch_list_tables 看列名", ""),
    164: ("当前连接只读，写操作被服务端拒绝；本工具不支持写入", "readonly=1 是有意配置，不建议放开"),
    159: ("查询超时已被中断；缩小时间范围、加 PREWHERE 或先聚合", "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S"),
    241: ("内存超限；先聚合或减少 JOIN", ""),
    158: ("查询被中止", ""),
}

# 无 code 时按文本判定
_TEXT_RULES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("connection refused", "connection error", "failed to connect", "timed out connecting", "max retries"),
     "数据库连不上，不要原样重试；告知用户检查服务与网络", "确认 ClickHouse 可达；端口必须是 HTTP 8123（9000/9440 是原生协议端口）"),
    (("authentication failed", "invalid password", "unauthorized", "auth failed"),
     "鉴权失败，不要重试", "核对 SANDBOX_AGENT_CH_USER / CH_PASSWORD"),
    (("timeout exceeded", "timeout", "killed"),
     "查询超时；缩小范围或先聚合", "可调大 SANDBOX_AGENT_CH_QUERY_TIMEOUT_S"),
    (("unknown table", "unknown database", "doesn't exist"),
     "表/库不存在，先确认命名", ""),
    (("syntax error",),
     "SQL 语法错，改写后重试", ""),
    (("memory limit",),
     "内存超限；先聚合或减少 JOIN", ""),
)

_PASSWORD_HINT = re.compile(r"(?i)(password\s*[=:]\s*)\S+")


@dataclass(frozen=True, slots=True)
class Diagnosis:
    """错误的三段式表达：类别、给模型、给用户。"""

    category: str
    model_text: str
    user_hint: str

    def for_model(self) -> str:
        return f"── 失败原因 ──\n{self.model_text}"


def _scrub(message: str) -> str:
    return _PASSWORD_HINT.sub(r"\1***", message)


def explain_clickhouse_error(exc: BaseException) -> Diagnosis | None:
    """优先读结构化 ``code``，读不到再退回文本匹配；都不认识返回 None。"""
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code in _CODE_TABLE:
        model_text, user_hint = _CODE_TABLE[code]
        return Diagnosis(category=f"ch_code_{code}", model_text=model_text, user_hint=user_hint)

    message = _scrub(str(exc))
    lowered = message.lower()
    for needles, model_text, user_hint in _TEXT_RULES:
        if any(needle in lowered for needle in needles):
            return Diagnosis(category=needles[0].replace(" ", "_"), model_text=model_text, user_hint=user_hint)

    if code is not None:
        return Diagnosis(
            category=f"ch_code_{code}",
            model_text=f"查询失败（code={code}）：{message[:200]}",
            user_hint="",
        )
    return None


def classify(exc: BaseException) -> str:
    """给 trace 用的粗分类。"""
    diagnosis = explain_clickhouse_error(exc)
    return diagnosis.category if diagnosis else type(exc).__name__
