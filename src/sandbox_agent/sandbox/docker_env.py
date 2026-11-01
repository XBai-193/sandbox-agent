"""Docker 连接端点适配。

Windows + Docker Desktop 有个坑：CLI 的 ``docker context`` 指向
``npipe:////./pipe/dockerDesktopLinuxEngine``，但 docker-py **不读 CLI 上下文**，
只认 ``DOCKER_HOST`` 或默认管道 ``\\\\.\\pipe\\docker_engine``——
而 Docker Desktop 4.x 之后默认并不创建后者。结果就是 CLI 一切正常、Python SDK 报
``Error while fetching server API version: (5, 'CreateFile', '拒绝访问。')``。

这里在启动前做一次探测并补齐 ``DOCKER_HOST``，让"CLI 能用"和"SDK 能用"对齐。
"""

from __future__ import annotations

import os
from pathlib import Path

_WINDOWS_PIPES = ("dockerDesktopLinuxEngine", "docker_engine")
_ERROR_PIPE_BUSY = 231


def _pipe_exists(pipe: str) -> bool:
    """探测命名管道是否存在。

    管道实例全忙时 ``Path.exists()`` 会抛 ``WinError 231`` 而不是返回 False
    （docker-py 保持连接后就会触发）。繁忙本身就说明管道存在，应视为可用，
    否则整个池会在启动时误判“没有 Docker 端点”。
    """
    try:
        return Path(rf"\\.\pipe\{pipe}").exists()
    except OSError as exc:
        return getattr(exc, "winerror", None) == _ERROR_PIPE_BUSY


def ensure_docker_endpoint() -> str | None:
    """若未显式配置 DOCKER_HOST，则按 Docker Desktop 的管道名探测并写入环境变量。"""
    configured = os.getenv("DOCKER_HOST")
    if configured:
        return configured
    if os.name != "nt":
        return None

    for pipe in _WINDOWS_PIPES:
        if _pipe_exists(pipe):
            endpoint = f"npipe:////./pipe/{pipe}"
            os.environ["DOCKER_HOST"] = endpoint
            return endpoint
    return None


def describe_endpoint() -> str:
    endpoint = os.getenv("DOCKER_HOST")
    if endpoint:
        return endpoint
    return "default (unix socket)" if os.name != "nt" else "default (npipe: docker_engine)"
