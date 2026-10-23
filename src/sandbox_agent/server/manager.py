"""网页会话管理：一个会话 = 一份对话历史 + 一份文件清单 + 一个可选的容器租约。

池化后这里有两个关键变化：

1. **建会话不再碰 Docker**。``create()`` 只登记目录与历史，容器在首次提问/上传时
   才向池里租；因此建会话从 1.8s 降到毫秒级，50 个标签页也只需要 12 个容器。
2. **容量满不再踢人**。旧实现淘汰别人的会话（再提问就 404）；现在先归还空闲租约，
   仍然满则明确返回 429，在线用户不会被静默打断。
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
from ..sandbox.pool import LeasePool
from ..session import Session

logger = logging.getLogger(__name__)


class SessionCapacityError(RuntimeError):
    """注册会话数超过上限（会话不占容器，这个上限只为保护内存与文件句柄）。"""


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
        *,
        pool: LeasePool | None = None,
    ) -> None:
        self._settings = settings
        self._max = settings.max_sessions
        self._agent_factory = agent_factory or build_agent
        self._sessions: dict[str, WebSession] = {}
        self._lock = threading.Lock()
        self._pool = pool
        self._shutdown = threading.Event()
        self._reaper: threading.Thread | None = None
        if pool is not None:
            pool.set_pressure_hook(self.release_oldest_lease)
            self._reaper = threading.Thread(target=self._reap_loop, name="session-reaper", daemon=True)
            self._reaper.start()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._sessions)

    def pool_stats(self) -> dict[str, Any]:
        if self._pool is None:
            return {"enabled": False}
        return self._pool.stats()

    # ------------------------------------------------------------------ 生命周期
    def create(self) -> WebSession:
        """只登记会话，不建容器。"""
        if self.count >= self._max:
            self.release_idle_leases(force=True)
        with self._lock:
            if len(self._sessions) >= self._max:
                raise SessionCapacityError(
                    f"会话数已达上限 {self._max}，请关闭不用的标签页后再试"
                )
            started = time.perf_counter()
            session = Session.create(self._settings, pool=self._pool)
            web_session = WebSession(
                id=session.session_id,
                session=session,
                agent=self._agent_factory(session),
            )
            self._sessions[web_session.id] = web_session
        logger.info(
            "会话 %s 已登记（%.3fs，容器将在首次提问/上传时租借，当前 %d/%d）",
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
        with suppress(Exception):  # 关闭阶段尽力而为
            web_session.session.close()
        return True

    def close_all(self) -> None:
        self._shutdown.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        for web_session in sessions:
            with suppress(Exception):  # 退出阶段尽力而为
                web_session.session.close()

    # ------------------------------------------------------------------ 租约回收
    def release_oldest_lease(self) -> bool:
        """池满压力回调：把最久未用且当前空闲的会话容器还回池。"""
        with self._lock:
            candidates = sorted(self._sessions.values(), key=lambda item: item.last_active)
        for web_session in candidates:
            if not web_session.lock.acquire(blocking=False):
                continue  # 正在执行：绝不打断
            try:
                if web_session.session.runtime.attached:
                    web_session.session.release()
                    logger.info("池压力回收：会话 %s 的容器已归还", web_session.id)
                    return True
            except Exception:  # noqa: BLE001 - 单个失败不影响其他会话
                logger.warning("归还会话 %s 的容器失败", web_session.id, exc_info=True)
            finally:
                web_session.lock.release()
        return False

    def release_idle_leases(self, *, ttl_s: float | None = None, force: bool = False) -> int:
        """空闲超过 ttl（force 忽略 ttl）的会话归还容器，会话本身保留。"""
        ttl = self._settings.lease_idle_ttl_s if ttl_s is None else ttl_s
        now = time.time()
        with self._lock:
            targets = [
                item
                for item in self._sessions.values()
                if force or now - item.last_active >= ttl
            ]
        released = 0
        for web_session in sorted(targets, key=lambda item: item.last_active):
            if not web_session.lock.acquire(blocking=False):
                continue
            try:
                if web_session.session.runtime.attached:
                    web_session.session.release()
                    released += 1
            except Exception:  # noqa: BLE001
                logger.warning("归还会话 %s 的容器失败", web_session.id, exc_info=True)
            finally:
                web_session.lock.release()
        if released:
            logger.info("空闲回收：%d 个容器已归还池", released)
        return released

    def _reap_loop(self) -> None:
        interval = max(15.0, self._settings.lease_idle_ttl_s / 4)
        while not self._shutdown.wait(interval):
            with suppress(Exception):
                self.release_idle_leases()
