"""清理"孤儿 thread"：``checkpoints`` 里存在、``sessions`` 里已经没有的 thread_id。

为什么会有孤儿：checkpointer 的 4 张表没有外键（不是我们的表），正常路径
``manager.delete()`` 会显式调 ``delete_thread()``；但进程被杀、手工删库、
或早期版本漏删都会留下残留。官方文档也明确 checkpoint 会无界增长，需要保留策略。

用法：
    python scripts/prune_orphan_checkpoints.py            # 只统计
    python scripts/prune_orphan_checkpoints.py --delete   # 真删
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from sandbox_agent.config import Settings
from sandbox_agent.server.history.pg import build_pool

# checkpointer 自己的 4 张表：按 thread_id 删即可，blobs 跟着 version 走
_TABLES = ("checkpoint_writes", "checkpoint_blobs", "checkpoints")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="清理没有对应会话的 checkpoint thread")
    parser.add_argument("--delete", action="store_true", help="真的删除（默认只统计）")
    args = parser.parse_args(argv)

    settings = Settings()
    if not settings.pg_enabled:
        print("未启用 PostgreSQL：请设置 SANDBOX_AGENT_PG_ENABLED=1 与 SANDBOX_AGENT_PG_DSN", file=sys.stderr)
        return 2

    pool = build_pool(settings)
    try:
        with pool.connection() as conn:
            rows = conn.execute(
                "SELECT DISTINCT c.thread_id,"
                " (SELECT count(*) FROM checkpoints x WHERE x.thread_id = c.thread_id) AS n"
                " FROM checkpoints c"
                " WHERE NOT EXISTS (SELECT 1 FROM sessions s WHERE s.id = c.thread_id)"
            ).fetchall()
            if not rows:
                print("没有孤儿 thread")
                return 0
            for row in rows:
                print(f"{'删除' if args.delete else '孤儿'} {row['thread_id']}（{row['n']} 个 checkpoint）")
                if args.delete:
                    for table in _TABLES:
                        conn.execute(f"DELETE FROM {table} WHERE thread_id = %s", (row["thread_id"],))
        print(f"\n合计 {len(rows)} 个 thread")
        if not args.delete:
            print("这是干跑（dry-run），加 --delete 才会真的删")
        return 0
    finally:
        pool.close()


if __name__ == "__main__":
    sys.exit(main())
