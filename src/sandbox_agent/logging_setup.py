"""服务端日志：控制台 + 文件，格式紧凑，适合长期挂着看。

为什么不直接用 ``logging.basicConfig``：
- 需要同时写文件（排查时翻历史）与控制台（实时看）；
- 需要压掉 httpx/docker 这类三方库的 noise；
- 需要在重复调用时不叠加 handler（测试里会多次建 app）。
"""

from __future__ import annotations

import logging
import sys
from contextlib import suppress
from logging.handlers import RotatingFileHandler
from pathlib import Path

MARK = "_sandbox_agent_handler"
CONSOLE_FORMAT = "%(asctime)s %(levelname)-5s %(short_name)s | %(message)s"
FILE_FORMAT = "%(asctime)s %(levelname)-5s %(short_name)s:%(lineno)d | %(message)s"
DATE_FORMAT = "%H:%M:%S"
MAX_BYTES = 5 * 1024 * 1024
BACKUP_COUNT = 3

# 这些库在 INFO 级别会刷屏，且对使用者没有信息量
NOISY_LOGGERS = (
    "httpcore",
    "httpx",
    "urllib3",
    "docker",
    "docker.utils",
    "asyncio",
    "llm_sandbox",
    "langchain_openai",
    "openai",
)


class _ShortNameFilter(logging.Filter):
    """把 ``sandbox_agent.server.app`` 缩成 ``server.app``，让日志行短一点。"""

    def filter(self, record: logging.LogRecord) -> bool:
        record.short_name = record.name.removeprefix("sandbox_agent.")
        return True


def _level(value: str) -> int:
    level = logging.getLevelName(value.upper())
    return level if isinstance(level, int) else logging.INFO


def setup_logging(
    level: str = "info",
    log_file: Path | str | None = None,
    *,
    access_log: bool = False,
) -> None:
    """配置根日志器；重复调用只保留一套 handler。"""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, MARK, False):
            root.removeHandler(handler)
            handler.close()

    root.setLevel(_level(level))

    # Windows 控制台可能是 GBK，遇到写不出的字符宁可替换也不要抛异常
    with suppress(AttributeError, ValueError):
        sys.stderr.reconfigure(errors="replace")  # type: ignore[attr-defined]

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter(CONSOLE_FORMAT, DATE_FORMAT))
    console.addFilter(_ShortNameFilter())
    setattr(console, MARK, True)
    root.addHandler(console)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        # 轮转：长期挂着也不会把磁盘写满
        file_handler = RotatingFileHandler(
            path,
            maxBytes=MAX_BYTES,
            backupCount=BACKUP_COUNT,
            encoding="utf-8",
        )
        file_handler.setFormatter(logging.Formatter(FILE_FORMAT, "%Y-%m-%d %H:%M:%S"))
        file_handler.addFilter(_ShortNameFilter())
        setattr(file_handler, MARK, True)
        root.addHandler(file_handler)

    for name in NOISY_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO if access_log else logging.WARNING)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)
