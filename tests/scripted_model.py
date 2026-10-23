"""离线脚本模型：按预设顺序返回消息，用来验证 harness 而不是模型能力。

为什么需要它：真实 LLM 的输出不稳定、要花钱、还可能因为额度问题跑不起来。
把模型替换成"回放脚本"，就能确定性验证：
上传 → 工具调用 → 容器执行 → 状态保留 → 产物回传 → 消息回填这条链路。
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult


class ScriptedChatModel(BaseChatModel):
    responses: list[AIMessage]
    cursor: int = 0

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        index = min(self.cursor, len(self.responses) - 1)
        self.cursor += 1
        return ChatResult(generations=[ChatGeneration(message=self.responses[index])])

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        return self


class StreamingScriptedModel(ScriptedChatModel):
    """按真实回调契约模拟流式：正文逐段吐 token，工具参数逐段吐 tool_call_chunks。

    真实模型（vLLM/OpenAI）在 streaming 模式下，`on_llm_new_token` 收到的
    是 ``ChatGenerationChunk``，工具参数在 ``chunk.message.tool_call_chunks`` 里。
    这里复刻同样的形态，才能测出 SSE 的 token/code 事件是否真的能用。
    """

    chunk_size: int = 16

    def _generate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: Any = None,
        **kwargs: Any,
    ) -> ChatResult:
        result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
        if run_manager is None:
            return result

        message = result.generations[0].message

        # 真实模型（vLLM / OpenAI）在 tool call 之前会先把正文吐完，
        # 再逐段吐工具参数。假模型必须复刻这个顺序，否则"调用工具前的旁白"
        # 这条路径永远测不到。
        text = str(message.content or "")
        if text:
            for start in range(0, len(text), self.chunk_size):
                piece = text[start : start + self.chunk_size]
                run_manager.on_llm_new_token(
                    piece,
                    chunk=ChatGenerationChunk(message=AIMessageChunk(content=piece)),
                )

        if getattr(message, "tool_calls", None):
            for index, call in enumerate(message.tool_calls):
                payload = json.dumps(call["args"], ensure_ascii=False)
                for start in range(0, len(payload), self.chunk_size):
                    fragment = payload[start : start + self.chunk_size]
                    run_manager.on_llm_new_token(
                        "",
                        chunk=ChatGenerationChunk(
                            message=AIMessageChunk(
                                content="",
                                tool_call_chunks=[
                                    {
                                        "name": call["name"],
                                        "args": fragment,
                                        "index": index,
                                        "id": call.get("id") or f"call-{index}",
                                    }
                                ],
                            )
                        ),
                    )
        return result
