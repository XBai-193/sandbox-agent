"""真实网关链路：需要本机跑着 db-hub-mcp（默认 http://localhost:8080/mcp）。

跑法：``SANDBOX_AGENT_MCP_LIVE=1 uv run pytest -q -m mcp``。
默认集合（``-m "not sandbox and not pg"``）不会选它；没设环境变量时整体 skip，
CI 与无网关的开发机都不会因此变红。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sandbox_agent.clickhouse import build_clickhouse_tools
from sandbox_agent.clickhouse.config import resolve_config
from sandbox_agent.clickhouse.mcp import McpGateway
from sandbox_agent.config import Settings

pytestmark = pytest.mark.mcp

if os.getenv("SANDBOX_AGENT_MCP_LIVE") != "1":
    pytest.skip(
        "未设置 SANDBOX_AGENT_MCP_LIVE=1，跳过真实网关用例（需要本机 db-hub-mcp）",
        allow_module_level=True,
    )

URL = os.getenv("SANDBOX_AGENT_CH_MCP_URL") or "http://localhost:8080/mcp"
TABLE = "default.demo_dim5_100"


class LiveTracer:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def event(self, name: str, **payload: Any) -> None:
        self.events.append((name, payload))


class LiveSession:
    def __init__(self, tmp_path: Path) -> None:
        self.settings = Settings(
            _env_file=None,
            ch_enabled=True,
            ch_mcp_url=URL,
            ch_query_timeout_s=60,
            ch_export_timeout_s=120,
            data_dir=tmp_path / "data",
            workspace_dir=tmp_path / "workspace",
            skills_dir=tmp_path / "skills",
        )
        self.directory = tmp_path / "session"
        self.tracer = LiveTracer()
        self.exported: list[Any] = []
        self.config = resolve_config(self.settings)

    def register_exported(self, staged: Any) -> None:
        self.exported.append(staged)


@pytest.fixture(scope="module")
def gateway(tmp_path_factory: pytest.TempPathFactory) -> Any:
    settings = Settings(
        _env_file=None,
        ch_enabled=True,
        ch_mcp_url=URL,
        skills_dir=tmp_path_factory.mktemp("skills"),
    )
    client = McpGateway(resolve_config(settings))
    yield client
    client.close()


@pytest.fixture
def session(tmp_path: Path) -> LiveSession:
    return LiveSession(tmp_path)


def test_gateway_exposes_expected_tools(gateway: McpGateway) -> None:
    assert set(gateway.tools()) >= {"execute_sql", "search_objects"}


def test_list_tables_lists_schemas(session: LiveSession) -> None:
    lister = build_clickhouse_tools(session, gateway=McpGateway(session.config))[0]  # type: ignore[arg-type]
    output = lister.invoke({})
    assert "default" in output


def test_list_tables_shows_demo_table(session: LiveSession) -> None:
    lister = build_clickhouse_tools(session, gateway=McpGateway(session.config))[0]  # type: ignore[arg-type]
    output = lister.invoke({"database": "default"})
    assert "demo_dim5_100" in output
    assert "100 行" in output


def test_query_returns_typed_demo_rows(session: LiveSession) -> None:
    query = build_clickhouse_tools(session, gateway=McpGateway(session.config))[1]  # type: ignore[arg-type]
    output = query.invoke({"sql": f"SELECT region, order_cnt, sales_amount FROM {TABLE} ORDER BY order_cnt DESC LIMIT 3"})
    assert "success" not in output.lower() or "成功" in output
    assert "region" in output
    assert "已截断" not in output


def test_query_rejects_destructive_sql(session: LiveSession) -> None:
    query = build_clickhouse_tools(session, gateway=McpGateway(session.config))[1]  # type: ignore[arg-type]
    output = query.invoke({"sql": "DELETE FROM default.demo_dim5_100"})
    assert "已拒绝" in output


def test_export_parquet_is_readable(session: LiveSession) -> None:
    """端到端：网关取数 → 类型还原 → parquet 落进会话目录。"""
    export = build_clickhouse_tools(session, gateway=McpGateway(session.config))[2]  # type: ignore[arg-type]
    output = export.invoke({"sql": f"SELECT * FROM {TABLE}", "name": "live.parquet"})

    assert "成功" in output
    assert "100 行" in output
    assert "/sandbox/data/live.parquet" in output
    assert session.exported

    staged = session.exported[0]
    frame = pd.read_parquet(staged.host_path)
    assert len(frame) == 100
    assert str(frame["order_cnt"].dtype) == "Int64"
    assert str(frame["sales_amount"].dtype) == "float64"
    assert str(frame["order_month"].dtype) == "datetime64[ns]"
    assert frame["sales_amount"].sum() == pytest.approx(401990.46, rel=1e-6)
