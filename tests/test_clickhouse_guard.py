"""SQL 限额与结果渲染：纯函数边界。"""

from __future__ import annotations

import pytest

from sandbox_agent.clickhouse.guard import (
    SqlRejected,
    cap_sql,
    first_keyword,
    render_result_text,
    render_table,
    validate_export_sql,
)


def test_select_is_wrapped_with_limit() -> None:
    sql, wrapped = cap_sql("SELECT a FROM t", 200)
    assert wrapped is True
    assert "LIMIT 201" in sql
    assert "SELECT * FROM (" in sql


def test_existing_limit_is_still_capped() -> None:
    """实测 driver 的 query_limit 对自带 LIMIT 的查询不生效，必须自己再包一层。"""
    sql, wrapped = cap_sql("SELECT number FROM system.numbers LIMIT 1000", 200)
    assert wrapped is True
    assert sql.rstrip().endswith("LIMIT 201")


def test_with_cte_is_wrapped() -> None:
    sql, wrapped = cap_sql("WITH x AS (SELECT 1) SELECT * FROM x", 10)
    assert wrapped is True
    assert "LIMIT 11" in sql


def test_trailing_semicolon_removed() -> None:
    sql, _ = cap_sql("SELECT 1;", 10)
    assert ";)" not in sql
    assert sql.count(";") == 0


def test_leading_comment_does_not_confuse_keyword() -> None:
    assert first_keyword("-- 注释\nSELECT 1") == "select"
    assert first_keyword("/* 块注释 */ SELECT 1") == "select"
    _sql, wrapped = cap_sql("-- 说明\nSELECT 1", 10)
    assert wrapped is True


@pytest.mark.parametrize("sql", ["DESCRIBE TABLE t", "EXPLAIN SELECT 1", "SHOW DATABASES", "EXISTS TABLE t"])
def test_passthrough_statements_are_not_wrapped(sql: str) -> None:
    out, wrapped = cap_sql(sql, 10)
    assert wrapped is False
    assert "LIMIT" not in out


@pytest.mark.parametrize(
    "sql,needle",
    [
        ("SELECT * FROM t INTO OUTFILE '/tmp/x'", "INTO OUTFILE"),
        ("SELECT * FROM t FORMAT JSON", "FORMAT"),
    ],
)
def test_dangerous_clauses_rejected(sql: str, needle: str) -> None:
    with pytest.raises(SqlRejected) as excinfo:
        cap_sql(sql, 10)
    assert needle in str(excinfo.value)


@pytest.mark.parametrize("sql", ["DROP TABLE t", "INSERT INTO t VALUES (1)", "ALTER TABLE t ADD c Int8", ""])
def test_non_select_rejected(sql: str) -> None:
    with pytest.raises(SqlRejected):
        cap_sql(sql, 10)


def test_export_validation_adds_no_limit() -> None:
    sql = validate_export_sql("SELECT * FROM t")
    assert sql == "SELECT * FROM t"
    assert "LIMIT" not in sql


def test_export_rejects_writes() -> None:
    with pytest.raises(SqlRejected):
        validate_export_sql("CREATE TABLE x (a Int8) ENGINE Memory")


def test_table_renders_aligned() -> None:
    text = render_table(["区域", "销售额"], [("华东", 992000), ("华南", 751000)], keep=10)
    lines = text.splitlines()
    assert lines[0].split() == ["区域", "销售额"]
    assert set(lines[1]) == {"-", " "}
    assert "华东" in lines[2]
    assert "992000" in lines[2]


def test_table_limits_columns() -> None:
    columns = [f"c{i}" for i in range(30)]
    row = tuple(range(30))
    text = render_table(columns, [row], keep=5)
    assert "c19" in text
    assert "c20" not in text
    assert "共 30 列" in text


def test_null_and_long_cell() -> None:
    text = render_table(["a", "b"], [(None, "x" * 200)], keep=5)
    assert "NULL" in text
    assert "…" in text
    assert "x" * 200 not in text


def test_string_quoted_number_not() -> None:
    """device_id 是 String，若不加引号模型会当整数算平均——必须能分辨。"""
    text = render_table(["device_id", "cnt"], [("6122", 6122)], keep=5)
    assert "'6122'" in text
    assert " 6122" in text


def test_float_formatted_compactly() -> None:
    text = render_table(["v"], [(1234567.891,)], keep=5)
    assert "1.23457e+06" in text or "1234568" in text
    assert "'" not in text


def test_result_text_reports_truncation() -> None:
    rows = [(i,) for i in range(201)]
    text = render_result_text(
        tool="ch_query",
        elapsed_ms=42,
        columns=["n"],
        rows=rows,
        max_rows=200,
        max_chars=6000,
    )
    assert "已截断为 200 行" in text
    assert "ch_export_query" in text
    assert "200" in text


def test_result_text_truncates_by_chars() -> None:
    rows = [("y" * 500,) for _ in range(100)]
    text = render_result_text(
        tool="ch_query",
        elapsed_ms=1,
        columns=["v"],
        rows=rows,
        max_rows=200,
        max_chars=800,
    )
    assert len(text) <= 900
    assert "已省略" in text


def test_empty_result_explains() -> None:
    text = render_result_text(
        tool="ch_query", elapsed_ms=1, columns=["a"], rows=[], max_rows=200, max_chars=6000
    )
    assert "空结果" in text
