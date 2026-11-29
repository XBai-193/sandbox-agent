"""把旧平铺布局的会话目录搬进用户桶（``workspace/<sid>`` → ``workspace/<owner_key>/<sid>``）。

背景：ADR-032 之前 ``workspace/`` 与 ``data/`` 都是平铺的，多用户时两个人能看见彼此
的会话目录名与上传文件名（目录键不含 user_id，违反规范 §7.1）。新布局按用户名分桶，
旧目录**仍然可读**（``paths.find_session_dir`` 会兜底找回），所以迁移是可选的。

这里只搬会话目录，不搬 ``data/`` 里的上传副本：
一份副本可能被多个用户的会话按内容哈希引用，搬进任何一个桶都会让其他人读不到；
``Session.restore_uploads`` 保留了对旧平铺 ``data/<name>`` 的读取兜底（ADR-032）。

用法::

    python -m sandbox_agent.server.app --migrate-owners          # 预演
    python -m sandbox_agent.server.app --migrate-owners --yes    # 真搬
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass, field
from pathlib import Path

from ..config import Settings
from ..paths import legacy_flat_session_dirs, new_session_dir_in, owner_key
from . import store

logger = logging.getLogger(__name__)


@dataclass
class MigrationReport:
    """一次迁移的结果：``moved`` 是真搬/将搬，``conflicts`` 是目标已存在的。"""

    dry_run: bool = True
    moved: list[tuple[str, Path, Path]] = field(default_factory=list)
    conflicts: list[tuple[str, Path, Path]] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.moved) + len(self.conflicts)

    def summary(self) -> str:
        head = "预演（未搬迁）" if self.dry_run else "已迁移"
        return (
            f"{head}：共 {self.total} 个旧布局会话目录，可迁移 {len(self.moved)} 个，"
            f"目标已存在跳过 {len(self.conflicts)} 个"
        )


def migrate_flat_sessions(settings: Settings, *, dry_run: bool = True) -> MigrationReport:
    """按 ``state.json`` 里的 ``owner`` 把旧平铺会话目录搬进用户桶。"""
    report = MigrationReport(dry_run=dry_run)
    for directory in legacy_flat_session_dirs(settings.workspace_dir):
        state = store.preview_state(directory)
        owner = str(state.get("owner") or "") or None
        target = new_session_dir_in(settings.workspace_dir, directory.name, owner)
        if target.exists():
            report.conflicts.append((owner_key(owner), directory, target))
            continue
        if dry_run:
            report.moved.append((owner_key(owner), directory, target))
            continue
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(directory), str(target))
        except OSError:
            logger.warning("迁移会话目录失败，保持原位：%s", directory, exc_info=True)
            continue
        report.moved.append((owner_key(owner), directory, target))
    return report
