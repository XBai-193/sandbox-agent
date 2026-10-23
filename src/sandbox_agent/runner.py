"""一次问答的通用执行流程：CLI 与 HTTP 层共用。

把"追加用户消息 → 裁剪历史 → 调用智能体 → 回填消息 → 收集产物"收在一处，
避免终端和网页各写一份、行为慢慢分叉。

回调（callbacks）由调用方注入：CLI 打印到终端，Web 推 SSE 事件。
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage

from .agent import normalize_content, trim_turns
from .errors import explain_model_error
from .sandbox.pool import LeaseTimeout
from .sandbox.runtime import SandboxUnavailable
from .session import Session
from .skills import match_skills, scan_skills


def _is_pinned_skill(message: Any) -> bool:
    """``SkillsMiddleware`` 的 pinned 正文是以 HumanMessage 形式插进对话的。

    这类消息只服务于"本轮把口径喂给模型"，不该沉淀进历史——否则每轮一份，
    几轮就把上下文占满，而且模型会看到重复三遍的同一段说明。
    """
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return kwargs.get("lc_source") == "pinned_skill"


def skills_to_pin(session: Session, question: str) -> list[str]:
    """关键词命中就先 pin 一次，作为"固定口径一定进上下文"的确定性兜底。

    没命中也不报错：技能索引仍写在系统提示里，模型自己读全文的路始终有效。
    每个技能每个会话只 pin 一次，之后靠留在历史里的那份正文。
    """
    settings = session.settings
    if not settings.skills_enabled:
        return []
    skills = scan_skills(settings)
    if not skills:
        return []
    hits = match_skills(question, skills, limit=settings.skills_match_limit)
    fresh = [skill.name for skill in hits if skill.name not in session.pinned_skills]
    session.pinned_skills.update(fresh)
    return fresh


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
    on_wait: Callable[[Any], None] | None = None,
) -> TurnOutcome:
    # 先确保有容器：池可能满，排队发生在写历史之前，避免把半截问题留在 context 里
    queued_at = time.perf_counter()
    try:
        session.ensure_runtime(on_wait=on_wait)
    except (SandboxUnavailable, LeaseTimeout) as exc:
        return TurnOutcome(
            error=f"沙箱不可用：{exc}",
            hint="稍后重试；若持续出现，检查 Docker 是否运行，并看 /api/health 的 pool 指标。",
            elapsed_s=round(time.perf_counter() - queued_at, 2),
        )

    note = session.attachment_note()
    history.append(HumanMessage(content=(note + question) if note else question))
    trimmed = trim_turns(history, session.settings.history_turns)

    payload: dict[str, Any] = {"messages": trimmed}
    pinned = skills_to_pin(session, question)
    if pinned:
        payload["pinned_skills"] = pinned

    executions_before = int(session.runtime.stats["executions"])
    artifacts_before = snapshot_artifacts(session)
    started = time.perf_counter()

    def elapsed() -> float:
        return round(time.perf_counter() - started, 2)

    try:
        result = agent.invoke(
            payload,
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
    history.extend(message for message in messages[len(trimmed) :] if not _is_pinned_skill(message))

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
