"""轮次与"伪人类消息"的判据：只在这里定义一次，runner 与持久层共用。

背景：``SkillsMiddleware`` 注入的技能正文、截断续写提示、格式返工提示都是
``HumanMessage`` 形状，但它们不是用户提问。按 ``type == "human"`` 切轮会把一轮
劈成两轮（8 轮窗口实际只剩 4 轮），回看视图里也会凭空多出"用户说的话"。

单独成模块是为了避免 ``runner`` ↔ 持久层互相 import：判据只依赖 typing。
"""

from __future__ import annotations

from typing import Any

PINNED_SOURCE = "pinned_skill"
CONTINUE_SOURCE = "truncation_continue"
REVISION_SOURCE = "format_revision"

SYNTHETIC_SOURCES = frozenset({PINNED_SOURCE, CONTINUE_SOURCE, REVISION_SOURCE})


def is_synthetic_human(message: Any) -> bool:
    """这条消息是不是"人类外观、系统注入"。"""
    if getattr(message, "type", "") != "human":
        return False
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return kwargs.get("lc_source") in SYNTHETIC_SOURCES


def is_real_turn_start(message: Any) -> bool:
    """轮次边界：真人才算一轮的开始。"""
    return getattr(message, "type", "") == "human" and not is_synthetic_human(message)
