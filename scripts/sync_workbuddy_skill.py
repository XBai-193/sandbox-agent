#!/usr/bin/env python3
"""把 `skills/<name>/` 同步到 `.workbuddy/skills/<name>/`（WorkBuddy 侧副本）。

为什么需要这个脚本：WorkBuddy 扫描 `.workbuddy/skills/` 时按目录项判断类型，
Windows 的目录联接（junction）在 Node 的 `readdirSync(withFileTypes)` 里是
`isSymbolicLink: true / isDirectory: false`，会被跳过。所以只能放**真实目录**，
而真实目录就有两份，必须有个同步闸门。

用法（仓库根执行）::

    python scripts/sync_workbuddy_skill.py            # 同步全部技能
    python scripts/sync_workbuddy_skill.py --check    # 只报告差异，不写盘（CI 友好）
    python scripts/sync_workbuddy_skill.py access-latency-report

改完 `skills/` 里的东西记得跑一次；`--check` 返回码 1 表示有差异。
"""

from __future__ import annotations

import argparse
import hashlib
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "skills"
TARGET = ROOT / ".workbuddy" / "skills"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def collect(root: Path) -> dict[str, Path]:
    """相对路径 → 绝对路径。跳过 __pycache__ 之类的运行时垃圾。"""
    files: dict[str, Path] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        if "__pycache__" in relative or relative.endswith(".pyc"):
            continue
        files[relative] = path
    return files


def sync_one(name: str, *, check: bool) -> tuple[int, int, int, list[str]]:
    """返回 (新增, 更新, 删除, 提示信息)。"""
    source, target = SOURCE / name, TARGET / name
    if not source.is_dir():
        raise SystemExit(f"技能不存在：{source}")

    src_files, dst_files = collect(source), collect(target)
    created = updated = removed = 0
    notes: list[str] = []

    for relative, path in src_files.items():
        counterpart = target / relative
        if not counterpart.is_file():
            created += 1
            if not check:
                counterpart.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, counterpart)
        elif digest(path) != digest(counterpart):
            updated += 1
            if not check:
                shutil.copy2(path, counterpart)

    for relative in dst_files:
        if relative not in src_files:
            removed += 1
            notes.append(f"副本多出文件（会被删除）：{relative}")
            if not check:
                (target / relative).unlink(missing_ok=True)

    if not check and (created or updated or removed):
        for directory in sorted(target.rglob("*"), reverse=True):
            if directory.is_dir() and not any(directory.iterdir()):
                directory.rmdir()

    return created, updated, removed, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步 skills/ 到 .workbuddy/skills/")
    parser.add_argument("names", nargs="*", help="要同步的技能名；留空表示全部")
    parser.add_argument("--check", action="store_true", help="只检查差异，不写盘")
    args = parser.parse_args(argv)

    if not SOURCE.is_dir():
        raise SystemExit(f"没有 skills/ 目录：{SOURCE}")

    names = args.names or sorted(path.name for path in SOURCE.iterdir() if (path / "SKILL.md").is_file())
    if not names:
        print("skills/ 下没有可同步的技能")
        return 0

    total = 0
    for name in names:
        created, updated, removed, notes = sync_one(name, check=args.check)
        total += created + updated + removed
        mark = "✓" if not (created or updated or removed) else ("≠" if args.check else "→")
        print(f"{mark} {name}: 新增 {created} · 更新 {updated} · 删除 {removed}")
        for note in notes:
            print(f"    {note}")

    target_note = "存在差异（未写入）" if args.check and total else ("已同步" if not args.check else "无差异")
    print(f"\n目标目录：{TARGET}\n{target_note}")
    if args.check and total:
        print("提示：跑一次 `python scripts/sync_workbuddy_skill.py` 同步，然后重启会话让其重新索引。")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
