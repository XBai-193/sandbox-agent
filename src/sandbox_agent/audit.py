"""审计事件：单一出口的结构化 JSON 行。

为什么与 trace 并存：``trace.jsonl`` 面向**复现**（代码、stdout、产物，按会话存），
审计面向**合规与运维**（谁在什么时候创建/销毁/执行/读了什么、回收了多少），
要求是机器可检索、轮转策略简单、不随会话目录被清理。两者都是本地 append-only
文件，不新增 REST 面（规范 §9；ADR-034）。

事件类别固定六个：``session.created`` / ``session.opened`` / ``session.destroyed`` /
``executed`` / ``file_read`` / ``reconciled``。新增类别要先改这里，
避免日志里出现拼写不一致的 action（下游按 action 统计，改名等于丢历史）。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

AUDIT_ACTIONS = (
    "session.created",
    "session.opened",
    "session.destroyed",
    "executed",
    "file_read",
    "reconciled",
)

# 独立 logger：配置 ``--log-file`` 时与业务日志进同一文件（按行区分），
# 需要单独落盘时外部加一个 handler 即可，不必改代码。
audit_logger = logging.getLogger("sandbox_agent.audit")


def audit_event(action: str, **fields: Any) -> None:
    """写一条审计事件（不会抛异常，不能因为它影响主流程）。"""
    if action not in AUDIT_ACTIONS:
        raise ValueError(f"未知审计事件：{action}")
    record = {
        "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
        "audit": action,
        **fields,
    }
    try:
        audit_logger.info(json.dumps(record, ensure_ascii=False, default=str))
    except Exception:  # noqa: BLE001 - 审计失败不能拖垮执行
        audit_logger.warning("审计事件序列化失败：action=%s", action, exc_info=True)
