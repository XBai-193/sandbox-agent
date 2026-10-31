"""结构化轨迹（trace）输出。

为什么不用 structlog/OpenTelemetry：本项目是单进程 CLI，先把"能落盘、能回溯"做到即可。
每条记录一行 JSON，字段固定，便于后续直接喂给评估脚本或导入观测平台。
"""

from __future__ import annotations

import json
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol, runtime_checkable


@runtime_checkable
class TraceSink(Protocol):
    """轨迹落点。文件与 PostgreSQL 两种实现，``Session`` 只依赖这个协议。"""

    @property
    def path(self) -> Path: ...

    def event(self, event: str, **fields: Any) -> None: ...

    def close(self) -> None: ...


class Tracer:
    """线程安全的 JSONL 追加写入器。只追加，不覆盖，便于事后复现。"""

    def __init__(self, path: Path, session_id: str) -> None:
        self._path = path
        self._session_id = session_id
        self._lock = threading.Lock()
        path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = path.open("a", encoding="utf-8")

    @property
    def path(self) -> Path:
        return self._path

    def event(self, event: str, **fields: Any) -> None:
        record = {
            "ts": datetime.now(UTC).isoformat(timespec="milliseconds"),
            "session_id": self._session_id,
            "event": event,
            **fields,
        }
        line = json.dumps(record, ensure_ascii=False, default=str)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()


class FanoutTracer:
    """迁移期双写（``trace_backend=both``）：两边都记，用来核对条数是否一致。"""

    def __init__(self, *sinks: TraceSink) -> None:
        self._sinks = [sink for sink in sinks if sink is not None]

    @property
    def path(self) -> Path:
        return self._sinks[0].path if self._sinks else Path("trace")

    def event(self, event: str, **fields: Any) -> None:
        for sink in self._sinks:
            sink.event(event, **fields)

    def close(self) -> None:
        for sink in self._sinks:
            sink.close()
