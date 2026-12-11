"""工具装配与导出落地：不连网关，用 FakeGateway 覆盖契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sandbox_agent.clickhouse import tools as ch_tools
from sandbox_agent.clickhouse.config import McpConfig, resolve_config
from sandbox_agent.clickhouse.mcp import McpToolFailure, McpTransportError
from sandbox_agent.config import Settings
from sandbox_agent.tools import build_tools


class FakeTracer:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def event(self, name: str, **payload: Any) -> None:
        self.events.append((name, payload))


class FakeRuntime:
    def __init__(self) -> None:
        self.uploaded: list[tuple[str, str]] = []

    def upload(self, host_path: Path, remote_name: str | None = None, sha256: str = "") -> Any:
        self.uploaded.append((str(host_path), remote_name or host_path.name))
        return None


class FakeSession:
    def __init__(self, tmp_path: Path, *, enabled: bool = True) -> None:
        self.settings = Settings(
            _env_file=None,
            ch_enabled=enabled,
            ch_mcp_url="http://localhost:8080/mcp",
            ch_max_rows=20,
            data_dir=tmp_path / "data",
            workspace_dir=tmp_path / "workspace",
            # 隔离技能目录：否则会读到仓库里真实的 skills/，工具数量随仓库内容漂移
            skills_dir=tmp_path / "skills",
        )
        self.directory = tmp_path / "session"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.tracer = FakeTracer()
        self.uploads: dict[str, Any] = {}
        self.runtime = FakeRuntime()

    def register_exported(self, staged: Any) -> None:
        self.runtime.upload(staged.host_path, remote_name=staged.name, sha256=staged.sha256)
        self.uploads[staged.name] = staged

    @property
    def session(self) -> Any:
        return self


def payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """db-hub execute_sql 的返回形态。"""
    return {"success": True, "data": {"statements": [{"sql": "", "rows": rows, "count": len(rows)}]}}


class FakeGateway:
    """按键值模拟网关：按 SQL 前缀返回预设结果，并记录全部调用。"""

    def __init__(
        self,
        config: McpConfig,
        *,
        rows: list[dict[str, Any]] | None = None,
        types: dict[str, str] | None = None,
        count: int | None = None,
        objects: dict[str, Any] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.config = config
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._rows = rows if rows is not None else [{"a": 1}]
        self._types = types or {}
        self._count = count
        self._objects = objects
        self._error = error

    def call(self, tool: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self.calls.append((tool, dict(arguments)))
        if self._error is not None:
            raise self._error
        sql = str(arguments.get("sql") or "")
        if tool == self.config.tool_objects:
            if self._objects is not None:
                return self._objects
            return {"success": True, "data": {"object_type": "schema", "results": [], "count": 0}}
        if sql.startswith("DESCRIBE"):
            return payload([{"name": name, "type": ch_type} for name, ch_type in self._types.items()])
        if sql.startswith("EXPLAIN ESTIMATE"):
            return payload([{"database": "default", "table": "t", "rows": self._count or 0}])
        if "count() AS _rows" in sql:
            return payload([{"_rows": self._count if self._count is not None else len(self._rows)}])
        return payload(self._rows)


def make_tools(tmp_path: Path, gateway: FakeGateway) -> list[Any]:
    session = FakeSession(tmp_path)
    return ch_tools.build_clickhouse_tools(session, gateway=gateway)


def make_gateway(session_or_settings: Any, **kwargs: Any) -> FakeGateway:
    settings = getattr(session_or_settings, "settings", session_or_settings)
    return FakeGateway(resolve_config(settings), **kwargs)


def test_three_tools_in_order(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path))
    tools = make_tools(tmp_path, gateway)
    assert [tool.name for tool in tools] == ["ch_list_tables", "ch_query", "ch_export_query"]


def test_disabled_adds_no_tools(tmp_path: Path) -> None:
    """默认关闭时，会话应该只有原来的 3 个基础工具。"""
    session = FakeSession(tmp_path, enabled=False)
    session.runtime.execute = lambda *a, **k: None  # type: ignore[attr-defined]
    session.runtime.list_files = lambda: []  # type: ignore[attr-defined]
    tools = build_tools(session)  # type: ignore[arg-type]
    assert len(tools) == 3
    assert all(not tool.name.startswith("ch_") for tool in tools)


def test_enabled_adds_three_more(tmp_path: Path) -> None:
    session = FakeSession(tmp_path, enabled=True)
    session.runtime.execute = lambda *a, **k: None  # type: ignore[attr-defined]
    session.runtime.list_files = lambda: []  # type: ignore[attr-defined]
    tools = build_tools(session)  # type: ignore[arg-type]
    names = [tool.name for tool in tools]
    assert len(names) == 6
    assert names[-3:] == ["ch_list_tables", "ch_query", "ch_export_query"]


# ---------- ch_query ----------


def test_query_wraps_limit(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path))
    query = make_tools(tmp_path, gateway)[1]
    query.invoke({"sql": "SELECT a FROM t"})
    assert "LIMIT 21" in gateway.calls[0][1]["sql"]


def test_query_rejects_write(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path))
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "DROP TABLE t"})
    assert "已拒绝" in output
    assert gateway.calls == []


def test_query_rejects_multiple_statements(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path))
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SELECT 1; DROP TABLE t"})
    assert "已拒绝" in output
    assert "一条" in output
    assert gateway.calls == []


def test_query_translates_error(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path), error=McpToolFailure("Code: 60. boom", code="EXECUTION_ERROR"))
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SELECT * FROM nope"})
    assert "表不存在" in output
    assert "ch_list_tables" in output


def test_query_translates_gateway_transport_error(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path), error=McpTransportError("无法连接 MCP 网关：ConnectError"))
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SELECT 1"})
    assert "失败" in output
    assert "SANDBOX_AGENT_CH_MCP_URL" in output


def test_query_restores_decimal_and_keeps_string_ids(tmp_path: Path) -> None:
    """JSON 把 Decimal 变字符串，String 类型的纯数字编号必须保持引号。"""
    gateway = make_gateway(
        FakeSession(tmp_path),
        rows=[{"device_id": "00123", "sales_amount": "812.71", "order_cnt": 34, "day": "2025-02-01"}],
        types={
            "device_id": "String",
            "sales_amount": "Decimal(12, 2)",
            "order_cnt": "UInt32",
            "day": "Date",
        },
    )
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SELECT * FROM t"})
    assert "812.71" in output
    assert "'812.71'" not in output
    assert "'00123'" in output
    assert "'2025-02-01'" in output


def test_query_truncation_message(tmp_path: Path) -> None:
    rows = [{"n": i} for i in range(21)]
    gateway = make_gateway(FakeSession(tmp_path), rows=rows, types={"n": "Int32"})
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SELECT n FROM t"})
    assert "已截断为 20 行" in output
    assert "ch_export_query" in output


def test_query_passthrough_is_not_wrapped(tmp_path: Path) -> None:
    gateway = make_gateway(FakeSession(tmp_path), rows=[{"name": "default"}])
    query = make_tools(tmp_path, gateway)[1]
    output = query.invoke({"sql": "SHOW DATABASES"})
    assert gateway.calls[0][1]["sql"] == "SHOW DATABASES"
    assert len(gateway.calls) == 1  # 透传语句不做 DESCRIBE
    assert "未做行数包裹" in output


def test_query_traces(tmp_path: Path) -> None:
    session = FakeSession(tmp_path)
    gateway = make_gateway(session)
    query = ch_tools.build_clickhouse_tools(session, gateway=gateway)[1]
    query.invoke({"sql": "SELECT a FROM t", "purpose": "测试"})
    events = [event for event in session.tracer.events if event[0] == "ch_query"]
    assert events
    assert events[0][1]["purpose"] == "测试"


# ---------- ch_list_tables ----------


def test_list_tables_without_database_lists_schemas(tmp_path: Path) -> None:
    objects = {"success": True, "data": {"object_type": "schema", "results": [{"name": "default"}], "count": 1}}
    gateway = make_gateway(FakeSession(tmp_path), objects=objects)
    lister = make_tools(tmp_path, gateway)[0]
    output = lister.invoke({})
    assert gateway.calls[0][1]["object_type"] == "schema"
    assert "default" in output
    assert 'ch_list_tables(database="default")' in output


def test_list_tables_renders_tables_and_columns(tmp_path: Path) -> None:
    objects = {
        "success": True,
        "data": {
            "object_type": "table",
            "results": [
                {
                    "name": "demo_dim5_100",
                    "row_count": 100,
                    "comment": "演示表",
                    "columns": [
                        {"name": "region", "type": "LowCardinality(String)"},
                        {"name": "order_cnt", "type": "UInt32"},
                    ],
                }
            ],
            "count": 1,
        },
    }
    gateway = make_gateway(FakeSession(tmp_path), objects=objects)
    lister = make_tools(tmp_path, gateway)[0]
    output = lister.invoke({"database": "default"})
    assert gateway.calls[0][1]["object_type"] == "table"
    assert gateway.calls[0][1]["schema"] == "default"
    assert "demo_dim5_100" in output
    assert "100 行" in output
    assert "region LowCardinality(String)" in output


def test_list_tables_translates_schema_not_found(tmp_path: Path) -> None:
    gateway = make_gateway(
        FakeSession(tmp_path),
        error=McpToolFailure("Schema 'analytics' does not exist", code="SCHEMA_NOT_FOUND"),
    )
    lister = make_tools(tmp_path, gateway)[0]
    output = lister.invoke({"database": "analytics"})
    assert "库名不存在" in output
    assert "ch_list_tables" in output


# ---------- ch_export_query ----------


class FakeOutcome:
    rows = 123

    def __init__(self, tmp_path: Path) -> None:
        self.staged = type(
            "Staged",
            (),
            {
                "name": "x.parquet",
                "size_bytes": 2048,
                "sha256": "abc",
                "host_path": tmp_path / "x.parquet",
                "size_human": "2.0 KB",
            },
        )()


def test_export_registers_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """导出的 parquet 必须同时进沙箱（runtime.upload）与会话清单（uploads）。"""
    outcome = FakeOutcome(tmp_path)
    monkeypatch.setattr(ch_tools, "export_parquet", lambda *_a, **_k: outcome)
    session = FakeSession(tmp_path)
    gateway = make_gateway(session)
    export = ch_tools.build_clickhouse_tools(session, gateway=gateway)[2]
    output = export.invoke({"sql": "SELECT a FROM t", "name": "x.parquet"})

    assert "成功" in output
    assert "123 行" in output
    assert "x.parquet" in session.uploads
    assert session.runtime.uploaded == [(str(tmp_path / "x.parquet"), "x.parquet")]
    assert "/sandbox/data/x.parquet" in output


def test_export_rejects_non_select(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch_tools, "export_parquet", lambda *_a, **_k: pytest.fail("不该被调用"))
    gateway = make_gateway(FakeSession(tmp_path))
    export = make_tools(tmp_path, gateway)[2]
    output = export.invoke({"sql": "DELETE FROM t", "name": "x.parquet"})
    assert "已拒绝" in output


def test_export_rejects_multiple_statements(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch_tools, "export_parquet", lambda *_a, **_k: pytest.fail("不该被调用"))
    gateway = make_gateway(FakeSession(tmp_path))
    export = make_tools(tmp_path, gateway)[2]
    output = export.invoke({"sql": "SELECT 1; DROP TABLE t", "name": "x.parquet"})
    assert "已拒绝" in output


def test_export_name_gets_parquet_suffix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}
    outcome = FakeOutcome(tmp_path)

    def fake_export(gateway: Any, config: Any, sql: str, target: Path, name: str) -> Any:
        captured["gateway"] = gateway
        captured["config"] = config
        captured["sql"] = sql
        captured["name"] = name
        captured["target"] = target
        return outcome

    monkeypatch.setattr(ch_tools, "export_parquet", fake_export)
    session = FakeSession(tmp_path)
    gateway = make_gateway(session)
    export = ch_tools.build_clickhouse_tools(session, gateway=gateway)[2]
    export.invoke({"sql": "SELECT 1", "name": "orders"})
    assert captured["name"] == "orders.parquet"
    assert captured["target"].name == "orders.parquet"
    assert captured["gateway"] is gateway
    assert captured["config"].server == "db-hub-mcp"


def test_export_translates_export_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from sandbox_agent.clickhouse.export import ExportRejected

    def boom(*_a: Any, **_k: Any) -> Any:
        raise ExportRejected("结果超过 1,000,000 行上限")

    monkeypatch.setattr(ch_tools, "export_parquet", boom)
    gateway = make_gateway(FakeSession(tmp_path))
    export = make_tools(tmp_path, gateway)[2]
    output = export.invoke({"sql": "SELECT * FROM t", "name": "x.parquet"})
    assert "已拒绝" in output
    assert "1,000,000" in output
