"""每用户配额：会话数与同时轮次（ADR-029）。

不依赖 Docker：会话只登记目录，轮次计数是纯内存。登录关闭时 owner 为 None，
两条配额都不生效——单用户模式保持原来的全局上限语义。
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.server.manager import SessionCapacityError, SessionManager


@pytest.fixture
def scoped_settings(settings: Settings) -> Settings:
    return settings.model_copy(update={"max_sessions_per_user": 2, "max_turns_per_user": 2})


@pytest.fixture
def manager(scoped_settings: Settings) -> Iterator[SessionManager]:
    instance = SessionManager(scoped_settings, agent_factory=lambda session: None)
    assert instance._max_per_user == 2
    yield instance
    instance.close_all()


def test_per_user_session_cap(manager: SessionManager) -> None:
    manager.create(owner="alice")
    manager.create(owner="alice")
    with pytest.raises(SessionCapacityError) as excinfo:
        manager.create(owner="alice")
    assert "同一账号的会话数已达上限 2" in str(excinfo.value)
    # 别人不受影响
    manager.create(owner="bob")
    assert manager.count == 3


def test_ownerless_sessions_not_limited(manager: SessionManager) -> None:
    for _ in range(4):
        manager.create()
    assert manager.count == 4


def test_global_cap_still_wins(settings: Settings) -> None:
    limited = settings.model_copy(
        update={"max_sessions": 1, "max_sessions_per_user": 5, "max_turns_per_user": 2}
    )
    manager = SessionManager(limited, agent_factory=lambda session: None)
    try:
        manager.create(owner="alice")
        with pytest.raises(SessionCapacityError) as excinfo:
            manager.create(owner="alice")
        assert "会话数已达上限 1" in str(excinfo.value)
    finally:
        manager.close_all()


def test_turn_quota(manager: SessionManager) -> None:
    assert manager.try_begin_turn("alice") is True
    assert manager.try_begin_turn("alice") is True
    assert manager.try_begin_turn("alice") is False
    assert manager.running_turns("alice") == 2
    manager.end_turn("alice")
    assert manager.try_begin_turn("alice") is True
    manager.end_turn("alice")
    manager.end_turn("alice")
    assert manager.running_turns("alice") == 0
    # end_turn 幂等：多调一次不会把计数打负
    manager.end_turn("alice")
    assert manager.running_turns("alice") == 0


def test_turn_quota_isolated_per_user(manager: SessionManager) -> None:
    assert manager.try_begin_turn("alice") is True
    assert manager.try_begin_turn("alice") is True
    assert manager.try_begin_turn("bob") is True
    assert manager.running_turns() == 3


def test_ownerless_turns_always_allowed(manager: SessionManager) -> None:
    for _ in range(10):
        assert manager.try_begin_turn(None) is True
    # owner 为空不计数，end_turn 也不该出错
    manager.end_turn(None)
    assert manager.running_turns() == 0


def test_close_all_clears_turns(manager: SessionManager) -> None:
    assert manager.try_begin_turn("alice") is True
    manager.close_all()
    assert manager.running_turns() == 0
