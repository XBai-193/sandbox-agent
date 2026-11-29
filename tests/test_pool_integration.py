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


def test_container_has_cpu_swap_and_tmpfs_limits(
    settings: Settings, docker_ready: None
) -> None:
    """真实容器上核对 CPU / swap / 磁盘三维，以及容量是否真的生效。

    单测只能断言「我们传了什么」，这里断言 Docker 收下并落地了什么：
    ``HostConfig`` 里的 ``NanoCpus`` / ``MemorySwap`` / ``Ulimits`` / ``Tmpfs``，
    再在容器内 ``df`` 并尝试写超，确认 ENOSPC 而不是默默写进宿主磁盘。
    """
    docker = pytest.importorskip("docker")
    client = docker.from_env()
    tuned = settings.model_copy(
        update={
            "pool_size": 1,
            "pool_prewarm": 0,
            "pool_acquire_timeout_s": 30,
            "cpu_limit": 1.5,
            "mem_limit": "2g",
            "tmpfs_work_mb": 128,
        }
    )
    pool = LeasePool(tuned)
    pool.start()
    session = Session.create(tuned, pool=pool)
    try:
        session.ensure_runtime()
        container_id = session.runtime.stats["lease"]["container"]
        host = client.containers.get(container_id).attrs["HostConfig"]

        assert host["NanoCpus"] == 1_500_000_000, host["NanoCpus"]
        assert host["Memory"] == 2 * 1024**3
        assert host["MemorySwap"] == host["Memory"], "swap 必须与内存同额，否则 OOM 判定会被换页推迟"
        assert host["PidsLimit"] == tuned.pids_limit

        ulimits = {item["Name"]: item for item in host["Ulimits"]}
        assert ulimits["fsize"]["Soft"] == tuned.fsize_limit_mb * 1024 * 1024
        assert ulimits["nofile"]["Soft"] == tuned.nofile_limit

        tmpfs = host["Tmpfs"]
        assert "size=128m" in tmpfs["/sandbox/work"]
        assert f"size={max(tuned.tmpfs_data_mb, 2 * tuned.max_upload_mb)}m" in tmpfs["/sandbox/data"]

        probe = session.runtime.execute(
            "import shutil\n"
            "print(shutil.disk_usage('/sandbox/work').total)\n"
            "try:\n"
            "    with open('/sandbox/work/big.bin', 'wb') as fh:\n"
            "        fh.write(b'x' * (200 * 1024 * 1024))\n"
            "    print('WROTE')\n"
            "except OSError as exc:\n"
            "    print('ERRNO', exc.errno)\n"
        )
        assert probe.exit_code == 0, probe.stderr
        first_line = probe.stdout.strip().splitlines()[0]
        total_mb = int(first_line) / 1024 / 1024
        assert 120 <= total_mb <= 128, f"/sandbox/work 容量异常：{total_mb}MB"
        assert "ERRNO 28" in probe.stdout, "写超 tmpfs 必须报 ENOSPC(28)"
        assert "WROTE" not in probe.stdout
    finally:
        session.close()
        pool.close()
