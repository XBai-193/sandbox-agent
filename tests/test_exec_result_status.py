"""单一执行结果结构（规范 §8）：状态枚举、时长、产物摘要与工具回显头。

为什么单独测：`status` 是模型决策与评估脚本共用的一个词，一旦映射漂移
（例如把 OOM 报成 error），仪表盘与重试策略都会跟着错，且很难在集成测试里发现。
"""

from __future__ import annotations

import hashlib

from sandbox_agent.sandbox.runtime import (
    STATUS_ERROR,
    STATUS_RESOURCE_LIMIT,
    STATUS_SUCCESS,
    STATUS_TIMEOUT,
    Artifact,
    ExecResult,
)
from sandbox_agent.tools.execute import render_result


def _result(**overrides: object) -> ExecResult:
    base: dict[str, object] = {
        "exec_id": 1,
        "exit_code": 0,
        "stdout": "",
        "stderr": "",
        "duration_ms": 5,
    }
    base.update(overrides)
    return ExecResult(**base)  # type: ignore[arg-type]


def test_success_status() -> None:
    result = _result(stdout="ok", duration_ms=1234)

    assert result.status == STATUS_SUCCESS
    assert result.duration_s == 1.234
    assert result.error is None
    assert result.as_record()["status"] == "success"


def test_timeout_status_wins_over_exit_code() -> None:
    result = _result(exit_code=124, timed_out=True, stderr="执行超时")

    assert result.status == STATUS_TIMEOUT
    assert result.error == "执行超时"


def test_resource_limit_by_exit_137() -> None:
    assert _result(exit_code=137, stderr="Killed").status == STATUS_RESOURCE_LIMIT


def test_resource_limit_by_marker() -> None:
    result = _result(exit_code=1, stderr="numpy.core._exceptions._ArrayMemoryError: MemoryError")

    assert result.status == STATUS_RESOURCE_LIMIT


def test_resource_limit_by_enospc() -> None:
    result = _result(exit_code=1, stderr="OSError: [Errno 28] No space left on device")

    assert result.status == STATUS_RESOURCE_LIMIT


def test_plain_failure_is_error() -> None:
    result = _result(exit_code=1, stderr="KeyError: 'sales'")

    assert result.status == STATUS_ERROR
    assert result.error == "KeyError: 'sales'"


def test_blocked_is_error_with_flag() -> None:
    result = _result(exit_code=126, blocked=True, stderr="检测到危险操作")

    assert result.status == STATUS_ERROR
    assert result.blocked is True


def test_outputs_include_size_and_short_digest(tmp_path) -> None:
    target = tmp_path / "summary.csv"
    payload = "region,total\n华东,300\n".encode()
    target.write_bytes(payload)
    artifact = Artifact(
        name="summary.csv",
        remote_path="/sandbox/out/summary.csv",
        local_path=target,
        size_bytes=len(payload),
    )

    record = _result(artifacts=[artifact]).as_record()

    assert record["outputs"] == [
        {
            "name": "summary.csv",
            "size": len(payload),
            "digest": hashlib.sha256(payload).hexdigest()[:16],
        }
    ]


def test_missing_artifact_file_has_empty_digest(tmp_path) -> None:
    artifact = Artifact(
        name="gone.csv",
        remote_path="/sandbox/out/gone.csv",
        local_path=tmp_path / "gone.csv",
        size_bytes=10,
    )

    assert _result(artifacts=[artifact]).outputs[0]["digest"] == ""


def test_as_record_omits_output_by_default() -> None:
    result = _result(stdout="x" * 100, stderr="y" * 100)

    record = result.as_record()
    assert "stdout" not in record and "stderr" not in record

    full = result.as_record(include_output=True, max_chars=10)
    assert full["stdout"] == "x" * 10
    assert full["stderr"] == "y" * 10


def test_render_result_carries_structured_header() -> None:
    text = render_result(_result(stdout="ok", duration_ms=1500), 8000)
    header = text.splitlines()[0]

    assert header.startswith("[执行 #1] 成功")
    assert "1.5s" in header
    assert "status=success" in header
