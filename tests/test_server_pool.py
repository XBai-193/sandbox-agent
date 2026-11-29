"""HTTP 层与池的协作：建会话不占容器、池满推 queued、health/detail 暴露池指标。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.server.app import create_app
from tests.fakes import FakePool


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=2)


def _parse_sse(lines) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name: str | None = None
    for line in lines:
        if not line or line.startswith(":"):
            continue
        if line.startswith("event:"):
            name = line.split(":", 1)[1].strip()
        elif line.startswith("data:") and name:
            events.append((name, json.loads(line.split(":", 1)[1].strip())))
    return events


def _app(settings: Settings, pool: LeasePool):
    return create_app(settings, agent_factory=lambda session: None, pool=pool)


def test_health_reports_pool(settings: Settings, fake_pool: FakePool) -> None:
    pool = LeasePool(settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0}), pool=fake_pool)
    app = _app(settings, pool)
    with TestClient(app) as client:
        payload = client.get("/api/health/detail").json()
        assert payload["pool"]["enabled"] is True
        assert payload["pool"]["max"] == 2
        assert payload["pool"]["in_use"] == 0
        assert payload["pool"]["waiting"] == 0


def test_create_session_does_not_hold_a_container(settings: Settings, fake_pool: FakePool) -> None:
    pool = LeasePool(settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0}), pool=fake_pool)
    app = _app(settings, pool)
    with TestClient(app) as client:
        created = client.post("/api/sessions")
        assert created.status_code == 200, created.text
        assert created.json()["queue_timeout_s"] == settings.pool_acquire_timeout_s
        assert client.get("/api/health/detail").json()["pool"]["in_use"] == 0
        assert fake_pool.busy == []


def test_pool_exhausted_emits_queued_then_error(settings: Settings, fake_pool: FakePool) -> None:
    """不需要真容器：容量 0 的假池必然排队并超时。"""
    exhausted = settings.model_copy(update={"pool_size": 1, "pool_prewarm": 0, "pool_acquire_timeout_s": 1})
    pool = LeasePool(exhausted, pool=fake_pool)
    fake_pool.capacity = 0
    app = _app(exhausted, pool)
    with TestClient(app) as client:
        sid = client.post("/api/sessions").json()["id"]
        with client.stream("POST", f"/api/sessions/{sid}/messages", json={"content": "算一下"}) as response:
            events = _parse_sse(response.iter_lines())

    names = [name for name, _ in events]
    assert "queued" in names, f"池满时应先告诉前端在排队：{names}"
    assert "error" in names
    assert names[-1] == "done"
    error = next(data for name, data in events if name == "error")
    assert "池已满" in error["message"] or "排队" in error["message"]
