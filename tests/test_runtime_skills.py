"""技能脚本进容器：拷贝、幂等、换租重放、单文件失败不致命。

换租重放是最容易被忽略的一条：池模式默认"一次性容器"，不在 attach 时重放，
run_skill_script 就会在第二次租借时凭空报"脚本不存在"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool
from sandbox_agent.sandbox.runtime import SandboxRuntime
from sandbox_agent.trace import Tracer
from tests.fakes import FakeContainerSession, FakePool, staged

SKILL_TEXT = """\
---
name: demo
description: 演示技能
---
# Demo
"""


def _make_skill(settings: Settings) -> Path:
    directory = settings.skills_dir / "demo"
    (directory / "scripts").mkdir(parents=True, exist_ok=True)
    (directory / "references").mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")
    (directory / "scripts" / "report.py").write_text("print('hi')\n", encoding="utf-8")
    (directory / "references" / "metrics.md").write_text("# 口径\n", encoding="utf-8")
    return directory


@pytest.fixture
def fake_pool() -> FakePool:
    return FakePool(capacity=1)


@pytest.fixture
def lease_pool(settings: Settings, fake_pool: FakePool):
    pool = LeasePool(settings.model_copy(update={"pool_size": 1, "pool_prewarm": 0}), pool=fake_pool)
    pool.start()
    yield pool
    pool.close()


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[FakeContainerSession]:
    sessions: list[FakeContainerSession] = []

    def fake_open(settings: Settings, container_id: str, *, reset: bool = True) -> FakeContainerSession:
        session = FakeContainerSession(container_id)
        session.reset = reset  # type: ignore[attr-defined]
        sessions.append(session)
        return session

    monkeypatch.setattr("sandbox_agent.sandbox.runtime.open_clean_session", fake_open)
    return sessions


@pytest.fixture
def runtime(settings: Settings, lease_pool, opened: list, tmp_path: Path):
    tracer = Tracer(tmp_path / "trace.jsonl", tmp_path.name)
    instance = SandboxRuntime(settings, tmp_path, tracer, pool=lease_pool)
    yield instance
    instance.close()
    tracer.close()


def test_attach_copies_skill_files(settings: Settings, runtime: SandboxRuntime, opened: list) -> None:
    _make_skill(settings)
    runtime.ensure_attached()

    remotes = [remote for _, remote in opened[0].copied]
    assert "/sandbox/skills/demo/scripts/report.py" in remotes
    assert "/sandbox/skills/demo/references/metrics.md" in remotes
    # SKILL.md 不进容器：正文由中间件从宿主读，容器里放一份只会被模型改坏
    assert "/sandbox/skills/demo/SKILL.md" not in remotes
    assert runtime.stats["skills"] == 2


def test_sync_is_idempotent(settings: Settings, runtime: SandboxRuntime, opened: list) -> None:
    _make_skill(settings)
    runtime.ensure_attached()
    assert runtime.sync_skills() == []  # 指纹没变，不重拷
    assert len(opened[0].copied) == 2


def test_skills_replayed_after_lease_rotation(settings: Settings, runtime: SandboxRuntime, opened: list) -> None:
    _make_skill(settings)
    source = settings.data_dir / "orders.csv"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("a,b\n1,2\n", encoding="utf-8")
    runtime.bind_upload_source({"orders.csv": staged("orders.csv", source)})

    runtime.ensure_attached()
    runtime.close()  # 归还（一次性模式下等于销毁）
    runtime.ensure_attached()  # 换了个新容器

    remotes = [remote for _, remote in opened[1].copied]
    assert "/sandbox/skills/demo/scripts/report.py" in remotes
    assert "/sandbox/data/orders.csv" in remotes


def test_skill_copy_failure_is_not_fatal(
    settings: Settings, runtime: SandboxRuntime, opened: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    _make_skill(settings)
    original = FakeContainerSession.copy_to_runtime

    def flaky(self: FakeContainerSession, source: str, remote: str) -> None:
        if remote.startswith("/sandbox/state/.transfer/"):
            raise OSError("disk full")
        original(self, source, remote)

    monkeypatch.setattr(FakeContainerSession, "copy_to_runtime", flaky)
    runtime.ensure_attached()  # 不该抛
    assert runtime.stats["running"] is True
    assert runtime.stats["skills"] == 0
