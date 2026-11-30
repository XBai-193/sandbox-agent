"""多 worker 部署（ADR-035）：容量按进程均分、实例生命周期挂在 app 上。

真实 uvicorn 多进程不在单测里起（要 Docker + 端口），这里覆盖三件事：
- `LeasePool` 按 `workers` 拆分 `pool_size`，总容量不随进程数翻倍；
- `/api/health/detail`、`/api/metrics` 把 worker 数暴露出来，便于核对部署形态；
- `create_app(..., shutdown_hooks=...)` 在 lifespan 退出时执行注销心跳等钩子。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.server.app import create_app
from sandbox_agent.server.instances import InstanceRegistry
from tests.fakes import FakePool


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=4)


def _app(settings: Settings, pool: LeasePool, **kwargs: Any) -> Any:
    return create_app(settings, agent_factory=lambda session: None, pool=pool, **kwargs)


def test_health_detail_reports_worker_count(settings: Settings, fake_pool: FakePool) -> None:
    tuned = settings.model_copy(update={"workers": 3, "pool_size": 12, "pool_prewarm": 0})
    pool = LeasePool(tuned, pool=fake_pool)
    with TestClient(_app(tuned, pool)) as client:
        payload = client.get("/api/health/detail").json()
    assert payload["workers"] == 3
    assert payload["pool"]["workers"] == 3
    assert payload["pool"]["configured_max"] == 12
    assert payload["pool"]["max"] == 4  # ceil(12 / 3)


def test_metrics_exposes_worker_gauge(settings: Settings, fake_pool: FakePool) -> None:
    tuned = settings.model_copy(update={"workers": 2, "pool_size": 4, "pool_prewarm": 0})
    pool = LeasePool(tuned, pool=fake_pool)
    with TestClient(_app(tuned, pool)) as client:
        body = client.get("/api/metrics").text
    assert "sandbox_workers 2" in body


def test_shutdown_hooks_run_when_app_stops(settings: Settings, fake_pool: FakePool) -> None:
    calls: list[str] = []
    tuned = settings.model_copy(update={"pool_size": 2, "pool_prewarm": 0})
    pool = LeasePool(tuned, pool=fake_pool)
    app = _app(tuned, pool, shutdown_hooks=[lambda: calls.append("hook")])
    with TestClient(app):
        assert calls == [], "启动阶段不该执行关停钩子"
    assert calls == ["hook"]


def test_shutdown_hook_unregisters_instance_heartbeat(
    settings: Settings, fake_pool: FakePool, tmp_path: Path
) -> None:
    """关停钩子真的把心跳文件删掉：多 worker 收尾时不留幽灵实例（ADR-035）。"""
    workspace = tmp_path / "workspace"
    registry = InstanceRegistry(workspace, port=9999)
    registry.register()
    record = registry.record_path
    assert record.exists()

    tuned = settings.model_copy(
        update={"workspace_dir": workspace, "pool_size": 2, "pool_prewarm": 0}
    )
    pool = LeasePool(tuned, pool=fake_pool)
    app = _app(tuned, pool, shutdown_hooks=[registry.unregister])
    with TestClient(app):
        assert record.exists()
    assert not record.exists()
