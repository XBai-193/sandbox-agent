"""真实容器上的池化集成测试：复用同一容器时不留任何上一个会话的痕迹。"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool, LeaseTimeout
from sandbox_agent.session import Session

pytestmark = pytest.mark.sandbox


@pytest.fixture(scope="module")
def docker_ready() -> None:
    docker = pytest.importorskip("docker")
    try:
        docker.from_env().ping()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Docker 不可用：{exc}")


@pytest.fixture
def pool_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={
            "pool_size": 1,
            "pool_prewarm": 0,
            "pool_acquire_timeout_s": 5,
            "pool_reuse_containers": True,
        }
    )


def test_default_mode_hands_out_a_fresh_container(
    settings: Settings, docker_ready: None
) -> None:
    """默认一次性使用：上一个会话写在可写层任何位置的数据，下一个会话都看不到。"""
    single_use = settings.model_copy(
        update={"pool_size": 1, "pool_prewarm": 0, "pool_acquire_timeout_s": 5}
    )
    assert single_use.pool_reuse_containers is False
    pool = LeasePool(single_use)
    pool.start()
    first = Session.create(single_use, pool=pool)
    try:
        first.ensure_runtime()
        old_container = first.runtime.stats["lease"]["container"]
        first.runtime.execute(
            "for path in ('/tmp/leak.txt', '/sandbox/state/leak.txt', "
            "'/sandbox/.sandbox-venv/leak.txt', '/sandbox/work/leak.txt'):\n"
            "    open(path, 'w').write('secret')\n"
            "print('written')"
        )
        first.close()  # 归还即销毁

        second = Session.create(single_use, pool=pool)
        try:
            second.ensure_runtime()
            assert second.runtime.stats["lease"]["container"] != old_container
            check = second.runtime.execute(
                "import os\n"
                "paths = ['/tmp/leak.txt', '/sandbox/state/leak.txt', "
                "'/sandbox/.sandbox-venv/leak.txt', '/sandbox/work/leak.txt']\n"
                "print([p for p in paths if os.path.exists(p)])"
            )
            assert check.stdout.strip() == "[]", check.stdout
        finally:
            second.close()
    finally:
        pool.close()


def test_reused_container_starts_from_clean_kernel(
    pool_settings: Settings, docker_ready: None
) -> None:
    pool = LeasePool(pool_settings)
    pool.start()
    first_session = Session.create(pool_settings, pool=pool)
    try:
        first_session.ensure_runtime()
        container = first_session.runtime.stats["lease"]["container"]
        result = first_session.runtime.execute(
            "leak = 42\n"
            "open('/sandbox/out/junk.txt', 'w').write('x')\n"
            "print('first done')"
        )
        assert result.exit_code == 0, result.stderr
        first_session.close()

        second = Session.create(pool_settings, pool=pool)
        try:
            second.ensure_runtime()
            # 池只有 1 个容器，必然复用同一个
            assert second.runtime.stats["lease"]["container"] == container
            check = second.runtime.execute(
                "import os\n"
                "print('leak' in globals())\n"
                "print(sorted(os.listdir('/sandbox/out')))\n"
                "print(sorted(os.listdir('/sandbox/data')))"
            )
            lines = check.stdout.strip().splitlines()
            assert lines[0] == "False", f"变量泄漏到下一个租约：{lines}"
            assert lines[1] == "[]", f"产物目录未清空：{lines}"
            assert lines[2] == "[]", f"数据目录未清空：{lines}"
        finally:
            second.close()
    finally:
        pool.close()


def test_pool_size_one_queues_and_times_out(
    pool_settings: Settings, docker_ready: None
) -> None:
    pool = LeasePool(pool_settings)
    pool.start()
    holder = Session.create(pool_settings, pool=pool)
    waiter = Session.create(pool_settings, pool=pool)
    try:
        holder.ensure_runtime()
        with pytest.raises(LeaseTimeout):
            waiter.ensure_runtime(timeout_s=0.5)

        holder.close()  # 归还容器
        assert waiter.ensure_runtime(timeout_s=10) is True
    finally:
        waiter.close()
        holder.close()
        pool.close()


def test_uploads_are_replayed_on_new_lease(
    pool_settings: Settings, docker_ready: None, tmp_path: Path
) -> None:
    pool = LeasePool(pool_settings)
    pool.start()
    source = tmp_path / "orders.csv"
    source.write_text("区域,销售额\n华东,300\n", encoding="utf-8")

    session = Session.create(pool_settings, pool=pool)
    try:
        session.upload(source)
        session.release()  # 归还后变量与容器都没了，只剩宿主文件

        assert session.ensure_runtime() is True
        result = session.runtime.execute("import pandas as pd\nprint(pd.read_csv('/sandbox/data/orders.csv').shape)")
        assert result.exit_code == 0, result.stderr
        assert "(1, 2)" in result.stdout
    finally:
        session.close()
        pool.close()
