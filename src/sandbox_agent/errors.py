"""模型侧异常 → 可执行建议。

单独成模块，是因为 CLI 与 HTTP 层都要用；放在 cli 里会形成反向依赖。
"""

from __future__ import annotations


def explain_model_error(exc: BaseException) -> str | None:
    """把模型侧异常翻译成"改哪个配置"，避免用户对着 400/401 猜。"""
    message = str(exc)
    lowered = message.lower()

    # 容器/Docker 错误必须先于 "404" 判断：docker.errors.NotFound 的文本同样以
    # "404 Client Error ..." 开头，误判成模型名/网关错误会把排查方向带偏。
    if (
        type(exc).__module__.startswith("docker.")
        or "http+docker://" in message
        or "no such container" in lowered
    ):
        return (
            "沙箱容器已失效（可能被回收或外部删除），系统会在下次使用时自动重建并重放"
            "已上传文件；若持续失败，请检查 Docker 与 /api/health/detail 的 pool 指标。"
        )
    if "cannot connect to the docker daemon" in lowered or "error while fetching server api" in lowered:
        return "连不上 Docker：确认 Docker Desktop 已启动，或检查 DOCKER_HOST 是否指向正确的端点。"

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
