"""技能工具：路径白名单、参数转义、执行前同步。

这里最该守住的是「模型给什么都别信」：路径、脚本名、参数三处都能被拼成任意代码，
所以每条拒绝路径都要有对应用例。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

from sandbox_agent.config import Settings
from sandbox_agent.tools.skills import build_skill_tools

SKILL_TEXT = """\
---
name: demo
description: 演示技能
metadata:
  keywords: 演示
---
# Demo

正文。
"""


class FakeRuntime:
    def __init__(self, *, fail_sync: bool = False) -> None:
        self.executed: list[tuple[str, str]] = []
        self.synced: list[list[str]] = []
        self._fail_sync = fail_sync

    def execute(self, code: str, purpose: str = "") -> Any:
        self.executed.append((code, purpose))
        return SimpleNamespace(
            blocked=False,
            exit_code=0,
            duration_ms=5,
            exec_id=1,
            stdout="ok",
            stderr="",
            artifacts=[],
            charts=[],
            chart_errors=[],
            note=None,
            recovered=False,
            findings=[],
            timed_out=False,
        )

    def sync_skills(self, skills: list[Any] | None = None) -> list[str]:
        if self._fail_sync:
            raise RuntimeError("boom")
        self.synced.append([skill.name for skill in (skills or [])])
        return []


class FakeSession:
    def __init__(self, settings: Settings, *, fail_sync: bool = False) -> None:
        self.settings = settings
        self.runtime = FakeRuntime(fail_sync=fail_sync)
        self.ensure_calls = 0

    def ensure_runtime(self) -> bool:
        self.ensure_calls += 1
        return True


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspace",
        skills_dir=tmp_path / "skills",
    )


def _make_skill(tmp_path: Path) -> Settings:
    settings = _settings(tmp_path)
    directory = settings.skills_dir / "demo"
    (directory / "scripts").mkdir(parents=True)
    (directory / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")
    (directory / "scripts" / "report.py").write_text("print('hi')\n", encoding="utf-8")
    return settings


def _tools(session: FakeSession) -> dict[str, Any]:
    return {tool.name: tool for tool in build_skill_tools(session)}


def test_no_skills_means_no_tools(tmp_path: Path) -> None:
    assert build_skill_tools(FakeSession(_settings(tmp_path))) == []


def test_tools_registered_when_skill_exists(tmp_path: Path) -> None:
    session = FakeSession(_make_skill(tmp_path))
    assert set(_tools(session)) == {"read_file", "run_skill_script"}


def test_read_file_reads_with_line_numbers(tmp_path: Path) -> None:
    tools = _tools(FakeSession(_make_skill(tmp_path)))
    output = tools["read_file"].invoke({"file_path": "/skills/demo/SKILL.md", "limit": 1000})
    assert "/skills/demo/SKILL.md" in output
    assert "1\t---" in output or "1\t" in output
    assert "name: demo" in output


def test_read_file_rejects_non_skills_path(tmp_path: Path) -> None:
    tools = _tools(FakeSession(_make_skill(tmp_path)))
    output = tools["read_file"].invoke({"file_path": "/sandbox/data/ntn1.json", "limit": 10})
    assert "只能读 /skills/" in output


def test_read_file_rejects_traversal(tmp_path: Path) -> None:
    settings = _make_skill(tmp_path)
    (settings.skills_dir.parent / "secret.txt").write_text("top-secret", encoding="utf-8")
    tools = _tools(FakeSession(settings))
    output = tools["read_file"].invoke({"file_path": "/skills/../secret.txt", "limit": 10})
    assert "越界" in output
    assert "top-secret" not in output


def test_read_file_truncates(tmp_path: Path) -> None:
    tools = _tools(FakeSession(_make_skill(tmp_path)))
    output = tools["read_file"].invoke({"file_path": "/skills/demo/SKILL.md", "limit": 1})
    assert "仅显示前 1 行" in output


def test_run_script_unknown_skill(tmp_path: Path) -> None:
    tools = _tools(FakeSession(_make_skill(tmp_path)))
    output = tools["run_skill_script"].invoke({"skill": "nope", "script": "report.py", "arguments": ""})
    assert "未找到技能" in output
    assert "demo" in output


def test_run_script_rejects_script_traversal(tmp_path: Path) -> None:
    session = FakeSession(_make_skill(tmp_path))
    tools = _tools(session)
    output = tools["run_skill_script"].invoke(
        {"skill": "demo", "script": "../../etc/passwd", "arguments": ""}
    )
    assert "脚本不存在" in output
    assert session.runtime.executed == []  # 关键：连一次执行都不该发生


def test_run_script_wrapper_uses_literals(tmp_path: Path) -> None:
    session = FakeSession(_make_skill(tmp_path))
    tools = _tools(session)
    tools["run_skill_script"].invoke(
        {"skill": "demo", "script": "report.py", "arguments": "--input \"/sandbox/data/a b.json\" --title '报告; import os'"}
    )
    code, purpose = session.runtime.executed[0]
    assert purpose == "skill:demo/report.py"
    assert "runpy.run_path('/sandbox/skills/demo/scripts/report.py'" in code
    assert "run_name='skill_main'" in code
    assert "sys.argv = ['/sandbox/skills/demo/scripts/report.py'" in code
    # 含空格与分号的参数只会变成一个普通字符串字面量，不会成为可执行语句
    assert "'/sandbox/data/a b.json'" in code
    assert "报告; import os" in code
    assert "exec(" not in code
    assert "eval(" not in code
    assert session.runtime.synced == [["demo"]]  # 执行前必须同步脚本


def test_run_script_sync_failure_is_reported(tmp_path: Path) -> None:
    session = FakeSession(_make_skill(tmp_path), fail_sync=True)
    tools = _tools(session)
    output = tools["run_skill_script"].invoke({"skill": "demo", "script": "report.py", "arguments": ""})
    assert "沙箱不可用" in output
    assert session.runtime.executed == []


def test_run_script_rejects_huge_args(tmp_path: Path) -> None:
    session = FakeSession(_make_skill(tmp_path))
    tools = _tools(session)
    output = tools["run_skill_script"].invoke(
        {"skill": "demo", "script": "report.py", "arguments": "x" * 2000}
    )
    assert "参数过长" in output
    assert session.runtime.executed == []
