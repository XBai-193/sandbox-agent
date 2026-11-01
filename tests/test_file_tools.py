"""数据文件工具：容器异常与失效登记都要变成文本，不能抛给 ToolNode。"""

from __future__ import annotations

from types import SimpleNamespace

from sandbox_agent.ingest import StagedFile
from sandbox_agent.sandbox.runtime import SandboxUnavailable
from sandbox_agent.tools.files import build_file_tools
from tests.fakes import fake_session


def _tools(session) -> dict:
    return {tool.name: tool for tool in build_file_tools(session)}


def test_list_data_files_returns_text_when_sandbox_unavailable(settings, tmp_path) -> None:
    class BrokenRuntime:
        def list_files(self) -> str:
            raise SandboxUnavailable("租约已失效")

    session = fake_session(settings, tmp_path, runtime=BrokenRuntime(), uploads={})
    output = _tools(session)["list_data_files"].invoke({})

    assert "读取沙箱文件列表失败" in output
    assert "租约已失效" in output
    assert "自动重放" in output


def test_list_data_files_reports_missing_uploads(settings, tmp_path) -> None:
    gone = tmp_path / "gone.csv"
    session = fake_session(
        settings,
        tmp_path,
        runtime=SimpleNamespace(list_files=lambda: ""),
        uploads={
            "gone.csv": StagedFile(
                host_path=gone,
                name="gone.csv",
                size_bytes=3,
                sha256="0" * 64,
                suffix=".csv",
            )
        },
    )
    output = _tools(session)["list_data_files"].invoke({})

    assert "gone.csv" in output
    assert "重新上传" in output


def test_list_data_files_has_no_warning_for_available_upload(settings, tmp_path) -> None:
    target = tmp_path / "a.csv"
    target.write_text("x\n1\n", encoding="utf-8")
    session = fake_session(
        settings,
        tmp_path,
        runtime=SimpleNamespace(list_files=lambda: ""),
        uploads={
            "a.csv": StagedFile(
                host_path=target,
                name="a.csv",
                size_bytes=target.stat().st_size,
                sha256="0" * 64,
                suffix=".csv",
            )
        },
    )
    output = _tools(session)["list_data_files"].invoke({})

    assert "重新上传" not in output
