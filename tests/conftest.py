from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspace",
        model="openai:test-model",
        model_api_key="sk-test",
    )
