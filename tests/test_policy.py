from __future__ import annotations

from sandbox_agent.sandbox.policy import scan_code


def test_blocks_network_import() -> None:
    result = scan_code("import requests\nprint(requests.get('https://example.com').status_code)")
    assert result.blocked
    assert any(finding.rule == "network" for finding in result.findings)


def test_blocks_socket_from_import() -> None:
    assert scan_code("from socket import socket\ns = socket()").blocked


def test_blocks_subprocess() -> None:
    result = scan_code("import subprocess\nsubprocess.run(['ls'])")
    assert result.blocked
    assert any(finding.rule == "process" for finding in result.findings)


def test_blocks_dangerous_call() -> None:
    result = scan_code("import os\nos.system('rm -rf /')")
    assert result.blocked
    assert any(finding.rule == "dangerous-call" for finding in result.findings)


def test_blocks_sensitive_path_literal() -> None:
    result = scan_code("print(open('/etc/passwd').read())")
    assert result.blocked
    assert any(finding.rule == "sensitive-path" for finding in result.findings)


def test_blocks_delete_outside_workspace() -> None:
    result = scan_code("import os\nos.remove('/data/report.xlsx')")
    assert result.blocked
    assert any(finding.rule == "fs-scope" for finding in result.findings)


def test_allows_delete_inside_workspace() -> None:
    assert not scan_code("import os\nos.remove('/sandbox/work/tmp.csv')").blocked


def test_syntax_error_is_not_blocked() -> None:
    """语法错误交给沙箱回显真实报错，比静态审查的猜测更有用。"""
    result = scan_code("def broken(")
    assert not result.blocked
    assert result.parse_error is not None


def test_allows_typical_pandas_analysis() -> None:
    code = (
        "import pandas as pd\n"
        "df = pd.read_excel('/sandbox/data/a.xlsx', sheet_name='订单明细')\n"
        "print(df.groupby('区域')['销售额'].sum().sort_values(ascending=False))\n"
    )
    result = scan_code(code)
    assert not result.blocked
    assert result.findings == []


def test_dynamic_exec_only_warns() -> None:
    result = scan_code("eval('1 + 1')")
    assert not result.blocked
    assert any(finding.rule == "dynamic-exec" for finding in result.findings)


def test_feedback_is_actionable() -> None:
    feedback = scan_code("import socket").as_feedback()
    assert "未执行" in feedback
    assert "/sandbox/data" in feedback
