"""Docker 端点探测：Windows 管道繁忙不能被误判成“没有端点”。"""

from __future__ import annotations

from pathlib import Path

from sandbox_agent.sandbox import docker_env


def test_pipe_busy_counts_as_existing(monkeypatch) -> None:
    def busy(self, *args, **kwargs):
        raise OSError(0, "all pipe instances are busy", None, 231)

    monkeypatch.setattr(Path, "exists", busy)
    assert docker_env._pipe_exists("dockerDesktopLinuxEngine") is True


def test_other_oserror_is_not_treated_as_existing(monkeypatch) -> None:
    def missing(self, *args, **kwargs):
        raise FileNotFoundError(2, "not found")

    monkeypatch.setattr(Path, "exists", missing)
    assert docker_env._pipe_exists("dockerDesktopLinuxEngine") is False


def test_configured_docker_host_wins(monkeypatch) -> None:
    monkeypatch.setenv("DOCKER_HOST", "npipe:////./pipe/custom")
    assert docker_env.ensure_docker_endpoint() == "npipe:////./pipe/custom"
