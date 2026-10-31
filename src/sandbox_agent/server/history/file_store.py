"""文件后端：把 ``workspace/<id>/state.json`` 包成 :class:`HistoryStore`。

保留它的两个理由：
1. CI 既没有 Docker 也没有 PostgreSQL（.github/workflows/ci.yml），文件后端让
   会话列表、回看、落盘这些逻辑继续有真实覆盖；
2. 一次性回填脚本要"读 file、写 pg"，它同时也是迁移的源端实现。

行为与原 ``store`` 模块逐字一致，只是把 ``Path`` 换成了 ``session_id``。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage

from .. import store
from .base import SessionRow, Transcript

logger = logging.getLogger(__name__)


class FileHistoryStore:
    """把会话历史写进 ``workspace/<session_id>/``（生产默认的降级路径）。"""

    def __init__(self, workspace_dir: Path) -> None:
        self._workspace = workspace_dir

    # ------------------------------------------------------------------ 元信息
    def _dir(self, session_id: str) -> Path:
        return self._workspace / session_id

    def create_session(self, session_id: str) -> None:
        # 目录在 Session.create 里建；这里无事可做（保持接口一致）
        self._dir(session_id).mkdir(parents=True, exist_ok=True)

    def get_session(self, session_id: str) -> SessionRow | None:
        directory = self._dir(session_id)
        if not store.is_session_dir(directory):
            return None
        state = store.preview_state(directory)
        if not state.get("messages") and not (directory / store.TRACE_NAME).exists():
            return None
        return SessionRow(
            id=session_id,
            title=str(state.get("title") or ""),
            turns=int(state.get("turns") or 0),
            turn_seq=int(state.get("turn_seq") or state.get("turns") or 0),
            created_at=store.created_at_of(directory, state),
            updated_at=str(state.get("updated_at") or ""),
            uploads=list(state.get("files") or []),
        )

    def list_sessions(self, live: set[str]) -> list[dict[str, Any]]:
        return store.list_records(self._workspace, live)

    def persist(
        self,
        session_id: str,
        *,
        title: str | None,
        turn_seq: int,
        uploads: list[dict[str, Any]],
        new_messages: list[BaseMessage],
    ) -> None:
        store.append_state(
            self._dir(session_id),
            new_messages=new_messages,
            title=title,
            turn_seq=turn_seq,
            files=uploads,
        )

    # ------------------------------------------------------------------ 读
    def transcript(self, session_id: str) -> Transcript | None:
        directory = self._dir(session_id)
        if not store.is_session_dir(directory):
            return None
        state = store.preview_state(directory)
        return Transcript(
            id=session_id,
            title=str(state.get("title") or "新会话"),
            messages=store.transcript(store.history_of(state)),
        )

    def load_window(self, session_id: str, turns: int) -> list[BaseMessage]:
        return store.window_messages(self._dir(session_id), turns)

    # ------------------------------------------------------------------ 删除
    def delete_session(self, session_id: str) -> list[tuple[str, str]]:
        """返回文件清单供调用方判断能否回收；真正的目录删除由上层做（含产物）。"""
        directory = self._dir(session_id)
        state = store.preview_state(directory)
        return [
            (str(item.get("name") or ""), str(item.get("sha256") or ""))
            for item in state.get("files") or []
            if item.get("name")
        ]

    def close(self) -> None:
        return None
