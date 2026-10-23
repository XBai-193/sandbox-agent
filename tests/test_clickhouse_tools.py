"""工具装配与导出落地：不依赖真实数据库，用 fake client 覆盖契约。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from sandbox_agent.clickhouse import tools as ch_tools
from sandbox_agent.clickhouse.config import resolve_config
from sandbox_agent.config import Settings
from sandbox_agent.tools import build_tools


class FakeTracer:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def event(self, name: str, **payload: Any) -> None:
        self.events.append((name, payload))


class FakeResult:
    def __init__(self, columns: list[str], rows: list[tuple[Any, ...]]) -> None:
        self.column_names = columns
        self.result_rows = rows


class FakeClient:
    def __init__(self, result: FakeResult | None = None, error: Exception | None = None) -> None:
        self._result = result or FakeResult(["a"], [(1,)])
        self._error = error
        self.queries: list[str] = []
        self.closed = False

    def query(self, sql: str, **_kwargs: Any) -> FakeResult:
        self.queries.append(sql)
        if self._error is not None:
            raise self._error
        return self._result

    def close(self) -> None:
        self.closed = True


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
            ch_host="172.16.6.253",
            ch_port=8123,
            ch_user="default",
            ch_password="",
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

    # build_tools 需要 runtime 提供 execute 与 list_files，这里只测 clickhouse 部分
    @property
    def session(self) -> Any:
        return self


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> FakeClient:
    client = FakeClient()
    monkeypatch.setattr(ch_tools, "make_client", lambda *_a, **_k: client)
    return client


def test_three_tools_in_order(tmp_path: Path, fake_client: FakeClient) -> None:
    session = FakeSession(tmp_path)
    tools = ch_tools.build_clickhouse_tools(session)
    assert [t.name for t in tools] == ["ch_list_tables", "ch_query", "ch_export_query"]


def test_disabled_adds_no_tools(tmp_path: Path) -> None:
    """默认关闭时，会话应该只有原来的 3 个工具。"""
    session = FakeSession(tmp_path, enabled=False)
    session.runtime.execute = lambda *a, **k: None  # type: ignore[attr-defined]
    session.runtime.list_files = lambda: []  # type: ignore[attr-defined]
    tools = build_tools(session)  # type: ignore[arg-type]
    assert len(tools) == 3
    assert all(not t.name.startswith("ch_") for t in tools)


def test_enabled_adds_three_more(tmp_path: Path) -> None:
    session = FakeSession(tmp_path, enabled=True)
    session.runtime.execute = lambda *a, **k: None  # type: ignore[attr-defined]
    session.runtime.list_files = lambda: []  # type: ignore[attr-defined]
    tools = build_tools(session)  # type: ignore[arg-type]
    names = [t.name for t in tools]
    assert len(names) == 6
    assert names[-3:] == ["ch_list_tables", "ch_query", "ch_export_query"]


def test_query_wraps_limit(tmp_path: Path, fake_client: FakeClient) -> None:
    session = FakeSession(tmp_path)
    query = ch_tools.build_clickhouse_tools(session)[1]
    query.invoke({"sql": "SELECT a FROM t"})
    assert "LIMIT 21" in fake_client.queries[0]


def test_query_rejects_write(tmp_path: Path, fake_client: FakeClient) -> None:
    session = FakeSession(tmp_path)
    query = ch_tools.build_clickhouse_tools(session)[1]
    output = query.invoke({"sql": "DROP TABLE t"})
    assert "已拒绝" in output
    assert fake_client.queries == []


def test_query_translates_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Err(Exception):
        code = 60

    monkeypatch.setattr(ch_tools, "make_client", lambda *_a, **_k: FakeClient(error=Err("x")))
    session = FakeSession(tmp_path)
    query = ch_tools.build_clickhouse_tools(session)[1]
    output = query.invoke({"sql": "SELECT * FROM nope"})
    assert "表或库不存在" in output
    assert "ch_list_tables" in output


def test_query_truncation_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rows = [(i,) for i in range(21)]
    monkeypatch.setattr(
        ch_tools, "make_client", lambda *_a, **_k: FakeClient(result=FakeResult(["n"], rows))
    )
    session = FakeSession(tmp_path)
    query = ch_tools.build_clickhouse_tools(session)[1]
    output = query.invoke({"sql": "SELECT n FROM t"})
    assert "已截断为 20 行" in output
    assert "ch_export_query" in output


def test_query_traces(tmp_path: Path, fake_client: FakeClient) -> None:
    session = FakeSession(tmp_path)
    query = ch_tools.build_clickhouse_tools(session)[1]
    query.invoke({"sql": "SELECT a FROM t", "purpose": "测试"})
    names = [name for name, _ in session.tracer.events]
    assert "ch_query" in names


def test_export_registers_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """导出的 parquet 必须同时进沙箱（runtime.upload）与会话清单（uploads）。"""

    class Outcome:
        rows = 123
        estimated_rows = 123
        elapsed_ms = 5

        class staged:
            name = "x.parquet"
            size_bytes = 2048
            sha256 = "abc"
            host_path = tmp_path / "x.parquet"
            size_human = "2.0 KB"

    monkeypatch.setattr(ch_tools, "export_parquet", lambda *_a, **_k: Outcome())
    session = FakeSession(tmp_path)
    export = ch_tools.build_clickhouse_tools(session)[2]
    output = export.invoke({"sql": "SELECT a FROM t", "name": "x.parquet"})

    assert "成功" in output
    assert "123 行" in output
    assert "x.parquet" in session.uploads
    assert session.runtime.uploaded == [(str(tmp_path / "x.parquet"), "x.parquet")]
    assert "/sandbox/data/x.parquet" in output


def test_export_rejects_non_select(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ch_tools, "export_parquet", lambda *_a, **_k: pytest.fail("不该被调用"))
    session = FakeSession(tmp_path)
    export = ch_tools.build_clickhouse_tools(session)[2]
    output = export.invoke({"sql": "DELETE FROM t", "name": "x.parquet"})
    assert "已拒绝" in output


def test_export_name_gets_parquet_suffix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class Outcome:
        rows = 1
        estimated_rows = 1
        elapsed_ms = 1

        class staged:
            name = "orders.parquet"
            size_bytes = 1
            sha256 = "a"
            host_path = tmp_path / "orders.parquet"
            size_human = "1 B"

    def fake_export(config: Any, sql: str, target: Path, name: str) -> Any:
        captured["name"] = name
        captured["target"] = target
        return Outcome()

    monkeypatch.setattr(ch_tools, "export_parquet", fake_export)
    session = FakeSession(tmp_path)
    export = ch_tools.build_clickhouse_tools(session)[2]
    export.invoke({"sql": "SELECT 1", "name": "orders"})
    assert captured["name"] == "orders.parquet"
    assert captured["target"].name == "orders.parquet"


def test_config_falls_back_to_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLICKHOUSE_HOST", "10.1.2.3")
    config = resolve_config(Settings(_env_file=None))
    config2 = resolve_config(FakeSession(tmp_path).settings)
    assert config.host == "10.1.2.3"
    assert config2.host == "172.16.6.253"  # 显式配置优先
