"""回收 ``data/`` 里没人引用的上传副本（默认只报告，不删）。

为什么需要它：``ingest.stage_file`` 按内容哈希跨会话去重，`data/` 是一份扁平共享目录
（ADR-021 明确规定"移除文件只解除登记，不删宿主副本"），所以删会话不会回收任何字节。
时间一长这里会堆满过期数据。

判据：**最近 N 天没有被任何会话的 uploads 引用**。老会话的 sha256 只有 16 位前缀
（`session.py` 写的是 `sha256[:16]`），所以比较一律用 `left(sha256, 16)`。

用法：
    python scripts/gc_data.py --days 7             # 只报告
    python scripts/gc_data.py --days 7 --delete    # 真删
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sandbox_agent.config import Settings
from sandbox_agent.paths import iter_data_files
from sandbox_agent.server.history import make_history_store


def _sha16(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()[:16]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="回收 data/ 里无人引用的上传副本")
    parser.add_argument("--days", type=int, default=7, help="超过多少天没被引用才回收（默认 7）")
    parser.add_argument("--delete", action="store_true", help="真的删除（默认只报告）")
    args = parser.parse_args(argv)

    settings = Settings()
    data_dir = settings.data_dir
    if not data_dir.is_dir():
        print(f"目录不存在：{data_dir}")
        return 0

    store = make_history_store(settings)
    try:
        referenced: set[str] = set()
        for record in store.list_sessions(set()):
            row = store.get_session(record["id"])
            for item in (row.uploads if row else []):
                referenced.add(str(item.get("sha256") or "")[:16])
    finally:
        store.close()

    cutoff = time.time() - args.days * 86400
    candidates = []
    # data/ 现在是 data/<owner_key>/<file>（ADR-032），iter_data_files 同时兼容旧平铺
    for path in iter_data_files(data_dir):
        if path.stat().st_mtime >= cutoff:
            continue
        if _sha16(path) in referenced:
            continue
        candidates.append(path)

    if not candidates:
        print("没有可回收的文件")
        return 0

    total = sum(path.stat().st_size for path in candidates)
    for path in candidates:
        label = path.relative_to(data_dir).as_posix()
        print(f"{'删除' if args.delete else '可回收'} {label}（{path.stat().st_size / 1024:.1f} KB）")
        if args.delete:
            path.unlink()
    print(f"\n合计 {len(candidates)} 个文件 / {total / 1024 / 1024:.1f} MB")
    if not args.delete:
        print("这是干跑（dry-run），加 --delete 才会真的删")
    return 0


if __name__ == "__main__":
    sys.exit(main())
