"""导出：分页取数 → dtype 还原 → parquet 限额。不连真实网关。"""

from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pandas as pd
import pytest

from sandbox_agent.clickhouse import export as export_mod
from sandbox_agent.clickhouse.config import McpConfig, resolve_config
from sandbox_agent.clickhouse.export import ExportRejected, export_parquet
from sandbox_agent.clickhouse.mcp import McpTransportError
from sandbox_agent.config import Settings


def make_config(tmp_path: Path) -> McpConfig:
    settings = Settings(_env_file=None, ch_enabled=True, skills_dir=tmp_path / "skills")
    return resolve_config(settings)


def payload(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"success": True, "data": {"statements": [{"sql": "", "rows": rows, "count": len(rows)}]}}


class PagedGateway:
    """按 SQL 形态模拟网关：DESCRIBE / EXPLAIN ESTIMATE / count() / LIMIT..OFFSET 分页。"""

    def __init__(
        self,
        config: McpConfig,
        *,
        rows: list[dict[str, Any]],
        types: dict[str, str] | None = None,
        estimate: int | None = None,
        total: int | None = None,
        transport_error: BaseException | None = None,
        fail_page: int | None = None,
    ) -> None:
        self.config = config
        self._rows = rows
        self._types = types or {}
        self._estimate = estimate if estimate is not None else len(rows)
        self._total = total if total is not None else len(rows)
        self._transport_error = transport_error
        self._fail_page = fail_page
        self.calls: list[dict[str, Any]] = []

    def call(self, tool: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
        self.calls.append({"tool": tool, "args": dict(arguments), "timeout": timeout})
        if self._transport_error is not None:
            raise self._transport_error
        sql = str(arguments.get("sql") or "")
        if sql.startswith("DESCRIBE"):
            return payload([{"name": name, "type": ch_type} for name, ch_type in self._types.items()])
        if sql.startswith("EXPLAIN ESTIMATE"):
            return payload([{"database": "default", "table": "t", "rows": self._estimate}])
        if "count() AS _rows" in sql:
            return payload([{"_rows": self._total}])
        match = re.search(r"LIMIT (\d+) OFFSET (\d+)", sql)
        if match is None:
            raise AssertionError(f"意外 SQL：{sql}")
        limit, offset = int(match.group(1)), int(match.group(2))
        page_no = offset // max(limit, 1) + 1
        if self._fail_page is not None and page_no >= self._fail_page:
            raise McpTransportError("调用 MCP 工具 execute_sql 失败：ConnectionResetError")
        return payload(self._rows[offset : offset + limit])


def test_export_paginates_and_restores_dtypes(tmp_path: Path) -> None:
    """JSON 把 Decimal 变字符串：导出的 parquet 里必须还是数值，编号列必须还是字符串。"""
    rows = [
        {"device_id": "00123", "n": "3", "amount": "812.71", "day": "2025-02-01"},
        {"device_id": "00124", "n": "4", "amount": "12.5", "day": "2025-02-02"},
        {"device_id": "00125", "n": "5", "amount": "1.25", "day": "2025-02-03"},
        {"device_id": "00126", "n": "6", "amount": "100", "day": "2025-02-04"},
        {"device_id": "00127", "n": "7", "amount": "0.5", "day": "2025-02-05"},
    ]
    config = replace(make_config(tmp_path), export_page_rows=2)
    gateway = PagedGateway(
        config,
        rows=rows,
        types={"device_id": "String", "n": "UInt32", "amount": "Decimal(12, 2)", "day": "Date"},
        estimate=5,
    )
    target = tmp_path / "out" / "demo.parquet"

    outcome = export_parquet(gateway, config, "SELECT * FROM t", target, "demo.parquet")

    assert outcome.rows == 5
    assert outcome.estimated_rows == 5
    assert outcome.staged.name == "demo.parquet"
    assert outcome.staged.size_bytes == target.stat().st_size

    frame = pd.read_parquet(target)
    assert list(frame.columns) == ["device_id", "n", "amount", "day"]
    assert str(frame["n"].dtype) == "Int64"
    assert str(frame["amount"].dtype) == "float64"
    assert str(frame["day"].dtype) == "datetime64[ns]"
    assert frame["device_id"].tolist() == ["00123", "00124", "00125", "00126", "00127"]
    assert frame["amount"].sum() == pytest.approx(926.96)

    # 40 + 40 的页大小来自配置；这里是 2 + 2 + 1 三页
    pages = [call for call in gateway.calls if "LIMIT" in str(call["args"].get("sql"))]
    assert len(pages) == 3
    assert all(call["args"]["sql"].startswith("SELECT * FROM (") for call in pages)


def test_export_rejects_by_estimate_before_counting(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path), export_max_rows=10)
    gateway = PagedGateway(config, rows=[], estimate=99, total=99)
    with pytest.raises(ExportRejected, match="预估"):
        export_parquet(gateway, config, "SELECT * FROM t", tmp_path / "x.parquet", "x.parquet")
    assert all("count() AS _rows" not in str(call["args"].get("sql")) for call in gateway.calls)


def test_export_rejects_empty_result(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    gateway = PagedGateway(config, rows=[], estimate=0, total=0)
    target = tmp_path / "x.parquet"
    with pytest.raises(ExportRejected, match="没有返回任何行"):
        export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert not target.exists()


def test_export_rejects_too_many_rows(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path), export_max_rows=10)
    gateway = PagedGateway(config, rows=[{"a": i} for i in range(11)], estimate=11, total=11)
    with pytest.raises(ExportRejected, match="超过上限"):
        export_parquet(gateway, config, "SELECT * FROM t", tmp_path / "x.parquet", "x.parquet")


def test_export_timeout_leaves_no_file(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path), export_timeout=0.0)
    gateway = PagedGateway(config, rows=[{"a": 1}], estimate=1, total=1)
    target = tmp_path / "x.parquet"
    with pytest.raises(ExportRejected, match="上限"):
        export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert not target.exists()


def test_export_failure_midway_leaves_no_file(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path), export_page_rows=1)
    rows = [{"a": i} for i in range(4)]
    gateway = PagedGateway(config, rows=rows, estimate=4, total=4, fail_page=3)
    target = tmp_path / "x.parquet"
    with pytest.raises(McpTransportError):
        export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert not target.exists()


def test_export_rejects_oversized_file(tmp_path: Path) -> None:
    config = replace(make_config(tmp_path), export_max_mb=0)
    gateway = PagedGateway(config, rows=[{"a": 1}], estimate=1, total=1)
    target = tmp_path / "x.parquet"
    with pytest.raises(ExportRejected, match="已删除"):
        export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert not target.exists()


def test_export_survives_describe_failure(tmp_path: Path) -> None:
    """DESCRIBE 拿不到类型时退化为原样保留，不阻断导出。"""
    config = make_config(tmp_path)

    class NoDescribeGateway(PagedGateway):
        def call(self, tool: str, arguments: dict[str, Any], *, timeout: float) -> dict[str, Any]:
            if str(arguments.get("sql") or "").startswith("DESCRIBE"):
                raise McpTransportError("describe 不可用")
            return super().call(tool, arguments, timeout=timeout)

    gateway = NoDescribeGateway(config, rows=[{"a": "1"}], estimate=1, total=1)
    target = tmp_path / "x.parquet"
    outcome = export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert outcome.rows == 1
    assert target.exists()
    assert str(pd.read_parquet(target)["a"].dtype) in {"object", "string"}


def test_sha256_matches_file(tmp_path: Path) -> None:
    config = make_config(tmp_path)
    gateway = PagedGateway(config, rows=[{"a": 1}], estimate=1, total=1)
    target = tmp_path / "x.parquet"
    outcome = export_parquet(gateway, config, "SELECT * FROM t", target, "x.parquet")
    assert outcome.staged.sha256 == export_mod._sha256(target)
    assert len(outcome.staged.sha256) == 64
