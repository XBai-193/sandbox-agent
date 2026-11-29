"""Prometheus 文本格式指标（ADR-030）。

不引 prometheus_client：这里只断言"能被抓取器解析"的格式（每行
``name{labels} value``、注释行以 # 开头）与关键指标族在场。
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.server.app import create_app
from tests.fakes import FakePool

# 抓取器只接受这种形态；label 值里不允许裸换行/引号（renderer 负责转义）
_SAMPLE_RE = re.compile(r'^[a-z_]+(\{[a-z_]+="[^"]*"\})? [-+0-9.eE]+$')


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=2)


def _app(settings: Settings, pool: LeasePool):
    return create_app(settings, agent_factory=lambda session: None, pool=pool)


def test_metrics_endpoint_renders_prometheus_text(settings: Settings, fake_pool: FakePool) -> None:
    pool = LeasePool(settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0}), pool=fake_pool)
    app = _app(settings, pool)
    with TestClient(app) as client:
        response = client.get("/api/metrics")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain; version=0.0.4")
    body = response.text
    assert body.endswith("\n")
    samples = [line for line in body.splitlines() if line and not line.startswith("#")]
    assert samples, "至少应输出一条样本"
    for line in samples:
        assert _SAMPLE_RE.match(line), line
    assert "sandbox_up 1" in body
    assert 'sandbox_pool_containers{state="total"} 0' in body
    assert 'sandbox_pool_containers{state="in_use"} 0' in body
    assert 'sandbox_pool_containers{state="idle"} 0' in body
    assert "sandbox_pool_acquire_total 0" in body
    assert "sandbox_sessions_active 0" in body


def test_metrics_reflects_leases_and_counters(settings: Settings, fake_pool: FakePool) -> None:
    pool = LeasePool(settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0}), pool=fake_pool)
    lease = pool.acquire("s1")
    app = _app(settings, pool)
    try:
        with TestClient(app) as client:
            body = client.get("/api/metrics").text
    finally:
        pool.release(lease)
    assert "sandbox_pool_acquire_total 1" in body
    assert "sandbox_pool_leases 1" in body
    assert 'sandbox_pool_containers{state="in_use"} 1' in body


def test_metrics_without_pool_reports_disabled(settings: Settings) -> None:
    disabled = settings.model_copy(update={"pool_enabled": False})
    with TestClient(create_app(disabled, agent_factory=lambda session: None)) as client:
        body = client.get("/api/metrics").text
    assert "sandbox_pool_enabled 0" in body
    assert "sandbox_pool_acquire_total 0" in body


def test_metrics_include_reconcile_counters(settings: Settings) -> None:
    """对账指标必须出现在抓取端点上（幽灵容器回收数，ADR-031）。

    这里直接构造 app 并把 ``application.state.reconcile_state`` 喂一轮假报告，
    等价于启动对账/周期对账已经跑过一轮。
    """
    from sandbox_agent.server.instances import CleanupReport, ReconcileState

    state = ReconcileState()
    state.record(
        CleanupReport(total=5, kept_live=2, removed_dead=2, removed_unlabeled=1, failed=0)
    )
    app = create_app(
        settings.model_copy(update={"pool_enabled": False}),
        agent_factory=lambda session: None,
        reconcile_state=state,
    )
    with TestClient(app) as client:
        body = client.get("/api/metrics").text
    assert "sandbox_reconcile_rounds_total 1" in body
    assert 'sandbox_ghosts_reclaimed_total{kind="dead_instance"} 2' in body
    assert 'sandbox_ghosts_reclaimed_total{kind="unlabeled"} 1' in body
    assert "sandbox_reconcile_failed_total 0" in body
    assert "sandbox_reconcile_last_removed 3" in body
