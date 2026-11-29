"""一次问答的通用执行流程：CLI 与 HTTP 层共用。

把"追加用户消息 → 裁剪历史 → 调用智能体 → 回填消息 → 收集产物"收在一处，
避免终端和网页各写一份、行为慢慢分叉。

回调（callbacks）由调用方注入：CLI 打印到终端，Web 推 SSE 事件。
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage, RemoveMessage
from langgraph.errors import GraphRecursionError

from .agent import normalize_content, thread_prune_ids
from .config import Settings
from .errors import explain_model_error
from .sandbox.pool import LeaseTimeout
from .sandbox.runtime import SandboxUnavailable
from .session import Session
from .skills import match_skills, scan_skills
from .turns import CONTINUE_SOURCE, PINNED_SOURCE, REVISION_SOURCE, is_real_turn_start
from .verify import _display, check_answer, resolve_refs

logger = logging.getLogger(__name__)


def _is_pinned_skill(message: Any) -> bool:
    """``SkillsMiddleware`` 的 pinned 正文是以 HumanMessage 形式插进对话的。

    这类消息只服务于"本轮把口径喂给模型"：它本轮可见，**下一轮开头会被删掉**，
    也不进回看视图。留在 thread 里会每轮多一份，几轮就把上下文占满。
    """
    kwargs = getattr(message, "additional_kwargs", None) or {}
    return kwargs.get("lc_source") == PINNED_SOURCE


def skills_to_pin(session: Session, question: str) -> list[str]:
    """关键词命中就先 pin 一次，作为"固定口径一定进上下文"的确定性兜底。

    没命中也不报错：技能索引仍写在系统提示里，模型自己读全文的路始终有效。
    每个技能每个会话只 pin 一次，之后靠留在历史里的那份正文。
    """
    settings = session.settings
    if not settings.skills_enabled:
        return []
    skills = scan_skills(settings)
    if not skills:
        return []
    hits = match_skills(question, skills, limit=settings.skills_match_limit)
    fresh = [skill.name for skill in hits if skill.name not in session.pinned_skills]
    session.pinned_skills.update(fresh)
    return fresh


@dataclass(slots=True)
class TurnOutcome:
    answer: str = ""
    executions: int = 0
    elapsed_s: float = 0.0
    artifacts: list[Path] = field(default_factory=list)
    error: str | None = None
    hint: str | None = None
    interrupted: bool = False
    # 被清掉的不存在图表引用：上层可据此提示，不必再猜"图为什么没出来"
    dropped_refs: list[str] = field(default_factory=list)
    # 因"登记了却没引用"而触发的格式返工次数（0 或 1）
    rewrites: int = 0
    # 因输出上限截断而自动续写的次数（0 = 没发生）
    continues: int = 0
    # 续写用尽后仍以截断收尾：正文已附提示，上层无需再猜"为什么只做了一半"
    truncated: bool = False
    # 撞上单轮步数上限：本轮没跑完。answer 是**宿主拼的**收尾说明，不是模型回答。
    # 不复用 error 是因为语义不同——网关 401 是"失败"，长任务撞预算 是"未完成"，
    # 混在一起会让前端整块红框、CLI 直接 return 连产物都不打印、失败率统计被污染
    incomplete: bool = False
    # 为什么半途停下（目前只有 recursion_limit），留给将来的时间/次数预算
    incomplete_reason: str = ""
    # 本轮新增的消息（已剔除技能正文注入）：落盘与"这轮发生了什么"都以它为准
    messages: list[Any] = field(default_factory=list)


_CHART_REF = re.compile(r"\[\[\s*(?:chart|artifact)\s*:\s*([^\]\n]+?)\s*\]\]", re.IGNORECASE)
_CHART_JSON_SUFFIX = re.compile(r"\.chart\.json$", re.IGNORECASE)
_FILE_SUFFIX = re.compile(r"\.[A-Za-z0-9]+$")
_ARGS_PREVIEW = 200
# 数字溯源最多回看多少条工具输出：太少会把"复述旧结论"误判成编造，
# 太多会让证据池膨胀到"随便编个数都能撞上"。
# 上下文改由 thread 窗口提供后证据池变小了，这里放宽一点作为补偿。
_MAX_EVIDENCE_MESSAGES = 32

# 截断续写：思考型模型会把 max_tokens 花在思考链上，正文写完、工具调用"将出未出"时被截断，
# 而不完整的工具调用会被网关整个丢弃 → 框架看到"没有工具要调"就收轮，任务停在半路。
# 提示正文里带上 lc_source，续写消息才能被认出来是"伪人类消息"（见 turns.py）。
_CONTINUE_PROMPT = (
    "【截断续写】上一条回复在输出上限处被截断，末尾的工具调用丢失了。"
    "不要再复述分析、也不要重新论证已经查过的数据：直接从断点接着做——"
    "要验证就调用 run_python（代码尽量短），已经能下结论就直接写结论。"
)
# 最后一次（或上一次原地打转）改成"收尾"：宁可给一个带缺口的结论，也不要再交半截计划
_WRAPUP_PROMPT = (
    "【截断收尾】续写仍没能在输出上限内完成。立刻停止分析、不要再调用工具："
    "用不超过 200 字给出当前能确定的结论，并列出还缺什么数据或口径。"
)
_TRUNCATION_NOTE = "（本轮回答因单次输出上限被截断，可回复「继续」接着做）"


def artifact_key(name: str) -> str:
    """把产物名归一成比对键，规则与前端 ``ChatMessage.vue`` 的 ``artifactKey`` 一致。

    前端的宽松匹配（去目录、去 ``.chart.json``、去扩展名、转小写）是为了容忍模型
    写全名 / 只写主名 / 漏扩展名三种写法。这里刻意不收紧：宁可比对松一点，
    也不要出现"模型写对了、系统却说图不存在"的误杀。
    """
    base = (name or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
    base = _CHART_JSON_SUFFIX.sub("", base)
    base = _FILE_SUFFIX.sub("", base)
    return base.strip().lower()


def prune_chart_refs(answer: str, available: Iterable[str]) -> tuple[str, list[str]]:
    """删掉指向不存在产物的 ``[[chart:...]]``，返回 (清理后正文, 被删的引用)。

    只删引用本身；整行只有这处引用时连行一起删，避免留下空段。
    ``available`` 必须是**本会话产物全集**而不是本轮新增，否则跨轮引用历史图会被误删。
    """
    if "[[" not in answer:
        return answer, []

    keys = {artifact_key(item) for item in available if item}
    missing: list[str] = []
    kept: list[str] = []

    for line in answer.splitlines():
        if "[[" not in line:
            kept.append(line)
            continue

        pieces: list[str] = []
        cursor = 0
        dropped_here = False
        for match in _CHART_REF.finditer(line):
            pieces.append(line[cursor : match.start()])
            raw = match.group(1).strip()
            if artifact_key(raw) in keys:
                pieces.append(match.group(0))
            else:
                missing.append(raw)
                dropped_here = True
            cursor = match.end()
        pieces.append(line[cursor:])
        replaced = "".join(pieces)
        if dropped_here and not replaced.strip():
            continue
        kept.append(replaced)

    if not missing:
        return answer, []
    return re.sub(r"\n{3,}", "\n\n", "\n".join(kept)).strip(), missing


def summarize_usage(messages: Iterable[Any] | None) -> dict[str, int] | None:
    """汇总本轮模型调用的 token 用量。provider 不返回 usage 时给 None，不伪造 0。"""
    totals = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    found = False
    for message in messages or []:
        usage = getattr(message, "usage_metadata", None)
        if not isinstance(usage, dict):
            continue
        values = {key: usage.get(key) for key in totals}
        if not any(isinstance(value, int) for value in values.values()):
            continue
        found = True
        for key, value in values.items():
            if isinstance(value, int):
                totals[key] += value
    return totals if found else None


def summarize_llm_calls(messages: Iterable[Any] | None) -> list[dict[str, Any]]:
    """逐次模型调用的收尾信号：finish_reason + 用量（含思考 token）。

    只看本轮 token 总量回答不了"是哪一次调用被截断"；单列出来，
    ``finish_reason=length`` 与 output_tokens 顶格一眼可见。
    ``reasoning_tokens`` 用来识别"思考膨胀"：思考占比长期过半的轮次，
    多半是规则判定或口径上在打转（实测一次技能触发判定把整个预算烧光）。
    """
    calls: list[dict[str, Any]] = []
    for message in messages or []:
        if getattr(message, "type", "") != "ai":
            continue
        meta = getattr(message, "response_metadata", None) or {}
        usage = getattr(message, "usage_metadata", None) or {}
        details = usage.get("output_token_details") or {}
        calls.append(
            {
                "finish_reason": meta.get("finish_reason"),
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "reasoning_tokens": details.get("reasoning"),
            }
        )
    return calls


def estimate_cost_usd(
    tokens: dict[str, int] | None, price_in_per_mtok: float, price_out_per_mtok: float
) -> float | None:
    """按配置的单价估算本轮成本（美元）。

    **没配单价或没有用量时返回 None**：自建 vLLM 的边际成本是 0，但写 0 会让
    「成本未采集」和「成本真的为零」分不开；轨迹里缺字段才是诚实的表达。
    """
    if not tokens or (price_in_per_mtok <= 0 and price_out_per_mtok <= 0):
        return None
    cost = (
        tokens.get("input_tokens", 0) / 1_000_000 * price_in_per_mtok
        + tokens.get("output_tokens", 0) / 1_000_000 * price_out_per_mtok
    )
    return round(cost, 6)


def summarize_tool_calls(messages: Iterable[Any] | None) -> list[dict[str, str]]:
    """本轮工具调用序列（名 + 参数预览），用于事后还原"它到底做了什么"。"""
    calls: list[dict[str, str]] = []
    for message in messages or []:
        for call in getattr(message, "tool_calls", None) or []:
            args = call.get("args") or {}
            try:
                rendered = json.dumps(args, ensure_ascii=False, default=str)
            except (TypeError, ValueError):
                rendered = str(args)
            calls.append({"name": str(call.get("name") or "?"), "args": rendered[:_ARGS_PREVIEW]})
    return calls


def _last_answer(messages: list[Any]) -> str:
    """取最后一条非空 AI 文本——返工前后都要用同一套提取规则。"""
    for message in reversed(messages):
        if getattr(message, "type", "") == "ai":
            text = normalize_content(message.content).strip()
            if text:
                return text
    return ""


def _last_ai(messages: Iterable[Any] | None) -> Any | None:
    for message in reversed(list(messages or [])):
        if getattr(message, "type", "") == "ai":
            return message
    return None


def take_new(messages: Iterable[Any] | None, known_ids: set[str]) -> list[Any]:
    """从全量状态里挑出本轮新增的消息——**按 id 差集，不看下标**。

    checkpointer 上线后 ``result["messages"]`` 是整个 thread 的全量状态，
    原先的 ``messages[len(trimmed):]`` 会从错误的偏移开始切（尤其裁剪之后），
    必须换成差集。没有 id 的消息不可能出现在已有集合里，按"新增"处理。
    """
    return [message for message in messages or [] if getattr(message, "id", None) not in known_ids]


def new_message_id() -> str:
    """自己造的消息必须显式给 id。

    ``add_messages`` 会给无 id 的消息补一个新 uuid，同一段内容投喂两次就成了两条
    （实测），所以续写提示、返工提示、本轮提问都带自造 id。
    """
    return f"local-{uuid4().hex}"


def thread_messages(agent: Any, config: dict[str, Any]) -> list[Any]:
    """读当前 thread 的窗口消息。没有 checkpointer 的 agent 返回空列表。"""
    getter = getattr(agent, "get_state", None)
    if getter is None:
        return []
    try:
        snapshot = getter(config)
    except ValueError:  # "No checkpointer set"：按"无历史"处理，别把这一轮也搞挂
        return []
    values = getattr(snapshot, "values", None) or {}
    messages = values.get("messages") if isinstance(values, dict) else None
    return list(messages or [])


def truncated_response(message: Any | None, max_tokens: int) -> bool:
    """这条 AI 消息是不是"被输出上限截断"的收尾。

    优先信 provider 的 ``finish_reason``；网关不给时才用 usage 顶格兜底——
    思考型模型的 reasoning token 也计入 ``output_tokens``，顶格就意味着没有余量。
    """
    if message is None:
        return False
    meta = getattr(message, "response_metadata", None) or {}
    reason = str(meta.get("finish_reason") or "").strip().lower()
    if reason:
        # OpenAI 兼容网关写 length；Anthropic 系写 max_tokens，同一个意思
        return reason in {"length", "max_tokens"}
    usage = getattr(message, "usage_metadata", None) or {}
    output = usage.get("output_tokens")
    return isinstance(output, int) and max_tokens > 0 and output >= max_tokens


def _squash(text: str) -> str:
    return re.sub(r"\s+", "", text or "")


def _same_content(left: str, right: str) -> bool:
    """两段正文是否实质相同：续写换了不新内容，接着试也只是同样的截断。"""
    a, b = _squash(left), _squash(right)
    if not a or not b:
        return a == b
    return a == b or a.startswith(b) or b.startswith(a)


def continue_if_truncated(
    agent: Any,
    messages: list[Any],
    settings: Settings,
    config: dict[str, Any],
    known_ids: set[str] | None = None,
) -> tuple[list[Any], list[Any], int, bool]:
    """末条 AI 消息被截断时自动续写，把半截任务续完（兜底，不是主要机制）。

    截断的典型形态是"正文完整 + tool_calls 为空"：网关把不完整的工具调用整个丢弃，
    框架便把它当成最终回答正常收轮——用户看到任务做一半停了，日志里却什么都没有。

    根因（2026-10-29 实测）：网关默认 ``reasoning_effort=xhigh``，遇到语义矛盾的问题
    会把整个 ``max_tokens`` 烧进思考链。**源头修法是 ``REASONING_EFFORT=medium``**
    （见 config.reasoning_effort）；这里只是"万一还截断"的兜底：
    续写若原地打转（正文与上次实质相同），下一次改「收尾」提示，
    至少给用户一个带缺口的结论，而不是又一份半截计划。

    续写**只发提示本身**：上下文由 thread state 提供，重发全量既白烧 token，
    没有 id 的消息还会被 ``add_messages`` 复制一份。

    返回 ``(最新全量消息, 本次续写新增的消息, 续写次数, 是否仍以截断收尾)``；
    续写失败时沿用已有结果，不抛错。
    """
    known = set(known_ids or ())
    still = truncated_response(_last_ai(messages), settings.max_tokens)
    if not settings.continue_on_truncation or settings.max_continues <= 0:
        return messages, [], 0, still

    continues = 0
    stalled = False
    extra: list[Any] = []
    previous = _last_answer(messages)
    while still and continues < settings.max_continues:
        continues += 1
        # 最后一次、或上一次原地打转 → 改成收尾，别再把预算烧在同一个死循环上
        wrap_up = stalled or continues >= settings.max_continues
        prompt_text = _WRAPUP_PROMPT if wrap_up else _CONTINUE_PROMPT
        logger.warning(
            "输出被 max_tokens=%d 截断，%s（第 %d/%d 次）",
            settings.max_tokens,
            "改发「收尾」提示" if wrap_up else "自动补发「继续」",
            continues,
            settings.max_continues,
        )
        prompt = HumanMessage(
            content=prompt_text,
            id=new_message_id(),
            additional_kwargs={"lc_source": CONTINUE_SOURCE},
        )
        try:
            result = agent.invoke({"messages": [prompt]}, config=config)
        except Exception as exc:  # noqa: BLE001 - 续写失败不该吞掉已有结果
            logger.warning("自动续写失败，沿用截断前的回答：%s", exc)
            return messages, extra, continues, True
        messages = list(result.get("messages") or messages)
        fresh = take_new(messages, known)
        known.update(message.id for message in fresh if getattr(message, "id", None))
        extra.extend(fresh)
        still = truncated_response(_last_ai(messages), settings.max_tokens)
        if not still:
            break
        current = _last_answer(messages)
        if _same_content(previous, current):
            if wrap_up:  # 收尾也还是原地打转，不必再来一次
                logger.warning("收尾续写仍没有新内容，停止重试")
                break
            stalled = True
            logger.warning("续写没有产生新内容，下一次改用「收尾」提示")
        else:
            stalled = False
        previous = current
    return messages, extra, continues, still


def _revision_prompt(emits: dict[str, Any]) -> str:
    items = "、".join(f"{key}（{_display(value)}）" for key, value in list(emits.items())[:10])
    return (
        "【格式返工】你登记了计算结果，但正文里一个都没有引用，这次核对无法生效。\n"
        f"已登记：{items}\n"
        "请重写回答：把正文里对应的数字改写成 [[名字]]（例如 [[total]]），**不要手写数字本身**；"
        "结论、口径、结构保持不变，不要重新执行代码。"
    )


def _request_revision(
    agent: Any,
    emits: dict[str, Any],
    *,
    config: dict[str, Any],
    known_ids: set[str] | None = None,
    callbacks: Sequence[BaseCallbackHandler] | None = None,
) -> tuple[list[Any], list[Any], str] | None:
    """要求模型按占位符格式重写一次。失败返回 None，调用方沿用首次回答。

    与续写同理：只发返工提示，上下文由 thread state 提供。
    """
    known = set(known_ids or ())
    try:
        result = agent.invoke(
            {
                "messages": [
                    HumanMessage(
                        content=_revision_prompt(emits),
                        id=new_message_id(),
                        additional_kwargs={"lc_source": REVISION_SOURCE},
                    )
                ]
            },
            config=config,
        )
    except Exception as exc:  # noqa: BLE001 - 返工失败不该吞掉已有结果
        logger.warning("格式返工失败，沿用首次回答：%s", exc)
        return None
    messages = result.get("messages", [])
    text = _last_answer(messages)
    if not text:
        return None
    return list(messages), take_new(messages, known), text


def _clip(text: str, limit: int) -> str:
    """轨迹里的问答按上限截断，并标明省略了多少——不静默丢内容。"""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    return text[:limit] + f"…[已省略 {len(text) - limit} 字符]"


def probe_numbers(
    answer: str,
    messages: list[Any] | None,
    *,
    explain_derived: bool = False,
) -> dict[str, object] | None:
    """数字溯源探针：只统计、不拦截、不重试。

    证据取**对话里最近若干条工具输出**，而不是只取本轮：模型能看到历史（history 就是发给它的
    上下文），引用上一轮算出的总额是合法行为。只取本轮会让"复述旧结论"全部变成假警报——
    实测 14 轮里有 5 个未命中属于这类。
    """
    tool_texts = [
        str(getattr(message, "content", ""))
        for message in messages or []
        if getattr(message, "type", "") == "tool"
    ]
    if not tool_texts:
        return None
    try:
        return check_answer(
            answer, tool_texts[-_MAX_EVIDENCE_MESSAGES:], explain_derived=explain_derived
        ).as_dict()
    except Exception as exc:  # noqa: BLE001 - 探针绝不能影响主流程
        logger.warning("数字溯源探针失败（已忽略）：%s", exc)
        return {"error": type(exc).__name__}


def record_turn(
    session: Session,
    turn_id: int,
    question: str,
    *,
    status: str,
    duration_ms: int,
    answer: str = "",
    messages: list[Any] | None = None,
    executions: int = 0,
    error: str | None = None,
    dropped_refs: list[str] | None = None,
    number_check: dict[str, object] | None = None,
    emit_check: dict[str, object] | None = None,
    truncation: dict[str, object] | None = None,
    artifacts: list[str] | None = None,
    stop_reason: str | None = None,
) -> None:
    """把一轮问答写进轨迹——这是"生产轨迹 → 评估资产"的唯一入口。

    没有 question/answer，失败案例只能靠人复述；没有 token，成本无法归因到轮次；
    没有失败分支的记录，"轨迹完整率"就永远到不了 100%。
    """
    limit = session.settings.trace_text_chars
    tokens = summarize_usage(messages)
    payload: dict[str, Any] = {
        "turn_id": turn_id,
        "status": status,
        "model": session.settings.model,
        "question": _clip(question, limit),
        "answer": _clip(answer, limit),
        "tool_calls": summarize_tool_calls(messages),
        "executions": executions,
        "duration_ms": duration_ms,
        "tokens": tokens,
    }
    cost = estimate_cost_usd(
        tokens,
        session.settings.price_input_per_mtok,
        session.settings.price_output_per_mtok,
    )
    if cost is not None:
        payload["cost_usd"] = cost
    if error:
        payload["error"] = error[:300]
    if dropped_refs:
        payload["dropped_refs"] = dropped_refs
    if number_check is not None:
        payload["number_check"] = number_check
    if emit_check is not None:
        payload["emit_check"] = emit_check
    # 逐次调用的 finish_reason/用量：截断是"哪一次调用"的事，只有总量看不出来
    calls = summarize_llm_calls(messages)
    if calls:
        payload["llm_calls"] = calls
    if truncation is not None:
        payload["truncation"] = truncation
    if artifacts:
        # 撞上限的半成品轮次尤其需要：产物留下了，得能从轨迹里查回来
        payload["artifacts"] = artifacts[:20]
    if stop_reason:
        # 为什么停下（recursion_limit / …）。status=incomplete 时与 error 并存：
        # error 是排障原文，stop_reason 是给统计用的枚举
        payload["stop_reason"] = stop_reason
    session.tracer.event("turn", **payload)


def snapshot_artifacts(session: Session) -> dict[Path, float]:
    """记录产物目录当前状态（路径 → mtime），用于识别本轮新增或覆盖的文件。"""
    root = session.directory / "artifacts"
    if not root.exists():
        return {}
    return {path: path.stat().st_mtime for path in root.rglob("*") if path.is_file()}


def changed_artifacts(before: dict[Path, float], after: dict[Path, float]) -> list[Path]:
    return sorted(path for path, mtime in after.items() if before.get(path) != mtime)


# 撞上限的原因 → 给用户看的说明。措辞只陈述宿主事实，不做任何业务推断
_STOP_REASONS = {
    "recursion_limit": (
        "模型在单轮步数上限（{limit} 步 ≈ {calls} 次工具调用）处停下，没来得及写结论"
    ),
}
# 只列这么多个产物名，剩下用"等 N 个"带过——正文里堆 5 个长文件名没人看
_PARTIAL_FILE_NAMES = 3
_PARTIAL_EMITS = 5


def partial_answer(
    *,
    reason: str,
    limit: int,
    executions: int,
    artifacts: Sequence[Path],
    emitted: dict[str, Any],
) -> str:
    """撞上限时由**宿主**拼的收尾说明。

    三条硬约束：
    1. 不是模型回答——全部句子由常量与计数拼成，不含任何业务结论；
    2. 必须说清"已执行几次、产出几个文件"，否则用户以为什么都没做；
    3. **不能说"回复继续"**：``durability="exit"`` 下撞线时 checkpoint 没写，
       thread 里没有这一轮的上下文，回一句"继续"会从零重做。
    """
    headline = _STOP_REASONS.get(reason, "模型在本轮中途停下，没来得及写结论").format(
        limit=limit, calls=max(1, limit // 2)
    )
    lines = [f"【本轮未完成】{headline}。", ""]

    if executions or artifacts:
        done = []
        if executions:
            done.append(f"{executions} 次执行")
        if artifacts:
            done.append(f"{len(artifacts)} 个文件")
        lines.append(f"已完成 {'、'.join(done)}。")
        if artifacts:
            names = "、".join(path.name for path in artifacts[:_PARTIAL_FILE_NAMES])
            more = f" 等 {len(artifacts)} 个" if len(artifacts) > _PARTIAL_FILE_NAMES else ""
            lines.append(f"产物：{names}{more}")
    else:
        lines.append("这一轮还没产出任何执行结果。")

    if emitted:
        shown = "、".join(f"{key}={_display(value)}" for key, value in list(emitted.items())[:_PARTIAL_EMITS])
        lines.append(f"代码登记的值：{shown}")

    lines += ["", "本轮的分析过程没有被保存，建议把问题拆成更小的步骤重新提问。"]
    return "\n".join(lines).strip()


def execute_turn(
    session: Session,
    agent: Any,
    question: str,
    *,
    callbacks: Sequence[BaseCallbackHandler] | None = None,
    on_wait: Callable[[Any], None] | None = None,
) -> TurnOutcome:
    # 先确保有容器：池可能满，排队发生在写历史之前，避免把半截问题留在 context 里
    session.turn_seq += 1
    turn_id = session.turn_seq
    turn_started = time.perf_counter()

    def turn_ms() -> int:
        return int((time.perf_counter() - turn_started) * 1000)

    queued_at = time.perf_counter()
    try:
        session.ensure_runtime(on_wait=on_wait)
    except (SandboxUnavailable, LeaseTimeout) as exc:
        error = f"沙箱不可用：{exc}"
        record_turn(
            session, turn_id, question, status="sandbox_unavailable", duration_ms=turn_ms(), error=error
        )
        return TurnOutcome(
            error=error,
            hint="稍后重试；若持续出现，检查 Docker 是否运行，并看 /api/health/detail 的 pool 指标。",
            elapsed_s=round(time.perf_counter() - queued_at, 2),
        )

    # 上下文由 thread state 提供：先只读一次，拿窗口内的消息（用于算"删谁"和"新增了什么"）
    config: dict[str, Any] = {
        "recursion_limit": session.settings.max_steps,
        "callbacks": list(callbacks or []),
        "configurable": {"thread_id": session.thread_id or session.session_id},
    }
    state_messages = thread_messages(agent, config)
    known_ids = {message.id for message in state_messages if getattr(message, "id", None)}

    note = session.attachment_note()
    human = HumanMessage(content=(note + question) if note else question, id=new_message_id())

    # 窗口裁到最近 N 轮。**本轮问题还没进 state，所以保留轮数要减 1**，
    # 否则实际上下文变成 N+1 轮（原实现是"先 append 再裁到 N 轮"，含本轮）。
    prune_ids = thread_prune_ids(
        state_messages,
        max(1, session.settings.history_turns - 1),
        is_boundary=is_real_turn_start,
    )
    # 技能正文只服务本轮：下一轮开头删掉，否则每轮一份、几百上千 token 常驻
    prune_ids += [message.id for message in state_messages if _is_pinned_skill(message) and message.id]
    # 上一轮失败/中断留下的提问（如果确实落进了 thread 才删；RemoveMessage 指向不存在的
    # id 会抛 ValueError，所以必须先与当前 state 求交）
    prune_ids += [item for item in session.pending_removal_ids if item in known_ids]
    session.pending_removal_ids.clear()

    # 老会话首次对话：把落盘的历史播种进 thread，只播种一次
    seeded = session.seed_messages() if not state_messages else []
    known_ids.update(message.id for message in seeded if getattr(message, "id", None))

    payload: dict[str, Any] = {
        "messages": [RemoveMessage(id=item) for item in dict.fromkeys(prune_ids)] + seeded + [human]
    }
    pinned = skills_to_pin(session, question)
    if pinned:
        payload["pinned_skills"] = pinned

    executions_before = int(session.runtime.stats["executions"])
    artifacts_before = snapshot_artifacts(session)
    # 本轮登记值只对本轮有效：不清空会让上一轮的旧值继续参与校验
    runtime_emits = getattr(session.runtime, "emits", None)
    if runtime_emits is not None:
        runtime_emits.clear()
    started = time.perf_counter()

    def elapsed() -> float:
        return round(time.perf_counter() - started, 2)

    try:
        result = agent.invoke(payload, config=config, durability=session.settings.checkpoint_durability)
    except KeyboardInterrupt:
        # 本轮没跑完，别把半截问题留在**上下文**里：记下 id，下一轮开头顺手删。
        # 但提问本身要进回看（messages=[human]），否则这轮在左侧栏直接消失（turns=0）
        session.pending_removal_ids.append(human.id)
        record_turn(session, turn_id, question, status="interrupted", duration_ms=turn_ms())
        return TurnOutcome(
            error="已中断本轮", interrupted=True, elapsed_s=elapsed(), messages=[human]
        )
    except GraphRecursionError as exc:
        # 撞步数上限：不是死循环也不是故障，是任务本身太长（一次工具调用吃 2 个超级步）。
        # **不能**在这里再 invoke 一次让模型收尾：durability="exit" 下撞线时 checkpoint
        # 没写，thread 里没有这一轮的上下文，重跑等于从零再来一遍、还可能立刻再撞一次。
        session.pending_removal_ids.append(human.id)
        executions = int(session.runtime.stats["executions"]) - executions_before
        artifacts = changed_artifacts(artifacts_before, snapshot_artifacts(session))
        emitted = dict(getattr(session.runtime, "emits", {}) or {})
        text = partial_answer(
            reason="recursion_limit",
            limit=session.settings.max_steps,
            executions=executions,
            artifacts=artifacts,
            emitted=emitted,
        )
        logger.warning(
            "本轮撞上步数上限 %d：%d 次执行、%d 个产物，已按「未完成」收尾",
            session.settings.max_steps,
            executions,
            len(artifacts),
        )
        record_turn(
            session,
            turn_id,
            question,
            status="incomplete",
            duration_ms=turn_ms(),
            answer=text,
            messages=[human],
            executions=executions,
            artifacts=[path.name for path in artifacts],
            stop_reason="recursion_limit",
            # error 留原文供排障；统计看 stop_reason，不看 status=="error"
            error=f"{type(exc).__name__}: {str(exc)[:300]}",
        )
        return TurnOutcome(
            answer=text,
            executions=executions,
            artifacts=artifacts,
            elapsed_s=elapsed(),
            incomplete=True,
            incomplete_reason="recursion_limit",
            hint=(
                f"单轮步数上限 {session.settings.max_steps} 用尽：把问题拆小，"
                "或调大 SANDBOX_AGENT_MAX_STEPS（一次工具调用约 2 步）"
            ),
            messages=[human],
        )
    except Exception as exc:  # noqa: BLE001 - 单轮失败不应终止会话
        session.pending_removal_ids.append(human.id)
        error = f"{type(exc).__name__}: {str(exc)[:300]}"
        record_turn(
            session,
            turn_id,
            question,
            status="error",
            duration_ms=turn_ms(),
            error=error,
            # 失败轮也要能复盘：补上执行次数（之前记成 0，直接误导）
            executions=int(session.runtime.stats["executions"]) - executions_before,
            messages=[human],
        )
        return TurnOutcome(
            error=error,
            hint=explain_model_error(exc),
            elapsed_s=elapsed(),
            messages=[human],
        )

    messages = list(result.get("messages", []))
    new_messages = take_new(messages, known_ids)
    # 截断守卫要在取回答之前跑：续写出来的内容才是本轮最终答复
    after_turn_ids = known_ids | {message.id for message in new_messages if getattr(message, "id", None)}
    messages, extra, continues, truncated = continue_if_truncated(
        agent, messages, session.settings, config, after_turn_ids
    )
    new_messages += extra

    answer = _last_answer(messages)

    artifacts_after = snapshot_artifacts(session)
    artifacts = changed_artifacts(artifacts_before, artifacts_after)

    # 图必须在"本轮确实产出了这个文件"的前提下才允许被引用。用会话全集而不是本轮新增，
    # 否则跨轮引用上一轮生成的图会被误删。
    root = session.directory / "artifacts"
    available = {path.relative_to(root).as_posix() for path in artifacts_after}
    cleaned, dropped = prune_chart_refs(answer, available)
    if dropped and not cleaned.strip():
        # 整条回答只有失效引用：把原文交给前端（它会显示"缺失"），也不要发一条空消息
        cleaned = answer
    if dropped:
        logger.warning("本轮清掉 %d 处不存在的产物引用：%s", len(dropped), ", ".join(dropped))

    # 回填登记值：把 [[名字]] 换成代码算出的值，并核对旁边写的数字是否自相矛盾
    emitted = dict(getattr(session.runtime, "emits", {}) or {})
    resolved = resolve_refs(cleaned, emitted)

    # 格式返工：登记了结果却一个字都没引用，等于放弃了这次核对。只返工一次。
    rewrites = 0
    if emitted and resolved.replaced == 0 and session.settings.emit_rewrite:
        revised = _request_revision(
            agent,
            emitted,
            config=config,
            known_ids=after_turn_ids
            | {message.id for message in new_messages if getattr(message, "id", None)},
            callbacks=callbacks,
        )
        if revised is not None:
            _retry_messages, extra, revised_text = revised
            new_messages = [*new_messages, *extra]
            cleaned = revised_text
            resolved = resolve_refs(cleaned, emitted)
            rewrites = 1

    if resolved.mismatched:
        logger.warning("登记值与文中数字不一致：%s", "；".join(resolved.mismatched))
    if resolved.missing:
        logger.warning("回答引用了未登记的名字：%s", ", ".join(resolved.missing))
    cleaned = resolved.text
    if truncated:
        # 续写用尽仍被截断：正文附提示，用户知道该回一句「继续」，不必猜是不是坏了
        logger.warning("自动续写 %d 次后仍以截断收尾，正文已附提示", continues)
        cleaned = f"{cleaned}\n\n{_TRUNCATION_NOTE}".strip()

    executions = int(session.runtime.stats["executions"]) - executions_before
    # 耗时在探针之前定格：探针是观测成本，不该算进用户体验到的延迟
    duration_ms = turn_ms()
    number_check = (
        # 证据池取"模型实际看到的窗口"，不再取内存里的全量历史（来源变了，命中率会略降）
        probe_numbers(cleaned, messages, explain_derived=session.settings.number_check_derived)
        if session.settings.number_check
        else None
    )
    record_turn(
        session,
        turn_id,
        question,
        status="ok",
        duration_ms=duration_ms,
        answer=cleaned,
        messages=new_messages,
        executions=executions,
        dropped_refs=dropped,
        number_check=number_check,
        emit_check=(
            {"emitted": len(emitted), "rewrites": rewrites, **resolved.as_dict()}
            if emitted
            else None
        ),
        truncation=(
            {"continues": continues, "resolved": not truncated} if (continues or truncated) else None
        ),
    )
    return TurnOutcome(
        answer=cleaned,
        executions=executions,
        elapsed_s=elapsed(),
        artifacts=artifacts,
        dropped_refs=dropped,
        rewrites=rewrites,
        continues=continues,
        truncated=truncated,
        # 技能正文不落盘、不进回看：它是本轮的临时口径，不是对话内容
        messages=[message for message in new_messages if not _is_pinned_skill(message)],
    )
