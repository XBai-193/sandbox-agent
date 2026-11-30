"""审计事件（规范 §9）：单一出口的结构化 JSON 行。

测什么：事件形状（ts/audit/字段）、action 白名单、以及五个调用点里
最容易漏的三个——会话创建/销毁、宿主侧文件预览、执行结果。
不测对账：它由 test_instances.py 覆盖行为，这里只确认 action 名一致。
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace

import pytest

from sandbox_agent import audit
from sandbox_agent.audit import AUDIT_ACTIONS, audit_event
from sandbox_agent.ingest import StagedFile
from sandbox_agent.sandbox.runtime import ExecResult, SandboxRuntime
from sandbox_agent.session import Session
from sandbox_agent.tools.files import build_file_tools
from sandbox_agent.trace import Tracer
from tests.fakes import fake_session


def _records(caplog: pytest.LogCaptureFixture) -> list[dict]:
    records = []
    for line in caplog.messages:
        try:
            payload = json.loads(line)
        except json.JSONDecodeError:  # 业务日志混在同一个 logger 时跳过
            continue
        if isinstance(payload, dict) and "audit" in payload:
            records.append(payload)
    return records


def test_audit_event_writes_single_json_line(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO, logger="sandbox_agent.audit"):
        audit_event("executed", session_id="s1", status="success", duration_s=0.2)

    [record] = _records(caplog)
    assert record["audit"] == "executed"
    assert record["session_id"] == "s1"
    assert record["status"] == "success"
    assert record["ts"].endswith("Z") or "+00:00" in record["ts"]


def test_audit_event_rejects_unknown_action() -> None:
    with pytest.raises(ValueError, match="未知审计事件"):
        audit_event("session.hacked", session_id="s1")


def test_all_actions_are_documented() -> None:
    assert AUDIT_ACTIONS == (
        "session.created",
        "session.opened",
        "session.destroyed",
        "executed",
        "file_read",
        "reconciled",
    )


def test_session_create_and_close_emit_audit(
    settings, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    tuned = settings.model_copy(
        update={"workspace_dir": tmp_path / "workspace", "data_dir": tmp_path / "data"}
    )
    with caplog.at_level(logging.INFO, logger="sandbox_agent.audit"):
        session = Session.create(
            tuned,
            "20250101-000000-abcd",
            pool=SimpleNamespace(),  # 只在真正执行/上传时才会碰池，这里不会
            owner="alice",
        )
        session.close()

    records = _records(caplog)
    created = [r for r in records if r["audit"] == "session.created"]
    destroyed = [r for r in records if r["audit"] == "session.destroyed"]
    assert len(created) == 1 and len(destroyed) == 1
    assert created[0]["session_id"] == "20250101-000000-abcd"
    assert created[0]["owner"] == "alice"
    assert "workspace" in created[0]
    assert destroyed[0]["session_id"] == created[0]["session_id"]


def test_inspect_data_file_emits_file_read(
    settings, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    source = tmp_path / "sales.csv"
    source.write_text("region,total\n华东,300\n", encoding="utf-8")
    staged = StagedFile(
        host_path=source,
        name="sales.csv",
        size_bytes=source.stat().st_size,
        sha256="0" * 64,
        suffix=".csv",
    )
    session = fake_session(settings, tmp_path, uploads={"sales.csv": staged})
    tool = {item.name: item for item in build_file_tools(session)}["inspect_data_file"]

    with caplog.at_level(logging.INFO, logger="sandbox_agent.audit"):
        output = tool.invoke({"filename": "sales.csv"})

    assert "sales.csv" in output
    [record] = [r for r in _records(caplog) if r["audit"] == "file_read"]
    assert record["name"] == "sales.csv"
    assert record["via"] == "inspect_data_file"
    assert record["session_id"] == session.session_id


def test_runtime_audits_executed_result(settings, tmp_path, caplog: pytest.LogCaptureFixture) -> None:
    tracer = Tracer(tmp_path / "trace.jsonl", "sid")
    runtime = SandboxRuntime(settings, tmp_path, tracer)
    result = ExecResult(
        exec_id=7,
        exit_code=1,
        stdout="",
        stderr="KeyError: 'sales'",
        duration_ms=250,
    )

    with caplog.at_level(logging.INFO, logger="sandbox_agent.audit"):
        runtime._audit_exec(result, purpose="算销售额")

    [record] = [r for r in _records(caplog) if r["audit"] == "executed"]
    assert record["exec_id"] == 7
    assert record["status"] == "error"
    assert record["exit_code"] == 1
    assert record["duration_s"] == 0.25
    assert record["purpose"] == "算销售额"
    tracer.close()


def test_audit_module_exports_single_entrypoint() -> None:
    assert callable(audit.audit_event)
