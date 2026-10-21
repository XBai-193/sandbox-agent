"""集中配置：所有可调参数都在这里，避免散落在模块里的魔法值。

设计取舍：
- 用 pydantic-settings 而非手写 os.getenv：类型/范围校验前置，配置错误在启动时暴露。
- 沙箱相关参数与 LLM 参数分开命名空间，便于把沙箱配置整体替换（例如换成 k8s 后端）。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# 用户可能已在本机设置这些变量；按顺序回退，避免为了跑起来还要再导一遍 key。
_API_KEY_ENV_FALLBACKS = (
    "SANDBOX_AGENT_MODEL_API_KEY",
    "OPENAI_API_KEY",
    "DEEPSEEK_API_KEY",
    "DASHSCOPE_API_KEY",
    "SiliconFlow_API_KEY",
    "MIMO_API_KEY",
)


class Settings(BaseSettings):
    """运行时配置。环境变量前缀 ``SANDBOX_AGENT_``，也可写在 .env 里。"""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="SANDBOX_AGENT_",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- LLM ----------
    model: str = Field(
        default="openai:gpt-4o-mini",
        description="传给 langchain.init_chat_model 的模型标识，如 openai:gpt-4o-mini / deepseek:deepseek-chat",
    )
    model_base_url: str | None = Field(
        default=None,
        description="OpenAI 兼容网关地址；使用自建/第三方网关时填写",
    )
    model_api_key: SecretStr | None = Field(default=None, description="模型 API Key")
    temperature: float = Field(default=0.0, ge=0.0, le=2.0)
    stream: bool = Field(
        default=True,
        description="模型流式输出：Web 端逐字显示答案与正在生成的代码；CLI 行为不变",
    )
    max_tokens: int = Field(
        default=4096,
        ge=256,
        le=32768,
        description=(
            "单次回复的 token 上限，**不是上下文长度**。"
            "设成等于模型的 max_model_len 会让输入预算变成 0（vLLM 直接 400）。"
        ),
    )

    # ---------- 沙箱 ----------
    image: str = Field(default="sandbox-agent-runtime:py313", description="沙箱运行时镜像")
    network_mode: Literal["none", "bridge"] = Field(
        default="none",
        description="none=完全断网（默认）；bridge=允许出网，仅用于调试",
    )
    mem_limit: str = Field(default="2g")
    pids_limit: int = Field(default=256, ge=32)
    cell_timeout_s: int = Field(default=90, ge=5, le=600, description="单次代码执行超时（秒）")
    session_ttl_s: int = Field(
        default=3600, ge=60, description="容器最大存活时间，超时后 llm-sandbox 自动回收"
    )
    max_output_chars: int = Field(default=8000, ge=1000, description="stdout/stderr 回显上限")
    max_artifact_mb: int = Field(default=5, ge=1, le=200, description="单个产物回传上限（MB）")
    max_charts_per_exec: int = Field(default=4, ge=1, le=12, description="单次执行最多接受几张交互图表")

    # ---------- 智能体 ----------
    max_steps: int = Field(default=40, ge=4, description="单轮对话内 LangGraph 最大节点步数")
    history_turns: int = Field(default=8, ge=1, description="发送给模型的历史轮数上限")
    max_upload_mb: int = Field(default=50, ge=1)
    max_sessions: int = Field(default=3, ge=1, le=10, description="Web 模式同时保留的会话数")

    # ---------- 路径 ----------
    data_dir: Path = Field(default=Path("data"), description="上传文件在本机的暂存目录")
    workspace_dir: Path = Field(default=Path("workspace"), description="产物与轨迹输出目录")

    @field_validator("model")
    @classmethod
    def _require_provider_prefix(cls, value: str) -> str:
        # init_chat_model 需要 "provider:model" 形式；只写模型名时按 OpenAI 兼容处理。
        return value if ":" in value else f"openai:{value}"

    def resolve_api_key(self) -> str | None:
        """优先使用显式配置，其次按常见环境变量回退。"""
        if self.model_api_key is not None:
            return self.model_api_key.get_secret_value()
        for name in _API_KEY_ENV_FALLBACKS:
            value = os.getenv(name)
            if value:
                return value
        return None

    def ensure_dirs(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.workspace_dir.mkdir(parents=True, exist_ok=True)


def load_settings(**overrides: object) -> Settings:
    return Settings(**overrides)
