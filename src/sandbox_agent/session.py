"""会话对象：把配置、沙箱、上传文件、轨迹绑定在一起。

一个 Session = 一次对话 = 一份历史 + 一份文件清单 + 一个可选的容器租约。
池化后容器不再是会话的"财产"：``create()`` 只登记，首次执行或上传时才
``ensure_runtime()`` 去池里租一个；``release()`` 归还容器但保留对话与文件。
"""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from .config import Settings
from .ingest import StagedFile, stage_file
from .sandbox.pool import LeasePool, LeaseTimeout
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
    pool: LeasePool | None = None
    uploads: dict[str, StagedFile] = field(default_factory=dict)
    # 已经 pin 过的技能：同一会话不重复注入正文，否则历史会被技能全文撑爆
    pinned_skills: set[str] = field(default_factory=set)
    # 轮次序号：exec 事件只在本轮内唯一，靠它才能把 turn 与它产生的 exec 串起来
    turn_seq: int = field(default=0, init=False)
    _closed: bool = field(default=False, init=False)

    @classmethod
    def create(
        cls,
        settings: Settings,
        session_id: str | None = None,
        *,
        pool: LeasePool | None = None,
    ) -> Session:
        """``pool=None`` 时保持旧语义（立即建容器，CLI 走这条）；否则只登记，等首次使用再租。"""
        settings.ensure_dirs()
        sid = session_id or f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"
        directory = settings.workspace_dir / sid
        directory.mkdir(parents=True, exist_ok=True)
        tracer = Tracer(directory / "trace.jsonl", sid)
        runtime = SandboxRuntime(settings, directory, tracer, pool=pool)
        session = cls(
            settings=settings,
            session_id=sid,
            directory=directory,
            tracer=tracer,
            runtime=runtime,
            pool=pool,
        )
        runtime.bind_upload_source(session.uploads)
        if pool is None:
            try:
                runtime.start()
            except SandboxUnavailable:
                tracer.close()
                raise
        tracer.event("session_start", model=settings.model, image=settings.image, pooled=pool is not None)
        return session

    # ------------------------------------------------------------------ 容器
    def ensure_runtime(
        self,
        *,
        wait: bool = True,
        timeout_s: float | None = None,
        on_wait: Callable[[Any], None] | None = None,
    ) -> bool:
        """确保有可用容器；池满时按 ``wait`` 决定排队还是直接放弃。"""
        if self.runtime.attached:
            return True
        if self.pool is None:
            self.runtime.start()
            return True
        try:
            # wait=False 时不排队：上传路径不能因为池满而阻塞
            self.runtime.ensure_attached(timeout_s=timeout_s if wait else 0, on_wait=on_wait)
        except LeaseTimeout:
            if wait:
                raise
            return False
        except SandboxUnavailable:
            if wait:
                raise
            logger.warning("会话 %s 暂时没有可用容器，稍后重试", self.session_id)
            return False
        self.runtime.sync_uploads(self.uploads)
        return True

    def release(self) -> None:
        """归还容器但保留会话：目录、历史、上传清单都还在，下次执行重新租。"""
        self.runtime.release_lease()
        self.tracer.event("session_release", **self.runtime.stats)

    # ------------------------------------------------------------------ 文件
    def upload(self, source: Path) -> StagedFile:
        """落盘 → 校验 → 登记。容器缺席时不阻塞，等租到容器再统一重放。"""
        staged = stage_file(source, self.settings.data_dir, self.settings.max_upload_mb)
        self.uploads[staged.name] = staged
        self.tracer.event("file_staged", name=staged.name, size=staged.size_bytes, sha256=staged.sha256[:16])
        if self.runtime.attached:
            self.runtime.sync_uploads(self.uploads)
        elif self.pool is not None:
            # 池满不该影响上传成功，排队留给首次提问
            self.ensure_runtime(wait=False)
        return staged

    def register_exported(self, staged: StagedFile) -> None:
        """把程序生成的产物（如 ClickHouse 导出的 parquet）登记并送进沙箱。

        与 ``upload()`` 的区别：那份文件不在 ``data_dir`` 里、也不该跨会话共享，
        所以跳过 ``stage_file`` 的拷贝与去重，直接在会话目录内就地登记。
        """
        self.uploads[staged.name] = staged
        self.tracer.event(
            "file_staged",
            name=staged.name,
            size=staged.size_bytes,
            sha256=staged.sha256[:16],
            origin="export",
        )
        if self.runtime.attached:
            self.runtime.sync_uploads(self.uploads)
        elif self.pool is not None:
            self.ensure_runtime(wait=False)

    def attachment_note(self) -> str:
        """给下一轮用户消息附加的文件清单（模型据此知道有哪些数据可用）。"""
        if not self.uploads:
            return ""
        items = "、".join(f"{name}（{item.size_human}）" for name, item in self.uploads.items())
        return f"【可用数据文件】{items}\n"

    # ------------------------------------------------------------------ 观测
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
        if self._closed:  # 幂等：管理器淘汰与进程退出可能都会调一次
            return
        self._closed = True
        self.runtime.close()
        self.tracer.event("session_end", **self.runtime.stats)
        self.tracer.close()

    def __enter__(self) -> Session:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()


def new_session_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
