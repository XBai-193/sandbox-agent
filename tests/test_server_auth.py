"""Web 登录的 HTTP 契约：门禁、注册/登录/登出、会话归属隔离（ADR-024）。

不依赖 Docker：创建会话只登记目录；唯一的"跑一轮"用例把 session.runtime 换成
已附着的假体，验证 middleware 包着 SSE 也不破坏流式（脚本模型直接答，不碰容器）。
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

from sandbox_agent.agent import build_agent
from sandbox_agent.config import Settings
from sandbox_agent.paths import find_session_dir
from sandbox_agent.server import store
from sandbox_agent.server.app import create_app
from tests.scripted_model import ScriptedChatModel


@pytest.fixture
def auth_settings(settings: Settings) -> Settings:
    """在 conftest 的隔离 settings 上打开登录；其余配置保持不变。"""
    return settings.model_copy(update={"auth_enabled": True})


@pytest.fixture
def client(auth_settings: Settings) -> TestClient:
    return TestClient(create_app(auth_settings))


def _signup(client: TestClient, username: str = "alice", password: str = "password123") -> None:
    registered = client.post(
        "/api/auth/register", json={"username": username, "password": password}
    )
    assert registered.status_code == 200, registered.text
    logged_in = client.post("/api/auth/login", json={"username": username, "password": password})
    assert logged_in.status_code == 200, logged_in.text


def _fabricate(workspace: Path, session_id: str, owner: str | None, title: str = "标题") -> None:
    """直接写一份落盘会话：绕开 HTTP，精确控制归属。"""
    store.write_state(
        workspace / session_id,
        title=title,
        turns=1,
        turn_seq=1,
        files=[],
        messages=messages_to_dict([HumanMessage(content="问题"), AIMessage(content="回答")]),
        owner=owner,
    )


# --------------------------------------------------------------------------- 门禁
def test_auth_disabled_by_default_changes_nothing(settings: Settings) -> None:
    """默认（auth_enabled=False）：不需要登录，注册入口返回明确错误。"""
    client = TestClient(create_app(settings))
    assert client.get("/api/auth/me").json() == {
        "enabled": False,
        "username": None,
        "register_open": False,
    }
    assert client.get("/api/sessions").status_code == 200
    assert (
        client.post("/api/auth/register", json={"username": "a1", "password": "password123"}).status_code
        == 400
    )


def test_public_paths_need_no_cookie(client: TestClient) -> None:
    assert client.get("/api/health").status_code == 200
    payload = client.get("/api/auth/me").json()
    assert payload["enabled"] is True
    assert payload["username"] is None


def test_protected_paths_return_401(client: TestClient) -> None:
    assert client.get("/api/sessions").status_code == 401
    assert client.post("/api/sessions").status_code == 401
    assert client.delete("/api/sessions/20261030-090000-aaaa").status_code == 401
    assert client.get("/api/sessions/20261030-090000-aaaa/files").status_code == 401
    # docs/openapi 不在白名单里：登录后才可见
    assert client.get("/api/docs").status_code == 401


# --------------------------------------------------------------------------- 注册 / 登录
def test_register_login_logout_flow(client: TestClient) -> None:
    registered = client.post(
        "/api/auth/register", json={"username": "alice", "password": "password123"}
    )
    assert registered.status_code == 200
    # 重名不能覆盖别人的密码
    duplicate = client.post(
        "/api/auth/register", json={"username": "alice", "password": "hijack123"}
    )
    assert duplicate.status_code == 409

    # 未登录时 me 仍是匿名
    assert client.get("/api/auth/me").json()["username"] is None
    # 登录态只认 cookie，注册本身不给登录态
    assert client.get("/api/sessions").status_code == 401

    wrong = client.post("/api/auth/login", json={"username": "alice", "password": "wrong-pass"})
    assert wrong.status_code == 401
    # 不存在的用户名与错密码同一句文案（不泄露名字是否存在）
    missing = client.post("/api/auth/login", json={"username": "nobody", "password": "password123"})
    assert missing.status_code == 401
    assert missing.json()["detail"] == wrong.json()["detail"]

    logged_in = client.post(
        "/api/auth/login", json={"username": "alice", "password": "password123"}
    )
    assert logged_in.status_code == 200
    cookie = logged_in.headers["set-cookie"]
    assert "HttpOnly" in cookie
    assert "samesite=lax" in cookie.lower()

    assert client.get("/api/auth/me").json()["username"] == "alice"
    assert client.get("/api/sessions").status_code == 200

    assert client.post("/api/auth/logout").status_code == 200
    assert client.get("/api/sessions").status_code == 401


def test_register_validation(client: TestClient) -> None:
    assert (
        client.post("/api/auth/register", json={"username": "alice", "password": "short"}).status_code
        == 422
    )
    assert (
        client.post("/api/auth/register", json={"username": "中文名", "password": "password123"}).status_code
        == 422
    )
    assert (
        client.post("/api/auth/register", json={"username": "a", "password": "password123"}).status_code
        == 422
    )


def test_registration_can_be_closed(settings: Settings) -> None:
    closed = settings.model_copy(update={"auth_enabled": True, "auth_allow_registration": False})
    client = TestClient(create_app(closed))
    assert (
        client.post("/api/auth/register", json={"username": "alice", "password": "password123"}).status_code
        == 403
    )
    assert client.get("/api/auth/me").json()["register_open"] is False


# --------------------------------------------------------------------------- 会话隔离
def test_sessions_are_isolated_per_user(auth_settings: Settings) -> None:
    workspace = auth_settings.workspace_dir
    _fabricate(workspace, "20261030-090000-aaaa", owner="alice")
    _fabricate(workspace, "20261030-090000-bbbb", owner="bob")
    _fabricate(workspace, "20261030-090000-cccc", owner=None)  # 启用登录前的老会话

    alice = TestClient(create_app(auth_settings))
    _signup(alice, "alice")
    alice_ids = {item["id"] for item in alice.get("/api/sessions").json()["sessions"]}
    assert alice_ids == {"20261030-090000-aaaa", "20261030-090000-cccc"}

    bob = TestClient(create_app(auth_settings))
    _signup(bob, "bob")
    bob_ids = {item["id"] for item in bob.get("/api/sessions").json()["sessions"]}
    assert bob_ids == {"20261030-090000-bbbb", "20261030-090000-cccc"}

    # 别人的会话一律 404（不泄露存在性），且删不掉
    sid = "20261030-090000-aaaa"
    assert bob.get(f"/api/sessions/{sid}/transcript").status_code == 404
    assert bob.get(f"/api/sessions/{sid}/files").status_code == 404
    assert bob.post(f"/api/sessions/{sid}/open").status_code == 404
    assert bob.delete(f"/api/sessions/{sid}").status_code == 404
    assert alice.get(f"/api/sessions/{sid}/transcript").status_code == 200

    # 无主老会话双方都能看（ADR-024 的迁移语义）
    legacy = "20261030-090000-cccc"
    assert alice.get(f"/api/sessions/{legacy}/transcript").status_code == 200
    assert bob.get(f"/api/sessions/{legacy}/transcript").status_code == 200


def test_created_session_records_owner(client: TestClient, auth_settings: Settings) -> None:
    _signup(client, "alice")
    created = client.post("/api/sessions")
    assert created.status_code == 200, created.text
    session_id = created.json()["id"]
    directory = find_session_dir(auth_settings.workspace_dir, session_id)
    assert directory is not None, "新会话应落在用户桶里"
    state = store.read_state(directory)
    assert state is not None
    assert state["owner"] == "alice"


# --------------------------------------------------------------------------- SSE
def _parse_sse(lines: Any) -> list[tuple[str, dict[str, Any]]]:
    events: list[tuple[str, dict[str, Any]]] = []
    name: str | None = None
    for line in lines:
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and name:
            events.append((name, json.loads(line.split(":", 1)[1].strip())))
    return events


def test_sse_stream_still_works_behind_middleware(auth_settings: Settings) -> None:
    """middleware 包着 StreamingResponse：登录后必须照常流式，不能退化成 401。"""

    def offline_factory(session: Any) -> Any:
        # 已附着的假 runtime：execute_turn 的 ensure_runtime 直接短路，不租容器
        session.runtime = SimpleNamespace(
            attached=True,
            stats={"executions": 0},
            on_artifact=None,
            sync_uploads=lambda _uploads: None,
            close=lambda: None,
        )
        return build_agent(
            session, model=ScriptedChatModel(responses=[AIMessage(content="直接回答")])
        )

    client = TestClient(create_app(auth_settings, agent_factory=offline_factory))
    _signup(client, "alice")

    session_id = client.post("/api/sessions").json()["id"]
    with client.stream(
        "POST", f"/api/sessions/{session_id}/messages", json={"content": "你好"}
    ) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse(response.iter_lines())

    names = [name for name, _ in events]
    assert "message" in names
    assert names[-1] == "done"
    final = next(data for name, data in events if name == "message")
    assert final["content"] == "直接回答"


# --------------------------------------------------------------------------- health 分层 / 登录退避（ADR-029）
def test_health_detail_requires_login(settings: Settings) -> None:
    marked = settings.model_copy(update={"auth_enabled": True})
    client = TestClient(create_app(marked))
    # 探针端点始终公开；细节未登录不可见
    assert client.get("/api/health").status_code == 200
    assert client.get("/api/health/detail").status_code == 401

    _signup(client)
    payload = client.get("/api/health/detail").json()
    assert payload["status"] == "ok"
    assert payload["max_sessions_per_user"] == marked.max_sessions_per_user
    assert payload["running_turns"] == 0


def test_login_backoff_after_repeated_failures(settings: Settings) -> None:
    throttled = settings.model_copy(
        update={"auth_enabled": True, "login_max_failures": 3, "login_window_s": 60}
    )
    client = TestClient(create_app(throttled))
    registered = client.post(
        "/api/auth/register", json={"username": "alice", "password": "password123"}
    )
    assert registered.status_code == 200

    for _ in range(3):
        failed = client.post(
            "/api/auth/login", json={"username": "alice", "password": "wrong-pass"}
        )
        assert failed.status_code == 401

    blocked = client.post(
        "/api/auth/login", json={"username": "alice", "password": "password123"}
    )
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1
    assert "登录失败次数过多" in blocked.json()["detail"]

    # 退避键是 用户名+客户端IP，别的账号不会被连坐
    other = client.post(
        "/api/auth/login", json={"username": "bob", "password": "password123"}
    )
    assert other.status_code == 401


# --------------------------------------------------------------------------- 指标鉴权（ADR-030）
def test_metrics_requires_login(settings: Settings) -> None:
    """指标暴露部署细节，和 health/detail 同级：登录开启时未登录不可见。"""
    marked = settings.model_copy(update={"auth_enabled": True, "pool_enabled": False})
    client = TestClient(create_app(marked))
    assert client.get("/api/metrics").status_code == 401

    _signup(client)
    response = client.get("/api/metrics")
    assert response.status_code == 200
    assert response.text.startswith("# HELP sandbox_up ")
    assert "sandbox_pool_enabled 0" in response.text
