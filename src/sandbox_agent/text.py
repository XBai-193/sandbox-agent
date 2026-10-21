"""回显文本处理：去 ANSI、按需截断。

IPython 的 traceback 带颜色转义序列，直接回显给模型既浪费 token 又干扰阅读，
必须在进入上下文之前清掉。截断策略按"信息在哪一端"区分：
stdout 的结果通常在开头，traceback 的关键行在结尾。
"""

from __future__ import annotations

import re

_ANSI = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n")


def truncate(text: str, limit: int, *, keep: str = "head") -> tuple[str, int]:
    """截断到 ``limit`` 字符，返回 (文本, 被省略的字符数)。

    keep="head" 保留开头（结果表格），keep="tail" 保留结尾（异常栈）。
    """
    if limit <= 0 or len(text) <= limit:
        return text, 0
    omitted = len(text) - limit
    marker = f"\n…[已省略 {omitted} 字符]…\n"
    if keep == "tail":
        return marker + text[-limit:], omitted
    if keep == "middle":
        head = int(limit * 0.6)
        return text[:head] + marker + text[-(limit - head) :], omitted
    return text[:limit] + marker, omitted
