"""把 ``workspace/<id>/`` 里既有的会话一次性回填进 PostgreSQL。

用法::

    python -m sandbox_agent.server.history.backfill --workspace workspace --dry-run
    python -m sandbox_agent.server.history.backfill --workspace workspace --apply
    python -m sandbox_agent.server.history.backfill --workspace workspace --apply --force

设计取舍：
- **源端复用 ``store``**：``read_state() or migrate_from_trace()``，老会话（只有
  trace.jsonl）也能导，「聊过什么」不至于丢；
- **幂等**：默认跳过已经导入过的会话（``turns > 0``）；``--force`` 先删再导，
  适合"回填后又重放了 trace"的场景，整段包在一个事务里；
- **``turn_id`` 按真实提问重新编号**：``state.json`` 的 ``turn_seq`` 把失败轮也计了数，
  两者语义不同，不能直接搬（脚本 docstring 记下这个已知偏差）；
- **不删 `state.json`**：留一版只读回滚介质。
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage

from ...agent import split_turns
from ...config import Settings
from ...turns import is_real_turn_start
from .. import store
from .pg_store import PgHistoryStore

logger = logging.getLogger(__name__)


def _trace_records(directory: Path) -> list[dict[str, Any]]:
    path = directory / store.TRACE_NAME
    if not path.is_file():
        return []
    records: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return records


def plan_session(directory: Path) -> dict[str, Any] | None:
    """读一个会话目录，给出"要导入什么"。不写任何东西。"""
    if not store.is_session_dir(directory):
        return None
    state = store.read_state(directory) or store.migrate_from_trace(directory)
    messages = store.history_of(state)
    if not messages:
        return None
    turns = split_turns(messages, is_real_turn_start)
    return {
        "id": directory.name,
        "title": str(state.get("title") or ""),
        "turn_seq": int(state.get("turn_seq") or len(turns)),
        "turns": turns,
        "uploads": list(state.get("files") or []),
        "trace": _trace_records(directory),
        # 归属跟着会话走；老 state.json 没有 owner 就是 None（无主，见 ADR-024）
        "owner": str(state.get("owner") or "") or None,
    }


def apply_plan(store_: PgHistoryStore, plan: dict[str, Any], *, force: bool) -> None:
    session_id = plan["id"]
    if force:
        store_.delete_session(session_id)
    store_.create_session(session_id, owner=plan.get("owner"))
    uploads = plan["uploads"]
    turns: list[list[BaseMessage]] = plan["turns"]
    for index, turn in enumerate(turns):
        store_.persist(
            session_id,
            title=plan["title"] if index == 0 else None,
            turn_seq=index + 1,
            # 文件清单只在最后一轮写一次：persist 是"整份替换"语义，
            # 每轮都写一遍纯属白做工
            uploads=uploads if index == len(turns) - 1 else [],
            new_messages=turn,
        )
    if not turns and uploads:
        store_.persist(session_id, title=plan["title"] or None, turn_seq=0, uploads=uploads, new_messages=[])
    store_.insert_trace_events(session_id, plan["trace"])


def run(
    store_: PgHistoryStore,
    plans: list[dict[str, Any]],
    *,
    apply: bool,
    force: bool,
) -> tuple[int, int]:
    """执行（或预演）回填。返回 ``(已导入/待导入, 跳过)``。"""
    imported = skipped = 0
    for plan in plans:
        existing = store_.get_session(plan["id"])
        if existing is not None and existing.turns > 0 and not force:
            skipped += 1
            print(f"跳过（已存在）{plan['id']}")
            continue
        messages = sum(len(turn) for turn in plan["turns"])
        print(
            f"{'导入' if apply else '待导入'} {plan['id']}"
            f" · {len(plan['turns'])} 轮 / {messages} 条消息"
            f" / {len(plan['uploads'])} 个文件 / {len(plan['trace'])} 条事件"
        )
        if apply:
            apply_plan(store_, plan, force=force)
        imported += 1
    return imported, skipped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把 workspace/ 下的会话回填进 PostgreSQL")
    parser.add_argument("--workspace", default="workspace", help="会话目录根（默认 workspace）")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    mode.add_argument("--apply", action="store_true", help="真正写库")
    parser.add_argument("--force", action="store_true", help="已存在的会话也重导（先删后写）")
    args = parser.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    settings = Settings()
    if not settings.pg_enabled:
        print("未启用 PostgreSQL：请设置 SANDBOX_AGENT_PG_ENABLED=1 与 SANDBOX_AGENT_PG_DSN", file=sys.stderr)
        return 2

    root = Path(args.workspace)
    if not root.is_dir():
        print(f"目录不存在：{root}", file=sys.stderr)
        return 2

    store_ = PgHistoryStore(settings)
    plans = [plan for directory in sorted(root.iterdir()) if (plan := plan_session(directory))]
    try:
        imported, skipped = run(store_, plans, apply=args.apply, force=args.force)
        print(
            f"\n汇总：会话 {len(plans)} 个，"
            f"{'已导入' if args.apply else '待导入'} {imported}，跳过 {skipped}"
        )
        return 0
    finally:
        store_.close()


if __name__ == "__main__":
    sys.exit(main())
