"""真实容器上的池化集成测试：复用同一容器时不留任何上一个会话的痕迹。"""

from __future__ import annotations

import shlex
from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.sandbox.pool import LeasePool, LeaseTimeout
from sandbox_agent.sandbox.runtime import EXIT_TIMEOUT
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
        if result.exit_code:
            echo = (result.stdout or "") + (result.stderr or "")
            raise AssertionError(echo[-2000:])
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


def test_read_only_rootfs_with_exec_transfer(
    settings: Settings, docker_ready: None, tmp_path: Path
) -> None:
    """只读根 + exec 流式传输的端到端验收（ADR-033）。

    断言三件事：Docker 真的把根挂成只读（``HostConfig.ReadonlyRootfs``）、
    写 tmpfs 正常而写根层报 EROFS、上传/执行/产物回传这条全链路不依赖可写层。
    """
    docker = pytest.importorskip("docker")
    client = docker.from_env()
    tuned = settings.model_copy(
        update={
            "pool_size": 1,
            "pool_prewarm": 0,
            "pool_acquire_timeout_s": 30,
            "max_artifact_mb": 8,
        }
    )
    pool = LeasePool(tuned)
    pool.start()
    session = Session.create(tuned, pool=pool)
    try:
        session.ensure_runtime()
        container_id = session.runtime.stats["lease"]["container"]
        host = client.containers.get(container_id).attrs["HostConfig"]
        assert host["ReadonlyRootfs"] is True, "根文件系统必须是只读"

        probe = session.runtime.execute(
            "from pathlib import Path\n"
            "Path('/sandbox/data/writable.txt').write_text('ok')\n"
            "try:\n"
            "    Path('/opt/should-fail.txt').write_text('x')\n"
            "    print('ROOT-WRITABLE')\n"
            "except OSError as exc:\n"
            "    print('ROOT-ERRNO', exc.errno)\n"
        )
        assert probe.exit_code == 0, probe.stderr
        assert "ROOT-ERRNO 30" in probe.stdout, f"写根层应报 EROFS(30)：{probe.stdout!r}"
        assert "ROOT-WRITABLE" not in probe.stdout

        # 上传 → 容器内读 → 写产物 → 回传宿主（全部走 exec，不碰可写层）
        source = tmp_path / "orders.csv"
        source.write_text("区域,销售额\n华东,300\n", encoding="utf-8")
        staged_file = session.upload(source)
        assert staged_file.available

        result = session.runtime.execute(
            "import pandas as pd\n"
            f"df = pd.read_csv('/sandbox/data/{staged_file.name}')\n"
            "df.to_csv('/sandbox/out/summary.csv', index=False)\n"
            "print(int(df['销售额'].sum()))\n"
        )
        assert result.exit_code == 0, result.stderr
        assert "300" in result.stdout
        summary = next(item for item in result.artifacts if item.name == "summary.csv")
        assert summary.size_bytes > 0
        landed = session.directory / "artifacts" / "summary.csv"
        assert landed.is_file(), f"产物没有落盘：{landed}"
        assert "华东" in landed.read_text(encoding="utf-8")
    finally:
        session.close()
        pool.close()


def _count_procs(session: Session, marker: str) -> int:
    """数容器里命令行匹配 marker 的进程（python:slim 没有 ps/pgrep，只能扫 /proc）。

    marker 用 grep 的 BRE 语法交过去；调用方要用 ``[s]leep 300`` 这种带括号的
    写法，否则尾部会匹配到探针 shell 自己的命令行（它是文本，不是进程）。
    """
    script = (
        "n=0; for p in /proc/[0-9]*; do "
        f"tr '\\0' ' ' < \"$p/cmdline\" 2>/dev/null | grep -q {shlex.quote(marker)} && n=$((n+1)); "
        "done; echo $n"
    )
    # 直接问容器：这里没有公开 API 能列容器内进程。
    result = session.runtime._session.execute_command(
        "/bin/sh -c " + shlex.quote(script)
    )
    return int((result.stdout or "0").strip() or 0)


def test_timeout_reaps_child_processes(settings: Settings, docker_ready: None) -> None:
    """超时只 SIGINT runner 的话，``subprocess`` 子进程会活过超时继续跑。"""
    tuned = settings.model_copy(
        update={
            "pool_size": 1,
            "pool_prewarm": 0,
            "pool_acquire_timeout_s": 30,
            "cell_timeout_s": 3,
            "pool_reuse_containers": True,
        }
    )
    pool = LeasePool(tuned)
    pool.start()
    session = Session.create(tuned, pool=pool)
    try:
        session.ensure_runtime()
        seeded = session.runtime.execute("x = 41")
        assert seeded.exit_code == 0, seeded.stderr
        slow = session.runtime.execute(
            # 常用进程模块被静态审查拦着，这里用没被黑名单覆盖的 posix_spawn：
            # 正好说明"黑名单不是安全边界"，残留进程只能靠容器层收割。
            "import os, time\n"
            "os.posix_spawn('/bin/sleep', ['sleep', '300'], {})\n"
            "time.sleep(300)\n"
            "print('done')\n"
        )
        assert slow.exit_code == EXIT_TIMEOUT, slow.stderr
        assert "收割" in slow.stderr

        assert _count_procs(session, "[s]leep 300") == 0, "超时后残留子进程必须被收割"
        # SIGINT 真的生效时内核不用换：变量还在，残留子进程被收割
        assert session.runtime.stats["kernel_resets"] == 0
        follow = session.runtime.execute("print(x + 1)")
        assert follow.exit_code == 0, follow.stderr
        assert follow.stdout.strip() == "42"
    finally:
        session.close()
        pool.close()


def test_timeout_resets_unresponsive_kernel(settings: Settings, docker_ready: None) -> None:
    """runner 自己没了（崩溃/被卡死的 C 层拖住）时，SIGINT 无从执行，只能换内核。

    纯 Python 与 CPython 自带 C 扩展（``re``、``hashlib``）在执行中都会检查信号，
    SIGINT 能收场；这里用 ``os._exit(7)`` 模拟 runner 直接退出、结果文件永远写不出来
    的那一类情况——必须换内核（保留容器与文件），而不是重建容器丢数据。
    """
    tuned = settings.model_copy(
        update={
            "pool_size": 1,
            "pool_prewarm": 0,
            "pool_acquire_timeout_s": 30,
            "cell_timeout_s": 3,
            "pool_reuse_containers": True,
        }
    )
    pool = LeasePool(tuned)
    pool.start()
    session = Session.create(tuned, pool=pool)
    try:
        session.ensure_runtime()
        stuck = session.runtime.execute("import os\nos._exit(7)\nprint('done')")
        assert stuck.exit_code == EXIT_TIMEOUT, stuck.stderr
        assert "重启内核" in stuck.stderr, stuck.stderr
        assert session.runtime.stats["kernel_resets"] == 1

        follow = session.runtime.execute("print(2 + 3)")
        assert follow.exit_code == 0, follow.stderr
        assert follow.stdout.strip() == "5"
    finally:
        session.close()
        pool.close()


def test_container_security_posture(settings: Settings, docker_ready: None) -> None:
    """核对容器实际的加固姿态：默认 seccomp、masked/readonly paths、cap 全丢。

    P2-2 的评估结论是"维持 Docker 默认 seccomp profile、AppArmor 在本部署形态
    不适用"（ADR-036）；这里把默认 profile 真的在生效这件事变成回归断言，避免
    未来某次 runtime_configs 改动悄悄把 seccomp/masked paths 关掉。
    """
    docker = pytest.importorskip("docker")
    client = docker.from_env()
    tuned = settings.model_copy(
        update={"pool_size": 1, "pool_prewarm": 0, "pool_acquire_timeout_s": 30}
    )
    pool = LeasePool(tuned)
    pool.start()
    session = Session.create(tuned, pool=pool)
    try:
        session.ensure_runtime()
        container_id = session.runtime.stats["lease"]["container"]
        container = client.containers.get(container_id)
        host = container.attrs["HostConfig"]

        assert host.get("CapDrop") == ["ALL"]
        assert not host.get("CapAdd"), host.get("CapAdd")
        assert host.get("ReadonlyRootfs") is True
        assert "no-new-privileges:true" in host.get("SecurityOpt", [])
        assert "/proc/kcore" in host.get("MaskedPaths", [])
        assert "/proc/sys" in host.get("ReadonlyPaths", [])

        probe = container.exec_run(
            ["/bin/sh", "-c", "grep -E 'Seccomp|NoNewPrivs|CapEff' /proc/self/status"],
        )
        output = probe.output or b""
        assert b"Seccomp:" in output and b"Seccomp:\t2" in output, output
        assert b"NoNewPrivs:\t1" in output, output
        assert b"CapEff:\t0000000000000000" in output, output
    finally:
        session.close()
        pool.close()
