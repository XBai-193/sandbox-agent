"""测试用的假对象：不启动 Docker，但保留与真实实现一致的调用面。"""

from __future__ import annotations

import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from langchain_core.messages import RemoveMessage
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
        # 模拟 docker.errors.NotFound 等容器侧异常；设置后所有命令都抛
        self.error: Exception | None = None
        # 容器内「文件内容」：read_file 从这里读，write_file 写到这里
        self.contents: dict[str, bytes] = {}

    def execute_command(self, command: str) -> SimpleNamespace:
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        if command.startswith("stat -c %s"):
            remote = command.split()[-1].strip("'\"")
            return SimpleNamespace(exit_code=0, stdout=str(self.sizes.get(remote, 0)), stderr="")
        return SimpleNamespace(exit_code=0, stdout="", stderr="")

    def write_file(self, remote: str, source: object) -> None:
        """模拟 exec 流式写入：记录落点，并把字节存进 contents。"""
        if self.error is not None:
            raise self.error
        raw = source if isinstance(source, (bytes, bytearray)) else None
        data = bytes(raw) if raw is not None else Path(str(source)).read_bytes()
        self.copied.append((str(source) if raw is None else "<bytes>", remote))
        self.sizes[remote] = len(data)
        self.contents[remote] = data

    def read_file(self, remote: str) -> bytes:
        """模拟 exec 流式读取；未登记的路径按空文件处理。"""
        if self.error is not None:
            raise self.error
        return self.contents.get(remote, b"")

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
        available=path.is_file(),
    )


class ThreadedFakeAgent:
    """带 thread 状态的假智能体：``invoke`` **只收到增量**，返回**全量**。

    真 checkpointer 的语义（已在本机源码验证，见 ADR-023）：
    - 输入走 ``add_messages`` 归并：同 id 替换、无 id 各自补 uuid、``RemoveMessage`` 按 id 删；
    - 返回的是归并后的整个 thread，不是本次增量。

    原先的假体是 ``{"messages": [*payload["messages"], *batch]}``，即"把投喂的内容原样
    回吐 + 追加预置消息"。改成只发增量之后，这个假设不再成立，必须换成真的状态机，
    否则"上下文到底有没有接上"根本测不出来。
    """

    def __init__(
        self,
        batches: list[Any] | None = None,
        error: Exception | None = None,
        *,
        fail_on: int | None = None,
        before_invoke: Any = None,
    ) -> None:
        items = list(batches or [])
        # 允许直接传一批消息（`[AIMessage(...), ...]`）：扁平列表按"单批次"处理，
        # 免得每个用例都要多套一层方括号
        if items and not isinstance(items[0], (list, Exception)):
            items = [items]
        self.batches = items
        self.error = error
        self.fail_on = fail_on
        self.before_invoke = before_invoke
        self.state: list[Any] = []
        self.payloads: list[dict] = []
        self.configs: list[dict] = []
        self.durabilities: list[Any] = []

    def get_state(self, config: dict | None = None) -> SimpleNamespace:
        return SimpleNamespace(values={"messages": list(self.state)})

    def invoke(self, payload: dict, config: dict | None = None, durability: Any = None) -> dict:
        self.payloads.append(payload)
        self.configs.append(config or {})
        self.durabilities.append(durability)
        call = len(self.payloads)
        if self.before_invoke is not None:
            self.before_invoke(call)
        if self.error is not None:
            raise self.error
        if self.fail_on is not None and call == self.fail_on:
            raise RuntimeError(f"剧本第 {call} 次调用失败")

        incoming = list(payload.get("messages") or [])
        removed = {item.id for item in incoming if isinstance(item, RemoveMessage)}
        if removed:
            self.state = [item for item in self.state if getattr(item, "id", None) not in removed]
        kept = [item for item in incoming if not isinstance(item, RemoveMessage)]

        batch = self._batch()
        produced = [_with_id(item, len(self.state) + index) for index, item in enumerate(batch)]
        self.state = [*self.state, *kept, *produced]
        return {"messages": list(self.state)}

    @property
    def sent(self) -> list[list[str]]:
        """每次 invoke 实际投喂的内容，用来断言"只发增量"。"""
        return [
            [str(getattr(item, "content", "")) for item in payload.get("messages") or []]
            for payload in self.payloads
        ]

    def _batch(self) -> list[Any]:
        if not self.batches:
            return []
        index = min(len(self.payloads) - 1, len(self.batches) - 1)
        return self.batches[index]

    @property
    def calls(self) -> int:
        """已经调用过几次（用例里断言"该不该多调一次"）。"""
        return len(self.payloads)


def _with_id(message: Any, index: int) -> Any:
    """模型产出的消息本没有 id；补一个，否则会被当成"新消息"每轮重复追加。"""
    if getattr(message, "id", None):
        return message
    return message.model_copy(update={"id": f"gen-{index}"})


def fake_session(settings: Any, directory: Path, **overrides: Any) -> SimpleNamespace:
    """只保留 ``execute_turn`` 用到的接口：不碰容器，也不依赖 ``Session.create``。"""
    from sandbox_agent.trace import Tracer

    fields: dict[str, Any] = {
        "settings": settings,
        "session_id": "sid",
        "directory": directory,
        "tracer": Tracer(directory / "trace.jsonl", "sid"),
        "runtime": SimpleNamespace(stats={"executions": 0}),
        "uploads": {},
        "pinned_skills": set(),
        "thread_id": "test-thread",
        "pending_removal_ids": [],
        "turn_seq": 0,
        "ensure_runtime": lambda **_: True,
        "attachment_note": lambda: "",
        "seed_messages": lambda: [],
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)

