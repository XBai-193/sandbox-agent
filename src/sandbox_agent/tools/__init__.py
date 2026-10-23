"""工具集合装配。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .execute import build_execute_tool
from .files import build_file_tools
from .skills import build_skill_tools

if TYPE_CHECKING:
    from ..session import Session


def build_tools(session: Session):
    """按"能力"组装工具：执行（手脚）+ 感知（文件清单/结构）+ 技能 + 可选外部数据源。

    ``ch_*`` 保持在最后：它们是可选外部源，排在尾部便于测试断言与阅读顺序。
    """
    tools = [
        build_execute_tool(session.runtime, session.settings),
        *build_file_tools(session),
        *build_skill_tools(session),
    ]
    if session.settings.ch_enabled:
        from ..clickhouse import build_clickhouse_tools

        tools.extend(build_clickhouse_tools(session))
    return tools


__all__ = ["build_tools"]
