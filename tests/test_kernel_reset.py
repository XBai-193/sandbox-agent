"""干净内核：清理顺序、覆盖范围，以及"新容器不必清理"的短路。"""

from __future__ import annotations

import base64
from types import SimpleNamespace

import pytest
from llm_sandbox import InteractiveSandboxSession
from llm_sandbox.exceptions import ContainerError
from llm_sandbox.interactive import _INTERACTIVE_RUNNER_SCRIPT

from sandbox_agent.sandbox.kernel import CleanKernelSession


def _bare_session(reset: bool = True) -> CleanKernelSession:
    session = object.__new__(CleanKernelSession)
    session._channel_dir = "/sandbox/.interactive"
    session._reset_on_open = reset
    return session


def test_reset_runs_before_bootstrap(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(InteractiveSandboxSession, "_bootstrap_runtime", lambda self: calls.append("bootstrap"))
    session = _bare_session()
    monkeypatch.setattr(CleanKernelSession, "_reset_container", lambda self: calls.append("reset"))

    session._bootstrap_runtime()

    assert calls == ["reset", "bootstrap"]


def test_new_container_skips_reset(monkeypatch: pytest.MonkeyPatch) -> None:
    """一次性模式下容器是全新的，不该白付一次重启。"""
    calls: list[str] = []
    monkeypatch.setattr(InteractiveSandboxSession, "_bootstrap_runtime", lambda self: calls.append("bootstrap"))
    session = _bare_session(reset=False)
    monkeypatch.setattr(CleanKernelSession, "_reset_container", lambda self: calls.append("reset"))

    session._bootstrap_runtime()

    assert calls == ["bootstrap"]


def test_reset_script_covers_runner_and_tenant_dirs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[str] = []
    session = _bare_session()

    def fake_execute(command: str) -> SimpleNamespace:
        captured.append(command)
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    monkeypatch.setattr(session, "_restart_container", lambda: None)
    monkeypatch.setattr(session, "execute_command", fake_execute)
    session._reset_container()

    assert len(captured) == 1
    script = captured[0]
    assert "/bin/sh -c" in script
    # 旧 runner 必须被杀：pid 文件 + /proc 兜底，且模式带 [.] 防止杀掉自身
    assert "runner.pid" in script
    assert "/proc/" in script
    assert "[.]interactive/runner.py" in script
    # 通道目录里的残留命令会被新内核重放，必须清
    assert "commands" in script and "results" in script
    assert "ready" in script
    # 所有租户可写落点都要覆盖，而不只是 data/work/out
    assert "find /sandbox/data /sandbox/work /sandbox/out /sandbox/state" in script
    assert "/sandbox/.cache" in script
    assert "/home/sandbox" in script
    assert "/root/" in script
    # venv 必须保留（离线装不回来）；隔离靠"一次性容器"，不靠删 venv
    assert ".sandbox-venv" not in script


def test_reset_restarts_container_first(monkeypatch: pytest.MonkeyPatch) -> None:
    order: list[str] = []
    session = _bare_session()
    monkeypatch.setattr(session, "_restart_container", lambda: order.append("restart"))
    monkeypatch.setattr(
        session,
        "execute_command",
        lambda command: order.append("clean") or SimpleNamespace(exit_code=0, stdout="", stderr=""),
    )

    session._reset_container()

    assert order == ["restart", "clean"]


def test_reset_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _bare_session()
    monkeypatch.setattr(session, "_restart_container", lambda: None)
    monkeypatch.setattr(
        session,
        "execute_command",
        lambda command: SimpleNamespace(exit_code=1, stdout="", stderr="permission denied"),
    )
    with pytest.raises(ContainerError) as excinfo:
        session._reset_container()
    assert "permission denied" in str(excinfo.value)


def test_restart_failure_is_container_error() -> None:
    session = _bare_session()

    class Boom:
        def restart(self, timeout: float = 2) -> None:
            raise RuntimeError("cannot restart")

    session.container = Boom()
    with pytest.raises(ContainerError) as excinfo:
        session._restart_container()
    assert "cannot restart" in str(excinfo.value)


def test_missing_container_handle_raises() -> None:
    session = _bare_session()
    session.container = None
    with pytest.raises(ContainerError):
        session._restart_container()


def test_timeout_interrupts_instead_of_closing(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _bare_session()
    calls: list[str] = []
    monkeypatch.setattr(session, "_interrupt_runner", lambda: calls.append("interrupt"))
    monkeypatch.setattr(session, "close", lambda: calls.append("close"))

    session._handle_timeout()

    assert calls == ["interrupt"]


def _runner_session() -> CleanKernelSession:
    session = _bare_session()
    session._python_exec_path = "/usr/local/bin/python"
    session._runner_script_path = "/sandbox/.interactive/runner.py"
    return session


def test_runner_script_is_written_by_container_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """runner 脚本改由容器用户自己写，不再走宿主 0600 临时文件 + put_archive。

    上游那份临时文件在容器里是 root:0600，切非 root 后内核根本读不到
    （表现为 ``Failed to start interactive runtime``）。
    """
    session = _runner_session()
    commands: list[str] = []

    def fake_execute(command: str) -> SimpleNamespace:
        commands.append(command)
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def fail_copy(*args: object, **kwargs: object) -> None:
        raise AssertionError("runner 脚本不应再经 put_archive 传入")

    monkeypatch.setattr(session, "execute_command", fake_execute)
    monkeypatch.setattr(session, "copy_to_runtime", fail_copy)

    session._upload_runner_script()

    assert len(commands) == 1
    encoded = base64.b64encode(_INTERACTIVE_RUNNER_SCRIPT.encode("utf-8")).decode("ascii")
    # execute_command 不做 shell 解析，`&&` 必须显式交给 sh
    assert commands[0].startswith("/bin/sh -c ")
    assert "&&" in commands[0]
    assert encoded in commands[0]
    assert "mkdir -p /sandbox/.interactive" in commands[0]
    assert "/sandbox/.interactive/runner.py" in commands[0]


def test_runner_script_write_failure_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    session = _runner_session()
    monkeypatch.setattr(
        session,
        "execute_command",
        lambda command: SimpleNamespace(exit_code=13, stdout="", stderr="permission denied"),
    )

    with pytest.raises(ContainerError) as excinfo:
        session._upload_runner_script()
    assert "permission denied" in str(excinfo.value)
