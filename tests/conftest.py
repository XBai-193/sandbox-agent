from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspace",
        # 技能目录必须隔离：否则单测会读到仓库里真实的 skills/，结果随仓库内容漂移
        skills_dir=tmp_path / "skills",
        model="openai:test-model",
        model_api_key="sk-test",
        # 测试用小池：不预热、容量 2，避免每个用例都拉起 12 个容器
        pool_size=2,
        pool_prewarm=0,
        pool_acquire_timeout_s=5,
    )
