"""模型侧异常 → 可执行建议。

单独成模块，是因为 CLI 与 HTTP 层都要用；放在 cli 里会形成反向依赖。
"""

from __future__ import annotations


def explain_model_error(exc: BaseException) -> str | None:
    """把模型侧异常翻译成"改哪个配置"，避免用户对着 400/401 猜。"""
    message = str(exc)
    lowered = message.lower()

    if "maximum context length" in lowered or "context length" in lowered:
        return (
            "输入 + 输出超出了模型上下文。最常见原因：SANDBOX_AGENT_MAX_TOKENS 设得过大——"
            "它是单次回复上限，不是上下文长度，请调到 4096~8192（改 .env 后重启）。"
        )
    if "401" in message or "invalid api key" in lowered or "unauthorized" in lowered:
        return "模型鉴权失败：核对 SANDBOX_AGENT_MODEL_API_KEY 与 SANDBOX_AGENT_MODEL_BASE_URL。"
    if "404" in message or "model not found" in lowered or "does not exist" in lowered:
        return "模型名或网关地址不对：核对 SANDBOX_AGENT_MODEL 与 base_url（可用 --doctor 看当前值）。"
    if "connection" in lowered or "timed out" in lowered or "timeout" in lowered:
        return "连不上模型服务：确认网关地址可达、vLLM 正在运行。"
    return None
