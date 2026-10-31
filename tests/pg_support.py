"""PG 用例的共用约定。

**测试库名必须含 `test`**：这些用例的 fixture 会 `DELETE FROM sessions` 把表清空，
指向开发库就等于把回填好的数据删掉（本机已经被坑过一次）。库名不含 `test` 时直接 skip，
并且把原因打出来——静默跳过比误删更难查。
"""

from __future__ import annotations

import os

import pytest
from psycopg.conninfo import conninfo_to_dict


def require_test_dsn() -> str:
    dsn = os.getenv("SANDBOX_AGENT_TEST_PG_DSN")
    if not dsn:
        pytest.skip("未设置 SANDBOX_AGENT_TEST_PG_DSN，跳过 PG 用例")
    dbname = str(conninfo_to_dict(dsn).get("dbname") or "")
    if "test" not in dbname:
        pytest.skip(f"测试库名必须含 test（当前是 {dbname or '?'}）：PG 用例会整表清空，不能指向开发库")
    return dsn
