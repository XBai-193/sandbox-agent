"""历史存储的抽象：会话元信息、全量消息、上传登记、轨迹事件。

为什么要有这层：CI 里既没有 Docker 也没有 PostgreSQL（见 .github/workflows/ci.yml），
但会话列表、回看、落盘这些逻辑必须有覆盖。所以把"存哪里"抽成协议，文件后端跑
现有 300+ 个用例，PG 后端用 ``-m pg`` 单跑。

**checkpointer 不在这层**：模型上下文由 LangGraph 的 ``PostgresSaver`` /
``InMemorySaver`` 管，这里的 ``load_window`` 只负责"老会话首次对话时把历史播种进
thread"。两者职责不同，混在一起会让"存储换了"和"上下文换了"无法分开归因。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from langchain_core.messages import BaseMessage


@dataclass(slots=True)
class SessionRow:
    """一个会话的元信息 + 文件清单（不含消息，消息按需读）。"""

    id: str
    title: str = ""
    turns: int = 0
    turn_seq: int = 0
    created_at: str = ""
    updated_at: str = ""
    uploads: list[dict[str, Any]] = field(default_factory=list)
    # 归属用户名；None = 启用登录之前创建的老会话（对所有登录用户可见，见 ADR-024）
    owner: str | None = None


@dataclass(slots=True)
class Transcript:
    id: str
    title: str
    messages: list[dict[str, Any]]


@runtime_checkable
class HistoryStore(Protocol):
    """会话历史的读写接口。实现见 ``file_store.py`` 与 ``pg_store.py``。"""

    def create_session(self, session_id: str, owner: str | None = None) -> None:
        """登记会话（PG 下必须先有行，``trace_events`` 的外键才成立）。

        ``owner`` 只在创建时写一次、之后不可变：会话归属是"谁建的"，不随操作转移。
        """
        ...

    def get_session(self, session_id: str) -> SessionRow | None:
        """取元信息；不存在返回 None。"""
        ...

    def list_sessions(self, live: set[str], owner: str | None = None) -> list[dict[str, Any]]:
        """左侧栏列表，按最近活动倒序；没提问过的会话不进列表（失败轮算问过）。

        ``owner`` 为 None 时不按归属过滤（登录未启用的单用户场景）；给定用户名时
        只返回该用户的会话与无主老会话（ADR-024）。
        """
        ...

    def persist(
        self,
        session_id: str,
        *,
        title: str | None,
        turn_seq: int,
        uploads: list[dict[str, Any]],
        new_messages: list[BaseMessage],
    ) -> None:
        """把本轮新增消息与最新元信息落盘（幂等：重复调用不会重复计轮次）。"""
        ...

    def delete_session(self, session_id: str) -> list[tuple[str, str]]:
        """删会话，返回它的 ``(name, sha256)`` 清单供上层判断共享副本可否回收。"""
        ...

    def transcript(self, session_id: str) -> Transcript | None:
        """回看视图（问答 + 工具步骤）；会话不存在返回 None。"""
        ...

    def load_window(self, session_id: str, turns: int) -> list[BaseMessage]:
        """最近 N 轮消息，用于老会话首次对话时播种进 thread。"""
        ...

    def close(self) -> None:
        """释放连接等资源。"""
        ...


def session_dir(workspace: Path, session_id: str) -> Path:
    """目录约定：``workspace/<session_id>/``。"""
    return workspace / session_id
