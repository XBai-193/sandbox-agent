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
from ..audit import audit_event
from ..config import Settings
from ..paths import session_dir_for
from ..sandbox.pool import LeasePool
from ..session import Session, new_session_id
from . import store
from .history import HistoryStore, Transcript, make_history_store

logger = logging.getLogger(__name__)


class SessionCapacityError(RuntimeError):
    """注册会话数超过上限（会话不占容器，这个上限只为保护内存与文件句柄）。"""


@dataclass
class WebSession:
    id: str
    session: Session
    agent: Any
    # 创建者用户名；None = 登录未启用或启用前创建的老会话（ADR-024）
    owner: str | None = None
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
        store_: HistoryStore | None = None,
        checkpointer: Any | None = None,
        tracer_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._settings = settings
        self._max = settings.max_sessions
        self._max_per_user = settings.max_sessions_per_user
        self._max_turns_per_user = settings.max_turns_per_user
        self._store = store_ or make_history_store(settings)
        self._checkpointer = checkpointer
        self._tracer_factory = tracer_factory
        # 上下文由 checkpointer 提供：默认工厂要把它注进去，否则每个会话各有一份新历史
        self._agent_factory = agent_factory or (
            lambda session: build_agent(session, checkpointer=checkpointer)
        )
        self._sessions: dict[str, WebSession] = {}
        # 每用户同时进行的轮次数（只对登录模式有意义；owner 为空时不计）
        self._turns: dict[str, int] = {}
        self._turns_lock = threading.Lock()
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

    def pool_metrics(self) -> dict[str, Any]:
        """池的累计计数器（ADR-030）；没有池/假池不支持时返回空 dict。"""
        if self._pool is None:
            return {}
        metrics = getattr(self._pool, "metrics", None)
        if metrics is None:
            return {}
        return metrics()

    # ------------------------------------------------------------------ 生命周期
    def _make_tracer(self, session_id: str, owner: str | None = None) -> Any:
        if self._tracer_factory is None:
            return None
        # 轨迹要与会话目录同桶（ADR-032）：目录由 paths 统一解析，旧平铺也能找回
        directory = session_dir_for(self._settings, session_id, owner)
        return self._tracer_factory(session_id, directory)

    def create(self, owner: str | None = None) -> WebSession:
        """只登记会话，不建容器。

        存储与建 Session 都在**全局锁外**完成：PG 慢或超时不该把注册表锁住，
        否则一次网络抖动会让所有会话的列表/删除一起卡住。
        """
        if self.count >= self._max:
            self.release_idle_leases(force=True)
        session_id = new_session_id()
        # 先有会话行，轨迹事件的外键才成立（PG 后端）；文件后端只是建目录 + 记归属
        self._store.create_session(session_id, owner)
        started = time.perf_counter()
        session = Session.create(
            self._settings,
            session_id,
            pool=self._pool,
            owner=owner,
            tracer=self._make_tracer(session_id, owner),
        )
        web_session = WebSession(
            id=session.session_id,
            session=session,
            agent=self._agent_factory(session),
            owner=owner,
        )
        with self._lock:
            if len(self._sessions) >= self._max:
                session.close()
                raise SessionCapacityError(
                    f"会话数已达上限 {self._max}，请关闭不用的标签页后再试"
                )
            if owner is not None:
                owned = sum(1 for item in self._sessions.values() if item.owner == owner)
                if owned >= self._max_per_user:
                    session.close()
                    raise SessionCapacityError(
                        f"同一账号的会话数已达上限 {self._max_per_user}，"
                        f"请先关闭不用的标签页（单账号配额）"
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

    def owner_of(self, session_id: str) -> str | None:
        """会话归属：先看内存（刚建的会话可能还没落盘），再看存储；找不到返回 None。

        返回 None 有两种含义——"会话不存在"与"无主老会话"；调用方按"放行后由
        各端点自己的 404 兜底"处理，与 ADR-024 的语义一致。
        """
        with self._lock:
            web_session = self._sessions.get(session_id)
        if web_session is not None:
            return web_session.owner
        row = self._store.get_session(session_id)
        return row.owner if row is not None else None

    # ------------------------------------------------------------------ 历史会话
    def list_sessions(self, owner: str | None = None) -> list[dict[str, Any]]:
        """落盘会话 + 内存中的实时状态：重启后列表还在，正开着的会标 live。

        ``owner`` 为 None 时不过滤（登录未启用）；否则只列自己的与无主老会话。
        """
        with self._lock:
            live = set(self._sessions)
        return self._store.list_sessions(live, owner)

    def transcript(self, session_id: str) -> Transcript | None:
        return self._store.transcript(session_id)

    def open_existing(self, session_id: str) -> WebSession:
        """打开一个落盘会话：已在内存就直接用，否则按存储重建。"""
        with self._lock:
            existing = self._sessions.get(session_id)
        if existing is not None:
            existing.touch()
            return existing

        row = self._store.get_session(session_id)
        if row is None:
            raise KeyError(session_id)

        if self.count >= self._max:
            self.release_idle_leases(force=True)
        with self._lock:
            if session_id in self._sessions:
                return self._sessions[session_id]
            if len(self._sessions) >= self._max:
                raise SessionCapacityError(f"会话数已达上限 {self._max}，请先关掉不用的会话")
            session = Session.create(
                self._settings,
                session_id,
                pool=self._pool,
                owner=row.owner,
                turn_seq=row.turn_seq,
                files=row.uploads,
                tracer=self._make_tracer(session_id, row.owner),
            )
            # 老会话的上下文在首次对话时才播种进 thread：零额外写，
            # 也避免在没有 agent 的情况下 update_state 撞上 as_node 歧义（ADR-023）
            session.seed_messages_fn = (
                lambda sid=session_id: self._store.load_window(sid, self._settings.history_turns)
            )
            web_session = WebSession(
                id=session_id,
                session=session,
                agent=self._agent_factory(session),
                owner=row.owner,
            )
            self._sessions[session_id] = web_session
        logger.info(
            "会话 %s 已从存储恢复（%d 轮 / %d 个文件）",
            session_id,
            web_session.session.turn_seq,
            len(web_session.session.uploads),
        )
        audit_event(
            "session.opened",
            session_id=session_id,
            owner=row.owner,
            turns=web_session.session.turn_seq,
            uploads=len(web_session.session.uploads),
        )
        return web_session

    def persist(
        self,
        web_session: WebSession,
        *,
        new_messages: list[BaseMessage] | None = None,
        display: str | None = None,
    ) -> None:
        """把本轮新增消息与元信息写回存储。失败只告警：不能因为落盘坏了就让这轮回答丢掉。

        ``display`` 是回填过占位符的展示版正文（实时回答用的就是它）：挂到消息元信息上，
        回看时优先用它，模型重读历史时仍是原文。见 ``store.with_display``。
        """
        session = web_session.session
        try:
            previous = self._store.get_session(session.session_id)
            fresh = store.with_display(list(new_messages or []), display)
            title = (previous.title if previous else "") or store.title_from_history(fresh)
            self._store.persist(
                session.session_id,
                # 标题只在第一次提问时定下来，之后不再变（历史被裁剪也不会丢）
                title=title or None,
                turn_seq=session.turn_seq,
                uploads=store.file_entries(session.uploads),
                new_messages=fresh,
            )
        except Exception:  # noqa: BLE001 - 落盘是附属动作
            logger.warning("会话 %s 状态落盘失败", session.session_id, exc_info=True)

    def drop(self, session_id: str) -> bool:
        with self._lock:
            web_session = self._sessions.pop(session_id, None)
        if web_session is None:
            return False
        with suppress(Exception):  # 关闭阶段尽力而为
            web_session.session.close()
        return True

    def delete(self, session_id: str) -> tuple[bool, list[tuple[str, str]]]:
        """删会话：存储 → thread → 内存。返回 ``(是否真实存在过, 文件清单)``。

        顺序是先删存储再摘内存：反过来的话，存储删失败会留下"列表里有、点开 404"的幽灵。
        产物目录与共享副本由调用方处理（前者是垃圾，后者可能还在被别的会话引用）。
        """
        row = self._store.get_session(session_id)
        dropped = self.drop(session_id)
        existed = row is not None or dropped
        files: list[tuple[str, str]] = []
        if row is not None:
            files = self._store.delete_session(session_id)
        deleter = getattr(self._checkpointer, "delete_thread", None)
        if deleter is not None:
            with suppress(Exception):
                deleter(session_id)
        return existed, files

    def close_all(self) -> None:
        self._shutdown.set()
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        with self._turns_lock:
            self._turns.clear()
        for web_session in sessions:
            with suppress(Exception):  # 退出阶段尽力而为
                web_session.session.close()
        with suppress(Exception):  # 存储关闭放在会话都关掉之后（见 ADR-023 的关闭顺序）
            self._store.close()

    # ------------------------------------------------------------------ 轮次配额
    def try_begin_turn(self, owner: str | None) -> bool:
        """登记一次进行中的轮次；超每用户上限返回 False（调用方回 429）。

        ``owner`` 为空表示登录关闭的单用户模式，不计配额。
        """
        if owner is None:
            return True
        with self._turns_lock:
            current = self._turns.get(owner, 0)
            if current >= self._max_turns_per_user:
                return False
            self._turns[owner] = current + 1
            return True

    def end_turn(self, owner: str | None) -> None:
        if owner is None:
            return
        with self._turns_lock:
            current = self._turns.get(owner, 0)
            if current <= 1:
                self._turns.pop(owner, None)
            else:
                self._turns[owner] = current - 1

    def running_turns(self, owner: str | None = None) -> int:
        with self._turns_lock:
            if owner is None:
                return sum(self._turns.values())
            return self._turns.get(owner, 0)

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
