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
        # 存储后端同样必须隔离：仓库根的 .env 一旦打开 PG，接口用例就会悄悄连真实库
        # （表现为列表为空 / 打开会话 404，而本地明明是好的）。和 skills_dir 是同一类坑
        pg_enabled=False,
        pg_dsn=None,
        trace_backend="file",
        # 登录同理：.env 一旦开了 SANDBOX_AGENT_AUTH_ENABLED，全部接口用例会集体 401。
        # 需要登录的用例在自己的 fixture 里显式打开（tests/test_server_auth.py）
        auth_enabled=False,
        model="openai:test-model",
        model_api_key="sk-test",
        # 测试用小池：不预热、容量 2，避免每个用例都拉起 12 个容器
        pool_size=2,
        pool_prewarm=0,
        pool_acquire_timeout_s=5,
    )
