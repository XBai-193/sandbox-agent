"""智能体装配：模型 + 工具 + 系统提示词。

用 LangChain 1.x 的 ``create_agent``（底层是 LangGraph 图），而不是已移除的
``AgentExecutor``/``create_tool_calling_agent``：这是当前版本唯一受支持的入口。
"""

from __future__ import annotations

import logging
from typing import Any

from langchain.agents import create_agent
from langchain.chat_models import init_chat_model
from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI

from .config import Settings
from .prompts import SKILL_RULES, SYSTEM_PROMPT
from .session import Session
from .skills import build_skills_middleware
from .tools import build_tools

logger = logging.getLogger(__name__)


class ReasoningChatModel(ChatOpenAI):
    """ChatOpenAI + 把网关的非标准"思考"字段接出来。

    vLLM 的 OpenAI 兼容端点把思考链放在 ``delta.reasoning``（不是标准的
    ``reasoning_content``），而 langchain-openai 明确不提取第三方扩展字段——
    思考内容在进入框架前就被丢掉，只留下 usage 里的 reasoning token 计数。
    这里只补这一件事：两种字段名都映射到 ``additional_kwargs["reasoning_content"]``，
    工具调用、usage、stream_options 等行为全部沿用父类。

    不做这个映射的后果是"思考期间前端一片空白"：用户只看到转圈，分不清是在想、
    在等上游，还是已经卡死。
    """

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict,
        default_chunk_class: type,
        base_generation_info: dict | None,
    ) -> Any:
        generation = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if generation is None:
            return None
        choices = chunk.get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            piece = delta.get("reasoning") or delta.get("reasoning_content")
            if piece:
                generation.message.additional_kwargs["reasoning_content"] = piece
        return generation


def build_chat_model(settings: Settings) -> Any:
    kwargs: dict[str, Any] = {
        "temperature": settings.temperature,
        "max_tokens": settings.max_tokens,
        # 流式：invoke 内部走 SSE，token 通过 on_llm_new_token 回调逐块吐出
        "streaming": settings.stream,
    }
    if settings.stream:
        # 流式响应默认不带 usage，必须显式要（OpenAI 的 stream_options.include_usage），
        # 否则 AIMessage.usage_metadata 为空、轨迹里的 tokens 永远是 null
        kwargs["stream_usage"] = settings.stream_usage
    if settings.reasoning_effort:
        # 思考档位（OpenAI 兼容字段）。网关默认 xhigh：遇到语义矛盾的问题会把整个
        # max_tokens 烧进思考链，正文与工具调用都没地方放（实测 4096/4096、正文 0 字）
        kwargs["reasoning_effort"] = settings.reasoning_effort
    api_key = settings.resolve_api_key()
    if api_key:
        kwargs["api_key"] = api_key
    if settings.model_base_url:
        kwargs["base_url"] = settings.model_base_url

    provider, _, name = settings.model.partition(":")
    if provider == "openai":
        # 走子类而不是 init_chat_model：只多一步"把非标准 reasoning 字段接出来"，
        # 其余行为与 ChatOpenAI 完全一致（init_chat_model 没法指定子类）
        return ReasoningChatModel(model=name or settings.model, **kwargs)
    return init_chat_model(settings.model, **kwargs)


def build_agent(session: Session, model: Any | None = None) -> Any:
    """装配智能体。``model`` 可注入，便于用脚本模型做确定性回归测试。"""
    tools = build_tools(session)
    logger.debug("工具清单：%s", [t.name for t in tools])
    # 技能中间件只做"发现 + 按需披露正文"，不含任何文件写入能力
    middleware = build_skills_middleware(session.settings)
    return create_agent(
        model=model if model is not None else build_chat_model(session.settings),
        tools=tools,
        system_prompt=SYSTEM_PROMPT + (SKILL_RULES if middleware else ""),
        middleware=middleware,
        name="data_analyst",
    )


def normalize_content(content: Any) -> str:
    """把模型返回的 content 统一成纯文本。

    不同 provider 对多模态/推理内容返回的块结构不一致（str / list[dict] / list[str]），
    这里只保留文本，避免上层到处做类型判断。
    """
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for block in content:
            if isinstance(block, str):
                chunks.append(block)
            elif isinstance(block, dict):
                text = block.get("text") or block.get("content")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(chunks)
    return str(content)


def trim_turns(messages: list[BaseMessage], max_turns: int) -> list[BaseMessage]:
    """按"轮"裁剪历史，避免把 AIMessage(tool_calls) 和对应 ToolMessage 拆散。

    工具结果被裁掉是安全的：沙箱状态还在，模型可以重新读取文件复核；
    但拆散 tool_calls 与 ToolMessage 会让 OpenAI 兼容接口直接报 400。
    """
    if not messages:
        return messages

    turns: list[list[BaseMessage]] = []
    current: list[BaseMessage] = []
    for message in messages:
        if message.type == "human" and current:
            turns.append(current)
            current = [message]
        else:
            current.append(message)
    if current:
        turns.append(current)

    if len(turns) <= max_turns:
        return messages
    return [message for turn in turns[-max_turns:] for message in turn]
