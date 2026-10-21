"""工具集合装配。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .execute import build_execute_tool
from .files import build_file_tools

if TYPE_CHECKING:
    from ..session import Session


def build_tools(session: Session):
    """按"能力"组装工具：执行（手脚）+ 感知（文件清单/结构）。"""
    return [build_execute_tool(session.runtime, session.settings), *build_file_tools(session)]


__all__ = ["build_tools"]
