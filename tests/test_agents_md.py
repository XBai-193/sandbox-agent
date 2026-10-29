"""AGENTS.md 的守门测试：行数上限 + 引用路径必须存在（知识库新鲜度）。

验收清单（Q45）要求「知识库有 CI 检查新鲜度」；把它做成普通 pytest 用例，
CI 里的 `pytest -m "not sandbox"` 会自动带上，不需要额外步骤。
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
AGENTS = ROOT / "AGENTS.md"

# 行数上限来自 harness 规范：AGENTS.md 是索引不是百科，超了应把内容挪到 README / ADR
MAX_LINES = 100

# 这些目录不入库（见 .gitignore），本地存在与否不能作为断言依据
_UNVERSIONED_PREFIXES = (".workbuddy", ".venv", ".idea", ".pytest_cache", ".ruff_cache")

_BACKTICK = re.compile(r"`([^`\n]+)`")


def _tokens(text: str) -> list[str]:
    return _BACKTICK.findall(text)


def _is_repo_path(token: str) -> bool:
    """只校验「仓库相对路径」形态的引用：含 `/`、不以 `/` 开头、无空白与占位符。"""
    if "/" not in token or token.startswith("/"):
        return False
    if any(ch in token for ch in " <>*$()[]{}\\\"'"):
        return False
    return not token.startswith(_UNVERSIONED_PREFIXES)


def test_agents_md_exists_and_stays_a_catalog() -> None:
    text = AGENTS.read_text(encoding="utf-8")
    assert text.strip(), "AGENTS.md 不能为空"
    lines = text.splitlines()
    assert len(lines) <= MAX_LINES, (
        f"AGENTS.md 已 {len(lines)} 行，超过 {MAX_LINES} 行索引上限：把细节挪到 README 或 ADR"
    )


def test_agents_md_referenced_paths_exist() -> None:
    """引用的文件被移动/删除后这里会红——这是"文档过期"的最便宜探测器。"""
    text = AGENTS.read_text(encoding="utf-8")
    missing = sorted(
        {token for token in _tokens(text) if _is_repo_path(token) and not (ROOT / token).exists()}
    )
    assert not missing, f"AGENTS.md 引用了不存在的路径：{missing}"


def test_agents_md_keeps_verification_commands() -> None:
    """验证命令是 AGENTS.md 的核心价值：缺了它，接手的人只能靠猜。"""
    text = AGENTS.read_text(encoding="utf-8")
    assert "pytest" in text and "ruff" in text
