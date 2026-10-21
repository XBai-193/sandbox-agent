"""会话对象：把配置、沙箱、上传文件、轨迹绑定在一起。

一个 Session = 一次对话 = 一个容器。CLI 与服务端（若要做成服务）都以它为单位管理生命周期。
"""

from __future__ import annotations

import logging
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .config import Settings
from .ingest import StagedFile, stage_file
from .sandbox.runtime import SandboxRuntime, SandboxUnavailable
from .trace import Tracer

logger = logging.getLogger(__name__)


@dataclass
class Session:
    settings: Settings
    session_id: str
    directory: Path
    tracer: Tracer
    runtime: SandboxRuntime
    uploads: dict[str, StagedFile] = field(default_factory=dict)

    @classmethod
    def create(cls, settings: Settings, session_id: str | None = None) -> Session:
        settings.ensure_dirs()
        sid = session_id or f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        directory = settings.workspace_dir / sid
        directory.mkdir(parents=True, exist_ok=True)
        tracer = Tracer(directory / "trace.jsonl", sid)
        runtime = SandboxRuntime(settings, directory, tracer)
        session = cls(settings=settings, session_id=sid, directory=directory, tracer=tracer, runtime=runtime)
        try:
            runtime.start()
        except SandboxUnavailable:
            tracer.close()
            raise
        tracer.event("session_start", model=settings.model, image=settings.image)
        return session

    def upload(self, source: Path) -> StagedFile:
        """落盘 → 校验 → 拷进容器。任一步失败都向上抛，由 CLI 展示。"""
        staged = stage_file(source, self.settings.data_dir, self.settings.max_upload_mb)
        self.runtime.upload(staged.host_path, remote_name=staged.name, sha256=staged.sha256)
        self.uploads[staged.name] = staged
        self.tracer.event("file_staged", name=staged.name, size=staged.size_bytes, sha256=staged.sha256[:16])
        return staged

    def attachment_note(self) -> str:
        """给下一轮用户消息附加的文件清单（模型据此知道有哪些数据可用）。"""
        if not self.uploads:
            return ""
        items = "、".join(f"{name}（{item.size_human}）" for name, item in self.uploads.items())
        return f"【已上传文件】{items}\n"

    @property
    def stats(self) -> dict[str, object]:
        return {
            "session_id": self.session_id,
            "workspace": str(self.directory),
            "trace": str(self.tracer.path),
            "uploads": len(self.uploads),
            **self.runtime.stats,
        }

    def close(self) -> None:
        self.runtime.close()
        self.tracer.event("session_end", **self.runtime.stats)
        self.tracer.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def new_session_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
