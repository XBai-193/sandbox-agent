"""会话状态的落盘：让左侧栏的会话列表跨重启存活。

只做三件事：**读写 state.json**、**从 trace 迁移旧会话**、**把历史渲染成可回看的问答**。
不碰沙箱、不碰模型——所以可以脱离 Docker 单测。

目录约定：``workspace/<session_id>/``，state.json 与 trace.jsonl 同目录。
"""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from langchain_core.messages import BaseMessage, messages_from_dict, messages_to_dict

from ..agent import normalize_content, trim_turns
from ..turns import is_real_turn_start

logger = logging.getLogger(__name__)

STATE_NAME = "state.json"
TRACE_NAME = "trace.jsonl"
# 展示版正文挂在消息元信息里：content 仍旧是模型写的那份（含 [[名字]]），
# 回看时用这份回填过数字的（原因见 with_display）
DISPLAY_KEY = "display_content"

# 工具参数预览上限：历史里的 code 可能很长，回看时只需要看个大概
_ARGS_PREVIEW = 4000
# 历史落盘上限：整份 messages 超过这个字符数就按轮裁剪，避免 state.json 无限膨胀
_HISTORY_BUDGET = 4 * 1024 * 1024
_KEEP_TURNS = (60, 30, 15, 5)

_SESSION_ID = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
# execute_turn 会把"这轮能看到哪些文件"拼在问题前面，回看时要剥掉
_ATTACHMENT_NOTE = re.compile(r"^【可用数据文件】[^\n]*\n")


# --------------------------------------------------------------------------- 读
def is_session_dir(path: Path) -> bool:
    """只认同 session_id 形状的目录：workspace 里还混着截图与 bench 目录。"""
    return path.is_dir() and bool(_SESSION_ID.match(path.name))


def read_state(directory: Path) -> dict[str, Any] | None:
    path = directory / STATE_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        logger.warning("会话状态损坏，按无状态处理：%s", path)
        return None
    return data if isinstance(data, dict) else None


def created_at_of(directory: Path, state: dict[str, Any] | None = None) -> str:
    """创建时间优先取目录名（session_id 就是时间戳），退化到 state / mtime。"""
    if state and state.get("created_at"):
        return str(state["created_at"])
    try:
        return datetime.strptime(directory.name[:15], "%Y%m%d-%H%M%S").isoformat(timespec="seconds")
    except ValueError:
        stamp = (directory / TRACE_NAME).stat().st_mtime if (directory / TRACE_NAME).exists() else None
        return datetime.fromtimestamp(stamp).isoformat(timespec="seconds") if stamp else ""


def ensure_state(directory: Path) -> dict[str, Any]:
    """取会话状态；老会话（没有 state.json）从 trace 迁一份出来并固化。

    只在"真的要打开这个会话"时用。列表接口请用 :func:`preview_state`——否则
    每次 ``GET /api/sessions`` 都在写盘。
    """
    state = read_state(directory)
    if state is not None:
        return state
    state = migrate_from_trace(directory)
    write_state(directory, **state)
    return state


def preview_state(directory: Path) -> dict[str, Any]:
    """取会话状态用于展示：**只读，不写盘**（老会话按 trace 现算，不落地）。"""
    state = read_state(directory)
    return state if state is not None else migrate_from_trace(directory)


def history_of(state: dict[str, Any] | None) -> list[BaseMessage]:
    """把 state 里的 messages 反序列化；坏数据按空历史处理，不抛出。"""
    raw = (state or {}).get("messages") or []
    if not isinstance(raw, list) or not raw:
        return []
    try:
        return messages_from_dict(raw)
    except (KeyError, TypeError, ValueError) as exc:
        logger.warning("会话历史无法还原（%s），按空历史处理", exc)
        return []


def load_history(directory: Path) -> list[BaseMessage]:
    return history_of(ensure_state(directory))


def window_messages(directory: Path, turns: int) -> list[BaseMessage]:
    """最近 N 轮消息：老会话首次对话时播种进 thread 用。"""
    return trim_turns(history_of(preview_state(directory)), turns, is_boundary=is_real_turn_start)


def list_records(
    workspace_dir: Path, live_ids: set[str], owner: str | None = None
) -> list[dict[str, Any]]:
    """列出所有可恢复的会话，按最近活动倒序。

    一次都没提问过的会话不进列表（前端会把"当前这一条空会话"自己补上），
    否则每点一次「新建会话」都会在历史里留一条无标题记录。

    ``owner`` 为 None 时不过滤（登录未启用）；给定用户名时只留自己的与无主老会话。
    """
    records: list[dict[str, Any]] = []
    if not workspace_dir.is_dir():
        return records
    from ..paths import iter_session_dirs  # 延迟导入：paths 只在函数内需要本模块的 is_session_dir

    for directory in iter_session_dirs(workspace_dir):
        state = preview_state(directory)
        turns = int(state.get("turns") or 0)
        if turns <= 0:
            continue
        session_owner = str(state.get("owner") or "") or None
        if owner is not None and session_owner not in (None, owner):
            continue
        records.append(
            {
                "id": directory.name,
                "title": state.get("title") or "新会话",
                "turns": turns,
                "files": len(state.get("files") or []),
                "created_at": created_at_of(directory, state),
                "updated_at": state.get("updated_at") or created_at_of(directory, state),
                "live": directory.name in live_ids,
            }
        )
    records.sort(key=lambda item: (item["updated_at"], item["id"]), reverse=True)
    return records


# --------------------------------------------------------------------------- 写
def write_state(
    directory: Path,
    *,
    title: str = "",
    turns: int = 0,
    turn_seq: int | None = None,
    files: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
    owner: str | None = None,
) -> None:
    """整份覆写 state.json（先写临时文件再改名，进程被杀不会留下半截 JSON）。

    ``turns`` 是给界面看的"问过几次"，``turn_seq`` 是轨迹用的自增序号。两者口径不同：
    ``turn_seq`` 连重试一起数，``turns`` 只数用户提问——**失败轮也算问过一次**
    （否则撞上限/网关报错的那一轮在左侧栏直接消失，用户点不回去）。

    ``owner`` 是创建者用户名；None = 无主（登录未启用时创建的，或老会话）。
    """
    payload = {
        "id": directory.name,
        "title": title,
        "turns": turns,
        "turn_seq": turns if turn_seq is None else turn_seq,
        "files": files or [],
        "messages": messages or [],
        "created_at": created_at_of(directory),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
        "owner": owner,
    }
    directory.mkdir(parents=True, exist_ok=True)
    # 临时文件名带线程号：列表接口与一轮结束可能同时写，撞名会写出半截 JSON
    temp = directory / f"{STATE_NAME}.{threading.get_ident()}.tmp"
    temp.write_text(json.dumps(payload, ensure_ascii=False, default=str), encoding="utf-8")
    temp.replace(directory / STATE_NAME)


def dump_history(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """历史序列化 + 超预算时按轮裁剪（裁剪规则与发给模型时一致，见 agent.trim_turns）。"""
    from ..agent import trim_turns

    for keep in _KEEP_TURNS:
        dumped = messages_to_dict(trim_turns(list(messages), keep))
        if len(json.dumps(dumped, ensure_ascii=False, default=str)) <= _HISTORY_BUDGET:
            return dumped
    return messages_to_dict(trim_turns(list(messages), _KEEP_TURNS[-1]))


def title_from_history(messages: list[BaseMessage]) -> str:
    for message in messages:
        if getattr(message, "type", "") != "human":
            continue
        text = _ATTACHMENT_NOTE.sub("", normalize_content(message.content)).strip()
        if text:
            return text.replace("\n", " ")[:40]
    return ""


def file_entries(uploads: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"name": item.name, "size": item.size_bytes, "sha256": item.sha256} for item in uploads.values()
    ]


def with_display(messages: list[BaseMessage], text: str | None) -> list[BaseMessage]:
    """给本轮最后一条有正文的 AI 消息挂上"展示版正文"（``[[名字]]`` 已回填）。

    只挂元信息、**不改 content**：占位符只在产生它的那一轮有意义（``emits`` 每轮清空），
    模型重读历史时看到原文即可；把正文改写成数字反而会让它以为那些数是自己写的，
    下一轮继续用（ADR-018 的"值由代码算出"就断了）。

    没有正文、或展示文本与原文一致（没有占位符可换）时不挂，避免历史里多存一份重复文本。
    """
    if not text:
        return messages
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if getattr(message, "type", "") != "ai":
            continue
        content = normalize_content(message.content).strip()
        if not content:
            continue
        if text.strip() == content:
            return messages
        # model_copy 而不是就地改：调用方手里的消息可能还被 checkpointer / 别的落盘点引用
        patched = list(messages)
        patched[index] = message.model_copy(
            update={
                "additional_kwargs": {
                    **(getattr(message, "additional_kwargs", None) or {}),
                    DISPLAY_KEY: text,
                }
            }
        )
        return patched
    return messages


def append_state(
    directory: Path,
    *,
    new_messages: list[BaseMessage] | None = None,
    title: str | None = None,
    turn_seq: int | None = None,
    files: list[dict[str, Any]] | None = None,
) -> None:
    """把本轮新增消息追加进 state.json，并更新元信息。

    与旧的"整份覆写"区别：消息来自**本轮增量**而不是内存里的全量历史——
    历史不再常驻内存（checkpointer 持有上下文），这里只做追加。
    轮次按"真实提问"计数，续写/返工提示不算一轮。
    """
    previous = preview_state(directory)
    messages = [*history_of(previous), *(new_messages or [])]
    # 老文件可能已被 dump_history 裁过轮，计数只增不减
    turns = max(int(previous.get("turns") or 0), sum(1 for m in messages if is_real_turn_start(m)))
    write_state(
        directory,
        title=str(previous.get("title") or "") if title is None else title,
        turns=turns,
        turn_seq=int(previous.get("turn_seq") or 0) if turn_seq is None else turn_seq,
        files=previous.get("files") if files is None else files,
        messages=dump_history(messages),
        # 归属只在创建时写一次，但 write_state 是整份重建 payload——不把 previous 里的
        # owner 带回，首次 persist 就会把归属静默抹成无主（老会话保持 None，语义正确）
        owner=str(previous.get("owner") or "") or None,
    )


# --------------------------------------------------------------------------- 展示
def transcript(messages: list[BaseMessage]) -> list[dict[str, Any]]:
    """把历史渲染成"用户问 → 助手答"的序列，中间的工具调用折算成步骤。

    历史里一轮可能是多条消息（AI 说一句 → 调工具 → 再答），这里只在**出现正文**时
    收一条助手消息，工具步骤挂在它上面，和实时渲染的结构一致。
    """
    out: list[dict[str, Any]] = []
    steps: list[dict[str, Any]] = []
    for message in messages:
        kind = getattr(message, "type", "")
        if kind == "human":
            steps = []
            out.append(
                {
                    "id": f"u{len(out)}",
                    "role": "user",
                    "content": _ATTACHMENT_NOTE.sub("", normalize_content(message.content)).strip(),
                }
            )
        elif kind == "ai":
            for call in getattr(message, "tool_calls", None) or []:
                steps.append(_step(call, len(steps)))
            text = normalize_content(message.content).strip()
            # 回填过占位符的展示版正文优先：实时回答显示的就是这份，刷新不该变回 [[名字]]
            display = str((getattr(message, "additional_kwargs", None) or {}).get(DISPLAY_KEY) or "")
            if display.strip():
                text = display.strip()
            if text:
                out.append(
                    {
                        "id": f"a{len(out)}",
                        "role": "assistant",
                        "content": text,
                        "tools": steps,
                    }
                )
                steps = []
    return out


def _step(call: dict[str, Any], index: int) -> dict[str, Any]:
    args = call.get("args")
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except json.JSONDecodeError:
            args = {"raw": args}
    if not isinstance(args, dict):
        args = {}
    code = str(args.get("code") or "")[:_ARGS_PREVIEW]
    sql = str(args.get("sql") or "")[:_ARGS_PREVIEW]
    purpose = str(args.get("purpose") or args.get("args") or args.get("filename") or "")[:200]
    return {
        "id": f"t{index}",
        "name": str(call.get("name") or "?"),
        "code": code,
        "sql": sql,
        "purpose": purpose,
        "running": False,
    }


# --------------------------------------------------------------------------- 迁移
def migrate_from_trace(directory: Path) -> dict[str, Any]:
    """老会话（只有 trace.jsonl）迁移成 state：问答按轮、文件按登记事件还原。

    还原出来的历史没有工具消息，只能保住"聊过什么"；这比打开一个空会话强得多，
    而且不影响模型继续回答（它会重新去 /sandbox/data 读文件）。
    """
    trace = directory / TRACE_NAME
    if not trace.is_file():
        return {"title": "", "turns": 0, "files": [], "messages": []}

    turns: list[dict[str, Any]] = []
    files: dict[str, dict[str, Any]] = {}
    try:
        lines = trace.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        event = record.get("event")
        if event == "turn" and record.get("question"):
            turns.append(record)
        elif event == "file_staged" and record.get("name"):
            files[str(record["name"])] = {
                "name": str(record["name"]),
                "size": int(record.get("size") or 0),
                "sha256": str(record.get("sha256") or ""),
            }
        elif event == "file_dropped" and record.get("name"):
            files.pop(str(record["name"]), None)

    from langchain_core.messages import AIMessage, HumanMessage

    messages: list[BaseMessage] = []
    for turn in turns:
        messages.append(HumanMessage(content=str(turn["question"])))
        answer = str(turn.get("answer") or "").strip()
        if answer:
            messages.append(AIMessage(content=answer))

    return {
        "title": (str(turns[0]["question"])[:40].replace("\n", " ") if turns else ""),
        "turns": len(turns),
        "turn_seq": max((int(turn.get("turn_id") or 0) for turn in turns), default=0),
        "files": list(files.values()),
        "messages": messages_to_dict(messages),
    }
