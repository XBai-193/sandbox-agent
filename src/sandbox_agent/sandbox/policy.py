"""静态代码审查（advisory guard）。

**它不是安全边界**——真正的边界是 Docker 容器（断网、丢弃 capability、非 root、资源上限）。
这一层的价值在于两点：

1. 把"注定失败"的代码挡在执行前，给模型一条可读的拒绝理由和改写方向，
   而不是让它等 90 秒超时或拿到一段难懂的 OSError；
2. 把"为什么拒绝"写进 trace，事后可审计、可回归。

判定用 AST 而不是正则：正则会把列名里的 ``socket`` 误判成网络调用。
解析失败（语法错误）时**放行**，让沙箱把真实的 SyntaxError 回显给模型——那才是最好的反馈。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Literal

Severity = Literal["block", "warn"]

# 断网容器里调这些只会得到晦涩的报错，提前拒绝并给出替代方案更有用。
NETWORK_MODULES = frozenset(
    {
        "socket",
        "ssl",
        "requests",
        "urllib",
        "urllib3",
        "httpx",
        "http",
        "aiohttp",
        "ftplib",
        "smtplib",
        "telnetlib",
        "paramiko",
        "xmlrpc",
        "websocket",
        "websockets",
        # 数据库驱动：容器断网且未安装，提前拦下并指向 ch_export_query
        "clickhouse_connect",
        "clickhouse_driver",
        "pymysql",
        "psycopg2",
        "sqlalchemy",
    }
)

# 进程/内核级操作：容器内也没有权限，且是逃逸链上最常见的跳板。
DANGEROUS_MODULES = frozenset({"subprocess", "ctypes", "pty", "multiprocessing", "signal"})

# 具体调用点：模块级禁用过于粗暴，按调用点禁更精确。
DANGEROUS_CALLS = frozenset(
    {
        "os.system",
        "os.popen",
        "os.execv",
        "os.execve",
        "os.execl",
        "os.execlp",
        "os.spawnv",
        "os.fork",
        "os.forkpty",
        "os.setuid",
        "os.setgid",
        "os.setresuid",
        "shutil.rmtree",
        "shutil.move",
        "pathlib.Path.unlink",
        "os.chroot",
        "os.kill",
        "os.killpg",
    }
)

# 命中即拒绝的敏感路径片段：容器里本来就访问不到，出现即说明意图可疑。
SENSITIVE_PATH_FRAGMENTS = (
    "/etc/passwd",
    "/etc/shadow",
    "/etc/sudoers",
    "/proc/",
    "/sys/",
    "/root/",
    ".ssh/",
    ".aws/credentials",
    "docker.sock",
    "/var/run/docker",
)

# 这些不是逃逸手段，但会绕过静态审查；降级为 warn，让 trace 里留痕。
DYNAMIC_EXEC_NAMES = frozenset({"eval", "exec", "compile", "__import__"})

SANDBOX_ROOTS = ("/sandbox/", "/tmp/")


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    rule: str
    detail: str


@dataclass(slots=True)
class ScanResult:
    findings: list[Finding] = field(default_factory=list)
    parse_error: str | None = None

    @property
    def blocked(self) -> bool:
        return any(f.severity == "block" for f in self.findings)

    @property
    def warnings(self) -> list[Finding]:
        return [f for f in self.findings if f.severity == "warn"]

    def as_feedback(self) -> str:
        """渲染成给模型看的拒绝说明——要给出下一步，而不只是"不行"。"""
        blocks = [f for f in self.findings if f.severity == "block"]
        lines = [
            "【代码被安全策略拦截，未执行】",
            "",
            "命中规则：",
            *(f"- [{f.rule}] {f.detail}" for f in blocks),
            "",
            "改写建议：",
            "- 沙箱容器已完全断网（network_mode=none），任何联网调用都无法成功；"
            "请只使用已安装的本地库（pandas/numpy/openpyxl/matplotlib/pyarrow/scipy）。",
            "- 不能启动子进程或调用系统命令；文件读写请限制在 /sandbox/data（输入）、"
            "/sandbox/work（中间产物）、/sandbox/out（交付产物）之内。",
            "- 如果确实需要某项能力，请在回答里说明限制，而不是尝试绕过。",
        ]
        if any(f.rule == "network" and "clickhouse" in f.detail for f in blocks):
            lines.append(
                "- 要查数据库请改用 `ch_list_tables` / `ch_query` / `ch_export_query` 工具（由宿主代访）；"
                "需要明细就先 `ch_export_query` 导出 parquet 到 /sandbox/data，再用 pandas 读。"
            )
        return "\n".join(lines)


def _module_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Import):
        return node.names[0].name.split(".")[0] if node.names else None
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] or None
    return None


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        parts: list[str] = [func.attr]
        cur = func.value
        while isinstance(cur, ast.Attribute):
            parts.append(cur.attr)
            cur = cur.value
        if isinstance(cur, ast.Name):
            parts.append(cur.id)
            return ".".join(reversed(parts))
    return None


def _literal_strings(node: ast.AST) -> list[str]:
    return [n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def scan_code(code: str) -> ScanResult:
    """对代码做一次 AST 审查，返回命中项。不修改、不执行代码。"""
    result = ScanResult()
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:  # 交给沙箱回显真实语法错误
        result.parse_error = f"{exc.__class__.__name__}: {exc.msg} (line {exc.lineno})"
        return result

    for node in ast.walk(tree):
        module = _module_name(node)
        if module:
            if module in NETWORK_MODULES:
                result.findings.append(
                    Finding("block", "network", f"导入了网络相关模块 `{module}`，沙箱无出网能力")
                )
            elif module in DANGEROUS_MODULES:
                result.findings.append(
                    Finding("block", "process", f"导入了进程/底层模块 `{module}`，沙箱不提供该能力")
                )

        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name in DANGEROUS_CALLS:
                result.findings.append(
                    Finding("block", "dangerous-call", f"调用了 `{name}()`，属于破坏性/提权操作")
                )
            elif name in DYNAMIC_EXEC_NAMES:
                result.findings.append(
                    Finding("warn", "dynamic-exec", f"使用了 `{name}()`，会绕过静态审查")
                )
            elif name in {"os.remove", "os.unlink", "os.rmdir"}:
                for arg in node.args:
                    for text in _literal_strings(arg):
                        if text.startswith("/") and not text.startswith(SANDBOX_ROOTS):
                            result.findings.append(
                                Finding(
                                    "block",
                                    "fs-scope",
                                    f"尝试删除沙箱工作区之外的路径 `{text}`",
                                )
                            )

        for text in _literal_strings(node):
            lowered = text.lower()
            for fragment in SENSITIVE_PATH_FRAGMENTS:
                if fragment in lowered:
                    result.findings.append(
                        Finding("block", "sensitive-path", f"代码中出现敏感路径 `{fragment}`")
                    )

    # 去重（同一规则同一细节只留一条），保持输出稳定便于测试
    result.findings = list({(f.severity, f.rule, f.detail): f for f in result.findings}.values())
    return result
