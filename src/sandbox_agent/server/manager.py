"""网页会话管理：一个会话 = 一个沙箱容器 + 一份对话历史 + 一把执行锁。

与 CLI 的差别：CLI 一个进程只有一个会话；网页可能有多个标签页，
所以要限制总数、按最近使用淘汰，并在关闭时统一回收容器。
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any

from langchain_core.messages import BaseMessage

from ..agent import build_agent
from ..config import Settings
from ..session import Session

logger = logging.getLogger(__name__)


@dataclass
class WebSession:
    id: str
    session: Session
    agent: Any
    history: list[BaseMessage] = field(default_factory=list)
    lock: threading.Lock = field(default_factory=threading.Lock)
    last_active: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.last_active = time.time()


class SessionManager:
    def __init__(
        self,
        settings: Settings,
        agent_factory: Callable[[Session], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._max = settings.max_sessions
        self._agent_factory = agent_factory or build_agent
        self._sessions: dict[str, WebSession] = {}
        self._lock = threading.Lock()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def create(self) -> WebSession:
        with self._lock:
            self._evict_one_if_needed()
            started = time.perf_counter()
            session = Session.create(self._settings)
            web_session = WebSession(
                id=session.session_id,
                session=session,
                agent=self._agent_factory(session),
            )
            self._sessions[web_session.id] = web_session
            logger.info(
                "会话 %s 已就绪（容器启动 %.1fs，当前 %d/%d）",
                web_session.id,
                time.perf_counter() - started,
                len(self._sessions),
                self._max,
            )
            return web_session

    def get(self, session_id: str) -> WebSession:
        with self._lock:
            web_session = self._sessions.get(session_id)
        if web_session is None:
            raise KeyError(session_id)
        web_session.touch()
        return web_session

    def drop(self, session_id: str) -> bool:
        with self._lock:
            web_session = self._sessions.pop(session_id, None)
        if web_session is None:
            return False
        web_session.session.close()
        return True

    def close_all(self) -> None:
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for web_session in sessions:
            with suppress(Exception):  # 退出阶段尽力而为
                web_session.session.close()

    def _evict_one_if_needed(self) -> None:
        """超出上限时淘汰最久未用且当前空闲的会话（正在执行的绝不打断）。"""
        if len(self._sessions) < self._max:
            return
        for candidate in sorted(self._sessions.values(), key=lambda item: item.last_active):
            if not candidate.lock.acquire(blocking=False):
                continue
            try:
                self._sessions.pop(candidate.id, None)
                candidate.session.close()
                logger.info("会话 %s 因超出上限被淘汰（正在执行的不淘汰）", candidate.id)
                return
            finally:
                candidate.lock.release()
