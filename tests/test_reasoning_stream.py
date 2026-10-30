"""思考内容透传：网关的 `delta.reasoning` → `additional_kwargs` → SSE `reasoning` 事件。

背景：vLLM 的 OpenAI 兼容端点把思考链放在非标准的 `delta.reasoning` 字段里，
langchain-openai 明确不提取第三方字段，于是思考在进入框架前就被丢掉——前端
在模型思考的两分钟里只能看到一个转圈。

这里守住三件事：
1. 子类确实把 `reasoning` / `reasoning_content` 提升到 additional_kwargs；
2. 普通正文与工具调用分片不受影响；
3. SSE 层把思考发成独立事件，不与正文 `token` 混在一起。
"""

from __future__ import annotations

from typing import Any

from langchain_core.messages import AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk

from sandbox_agent.agent import ReasoningChatModel, build_chat_model
from sandbox_agent.config import Settings
from sandbox_agent.server.app import TokenStream


def _model() -> ReasoningChatModel:
    return ReasoningChatModel(model="qwen-test", api_key="sk-test", base_url="http://127.0.0.1:9/v1")


def _chunk(delta: dict[str, Any], finish: str | None = None) -> dict[str, Any]:
    return {
        "id": "chatcmpl-test",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "qwen-test",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }


def test_reasoning_chunk_is_promoted_to_additional_kwargs() -> None:
    generation = _model()._convert_chunk_to_generation_chunk(_chunk({"reasoning": "先看结构"}), AIMessageChunk, None)
    assert generation is not None
    assert generation.message.additional_kwargs["reasoning_content"] == "先看结构"
    assert generation.message.content == ""


def test_standard_reasoning_content_is_also_accepted() -> None:
    """主流网关用 reasoning_content，两个名字都要认，否则换模型又要改一次。"""
    generation = _model()._convert_chunk_to_generation_chunk(
        _chunk({"reasoning_content": "另一种字段名"}), AIMessageChunk, None
    )
    assert generation is not None
    assert generation.message.additional_kwargs["reasoning_content"] == "另一种字段名"


def test_plain_content_chunk_stays_clean() -> None:
    """普通正文不能被写成思考，否则前端会把它塞进折叠面板。"""
    generation = _model()._convert_chunk_to_generation_chunk(_chunk({"content": "结论是 42"}), AIMessageChunk, None)
    assert generation is not None
    assert generation.message.content == "结论是 42"
    assert "reasoning_content" not in generation.message.additional_kwargs


def test_build_chat_model_uses_reasoning_subclass(settings: Settings) -> None:
    """openai 兼容网关必须走子类，否则思考永远进不了前端。"""
    # .env 里配了 medium，这里显式清空：只验证"未配置 → 不传"，与部署配置解耦
    model = build_chat_model(settings.model_copy(update={"reasoning_effort": ""}))
    assert isinstance(model, ReasoningChatModel)
    assert model.reasoning_effort is None


def test_token_stream_emits_reasoning_event() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    stream = TokenStream(lambda name, payload: events.append((name, payload)))
    chunk = ChatGenerationChunk(
        message=AIMessageChunk(content="", additional_kwargs={"reasoning_content": "先看结构"})
    )

    stream.on_llm_new_token("", chunk=chunk)

    assert events == [("reasoning", {"text": "先看结构"})]


def test_token_stream_keeps_content_and_reasoning_separate() -> None:
    events: list[tuple[str, dict[str, Any]]] = []
    stream = TokenStream(lambda name, payload: events.append((name, payload)))

    stream.on_llm_new_token("正文", chunk=ChatGenerationChunk(message=AIMessageChunk(content="正文")))

    assert events == [("token", {"text": "正文"})]
