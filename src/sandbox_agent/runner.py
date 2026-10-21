"""一次问答的通用执行流程：CLI 与 HTTP 层共用。

把"追加用户消息 → 裁剪历史 → 调用智能体 → 回填消息 → 收集产物"收在一处，
避免终端和网页各写一份、行为慢慢分叉。

回调（callbacks）由调用方注入：CLI 打印到终端，Web 推 SSE 事件。
"""

from __future__ import annotations

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage

from .agent import normalize_content, trim_turns
from .errors import explain_model_error
from .session import Session


@dataclass(slots=True)
class TurnOutcome:
    answer: str = ""
    executions: int = 0
    elapsed_s: float = 0.0
    artifacts: list[Path] = field(default_factory=list)
    error: str | None = None
    hint: str | None = None
    interrupted: bool = False


def snapshot_artifacts(session: Session) -> dict[Path, float]:
    """记录产物目录当前状态（路径 → mtime），用于识别本轮新增或覆盖的文件。"""
    root = session.directory / "artifacts"
    if not root.exists():
        return {}
    return {path: path.stat().st_mtime for path in root.rglob("*") if path.is_file()}


def changed_artifacts(before: dict[Path, float], after: dict[Path, float]) -> list[Path]:
    return sorted(path for path, mtime in after.items() if before.get(path) != mtime)


def execute_turn(
    session: Session,
    agent: Any,
    history: list,
    question: str,
    *,
    callbacks: Sequence[BaseCallbackHandler] | None = None,
) -> TurnOutcome:
    note = session.attachment_note()
    history.append(HumanMessage(content=(note + question) if note else question))
    trimmed = trim_turns(history, session.settings.history_turns)

    executions_before = int(session.runtime.stats["executions"])
    artifacts_before = snapshot_artifacts(session)
    started = time.perf_counter()

    def elapsed() -> float:
        return round(time.perf_counter() - started, 2)

    try:
        result = agent.invoke(
            {"messages": trimmed},
            config={
                "recursion_limit": session.settings.max_steps,
                "callbacks": list(callbacks or []),
            },
        )
    except KeyboardInterrupt:
        if history and history[-1].type == "human":
            history.pop()  # 本轮没跑完，别把半截问题留在历史里
        return TurnOutcome(error="已中断本轮", interrupted=True, elapsed_s=elapsed())
    except Exception as exc:  # noqa: BLE001 - 单轮失败不应终止会话
        if history and history[-1].type == "human":
            history.pop()
        return TurnOutcome(
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
            hint=explain_model_error(exc),
            elapsed_s=elapsed(),
        )

    messages = result.get("messages", [])
    history.extend(messages[len(trimmed) :])

    answer = ""
    for message in reversed(messages):
        if message.type == "ai":
            answer = normalize_content(message.content).strip()
            if answer:
                break

    artifacts = changed_artifacts(artifacts_before, snapshot_artifacts(session))
    return TurnOutcome(
        answer=answer,
        executions=int(session.runtime.stats["executions"]) - executions_before,
        elapsed_s=elapsed(),
        artifacts=artifacts,
    )
