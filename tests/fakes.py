"""测试用的假对象：不启动 Docker，但保留与真实实现一致的调用面。"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace

from llm_sandbox.pool import PoolExhaustedError
from llm_sandbox.pool.exceptions import PoolClosedError


class FakePool:
    """最小可编排容器池：只记录忙/闲与销毁。"""

    def __init__(self, capacity: int = 1) -> None:
        self.capacity = capacity
        self.busy: list[SimpleNamespace] = []
        self.idle: list[SimpleNamespace] = []
        self.destroyed: list[SimpleNamespace] = []
        self.released: list[SimpleNamespace] = []
        self.closed = False
        self.closed_error = False
        self._lock = threading.RLock()
        self._pool: list[SimpleNamespace] = []
        self._seq = 0

    def acquire(self) -> SimpleNamespace:
        if self.closed_error:
            raise PoolClosedError()
        with self._lock:
            if self.idle:
                item = self.idle.pop()
                item.use_count += 1
                self.busy.append(item)
                return item
            if len(self.busy) < self.capacity:
                self._seq += 1
                item = SimpleNamespace(container_id=f"fake-container-{self._seq:02d}", use_count=1)
                self.busy.append(item)
                self._pool.append(item)
                return item
        raise PoolExhaustedError(self.capacity, 0)

    def release(self, item: SimpleNamespace) -> None:
        with self._lock:
            if item in self.busy:
                self.busy.remove(item)
            self.idle.append(item)
            self.released.append(item)

    def get_stats(self) -> dict:
        with self._lock:
            return {
                "total_size": len(self.busy) + len(self.idle),
                "state_counts": {"idle": len(self.idle), "busy": len(self.busy)},
            }

    def _destroy_container(self, item: SimpleNamespace) -> None:
        with self._lock:
            for bucket in (self.busy, self.idle, self._pool):
                if item in bucket:
                    bucket.remove(item)
            self.destroyed.append(item)

    def close(self) -> None:
        self.closed = True


class FakeContainerSession:
    """``InteractiveSandboxSession`` 的最小替身。"""

    def __init__(self, container_id: str) -> None:
        self.container_id = container_id
        self.copied: list[tuple[str, str]] = []
        self.commands: list[str] = []
        self.runs: list[str] = []
        self.sizes: dict[str, int] = {}
        self.stdout = "ok"
        self.exit_code = 0
        self.closed = False

    def execute_command(self, command: str) -> SimpleNamespace:
        self.commands.append(command)
        if command.startswith("stat -c %s"):
            remote = command.split()[-1].strip("'\"")
            return SimpleNamespace(exit_code=0, stdout=str(self.sizes.get(remote, 0)), stderr="")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def copy_to_runtime(self, source: str, remote: str) -> None:
        self.copied.append((source, remote))
        path = Path(source)
        if path.exists():
            self.sizes[remote] = path.stat().st_size

    def run(self, code: str, timeout: float | None = None) -> SimpleNamespace:
        self.runs.append(code)
        return SimpleNamespace(exit_code=self.exit_code, stdout=self.stdout, stderr="")

    def close(self) -> None:
        self.closed = True


def staged(name: str, path: Path) -> SimpleNamespace:
    """构造与 ``ingest.StagedFile`` 字段一致的替身。"""
    return SimpleNamespace(
        name=name,
        host_path=path,
        size_bytes=path.stat().st_size if path.exists() else 0,
        sha256="0" * 64,
        suffix=path.suffix,
    )
