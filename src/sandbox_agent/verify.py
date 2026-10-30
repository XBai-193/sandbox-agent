"""答案数字溯源探针：只统计，不拦截。

**为什么先做探针而不是直接拦截**：误杀率未知时，任何自动重试都是拿延迟换不确定的收益。
先把"答案里有多少数字在本轮工具输出中找不到出处"量出来，才知道阈值该定在哪、
噪声主要来自哪类 token（年份？倍数？单位换算？），以及这个校验值不值得进入循环。

三条硬约束：

1. **绝不改变输出**：不改 answer、不触发重试、不抛异常（失败只记一条 error）。
2. **池就是模型看到的证据**：数字池直接从本轮 ToolMessage 取，不另开数据通道——
   模型能引用的只有它看过的东西；另建通道会得到一份"模型没看过但算它有出处"的假证据。
3. **宁可漏报不可误报**：只统计"含小数点或 ≥3 位"的数。一位数几乎必然命中，
   计入只会稀释比例；探针阶段的噪声越低，"未命中"才越值得看。

**为什么要把"派生"单独算一类**：首轮真实数据的 17 个数字里有 2 个未直接命中，
但它们是模型自己的心算——`35.2% + 26.7% = 61.9%`、`992412 / 452493 ≈ 2.2`。
若把它们算作"编造"，这条指标一开始就会有 100% 的误报率，谁也不会看第二次。
所以先尝试用池里的两个数做加/减/乘/除还原，能还原的记为 derived。

**为什么要处理量纲与排版**：14 轮实测里 47 个未命中中，最大的一类是
"元 → 万元"（`144673` 写成 `14.47 万元`），其次是 LaTeX 千分位 `452{,}493`
被正则切成 `452` 和 `493` 两个碎片。这两个都不是模型编造，却会把读数彻底污染，
所以：数字后紧跟「万/亿/千」时同时给出换算候选；抽取前先把 `{,}` 还原成 `,`。
"""

from __future__ import annotations

import re
from bisect import bisect_left
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass

# 前一个字符不能是标识符成分：`v1.2`、`df2` 里的数字不算答案里的数值。
# 注意用的是 ASCII 字符集而不是 \w——`\w` 会把中文算进去，导致 `占35.2%` 匹配不到。
# 第三组是中文量纲词，允许中间有空格（"14.47 万元" 很常见）。
_NUMBER_RE = re.compile(
    r"(?<![A-Za-z0-9_.])(-?\d[\d,]*(?:\.\d+)?(?:[eE][-+]?\d+)?)(%)?(?:\s*(万|亿|千|分钟|小时|秒))?"
)

# 量纲倍率。只认显式写出来的单位词：没有单位就不猜，否则任何数都能被"换算"到池里。
# 「秒/分钟/小时」是给时延类数据用的：证据里是毫秒、答案写秒，是同一件事。
_SCALES = {"万": 1e4, "亿": 1e8, "千": 1e3, "秒": 1e3, "分钟": 6e4, "小时": 3.6e6}


@dataclass(frozen=True, slots=True)
class NumberCheck:
    """一轮问答的数字溯源统计。全字段只读，便于直接写进轨迹。

    ``total == matched + derived + unmatched`` 恒成立；真正需要人工看的是 ``unmatched``。
    """

    total: int
    matched: int
    derived: int
    unmatched: int
    ratio: float
    pool: int
    samples: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, object]:
        return {
            "total": self.total,
            "matched": self.matched,
            "derived": self.derived,
            "unmatched": self.unmatched,
            "ratio": round(self.ratio, 4),
            "pool": self.pool,
            "samples": list(self.samples),
        }


def _tokenize(text: str) -> Iterator[tuple[str, str, str]]:
    """产出 (数字原文, 百分号, 量纲词)。LaTeX 的 `{,}` 先还原成千分位逗号。"""
    for match in _NUMBER_RE.finditer((text or "").replace("{,}", ",")):
        yield match.group(1), match.group(2) or "", match.group(3) or ""


def _to_float(token: str) -> float | None:
    raw = token.rstrip("%").replace(",", "").strip()
    if not raw or raw in {"-", "+"}:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _decimals(token: str) -> int:
    """按答案里的书写精度决定容差：写两位小数就意味着允许 ±0.005 的四舍五入。"""
    body = token.rstrip("%").lstrip("-")
    if "." not in body:
        return 0
    fraction = body.split(".", 1)[1]
    # 科学计数法没有"小数位数"语义，按 0 位处理
    return len(fraction) if fraction.isdigit() else 0


def _candidates(token: str, pct: str, unit: str) -> list[tuple[float, float]]:
    """把一个数值 token 展开成 (值, 容差) 候选。

    - 带量纲：**同时**给原值与换算值。只给换算值会漏判——证据里本来就写「12.90 秒」时，
      拿 12900 去比对 12.90 反而对不上。
    - 带百分号：额外给一个除以 100 的候选（答案写 `35.2%`，stdout 里可能是 `0.352`）；
      反向不做——`0.352` 反推 `35.2` 会让 `3.5` 命中 `350`，误报远多于收益。
    """
    value = _to_float(token)
    if value is None:
        return []
    tolerance = 0.5 * (10 ** -_decimals(token))
    candidates: list[tuple[float, float]] = [(value, tolerance)]
    scale = _SCALES.get(unit)
    if scale:
        candidates.append((value * scale, tolerance * scale))
    if pct:
        candidates.append((value / 100, tolerance / 100))
    return candidates


def _is_meaningful(token: str) -> bool:
    body = token.rstrip("%").lstrip("-").replace(",", "")
    if "." in body or "e" in body.lower():
        return True
    return len(body) >= 3


def extract_numbers(text: str, *, meaningful_only: bool = True) -> list[str]:
    """抽出文本里的数值 token，保留单位与百分号写法（便于人工核对样本）。"""
    tokens = [f"{raw}{unit}{pct}" for raw, pct, unit in _tokenize(text)]
    return [token for token in tokens if _is_meaningful(token)] if meaningful_only else tokens


def _pool(evidence: Iterable[str]) -> list[float]:
    """证据里的全部数值，去重后升序——升序是为了用二分而不是全表扫描。

    带量纲的**同时**存原值与换算值：证据里写 `14.47 万`、答案写 `14.47`（或反过来）
    都应该算对得上。这里放宽的代价只是少报，不会把编造洗白。
    """
    values: set[float] = set()
    for chunk in evidence:
        for raw, _pct, unit in _tokenize(chunk):
            value = _to_float(raw)
            if value is None:
                continue
            values.add(value)
            scale = _SCALES.get(unit)
            if scale:
                values.add(value * scale)
    return sorted(values)


def _hit(value: float, tolerance: float, pool: Sequence[float]) -> bool:
    if not pool:
        return False
    index = bisect_left(pool, value)
    for position in (index - 1, index):
        if 0 <= position < len(pool) and abs(pool[position] - value) <= tolerance:
            return True
    return False


def _nearby(pool: Sequence[float], target: float) -> list[float]:
    """池里最接近 target 的两三个数（升序表，二分定位）。"""
    index = bisect_left(pool, target)
    return [pool[pos] for pos in (index - 1, index, index + 1) if 0 <= pos < len(pool)]


def _is_ratio_of(numerator: float, value: float, tolerance: float, pool: Sequence[float]) -> bool:
    """池里有没有分母 b，使 ``numerator / b ≈ value``。

    不能反过来"算出商再拿去比池里的数"：商的量级和答案差几个数量级，
    用答案的绝对容差去比商会严到几乎不可能命中（2.2 反推分母 451096 时，
    池里的 452493 会被判成相差 1397）。所以先定位分母再验算比值。
    """
    target = numerator / value
    return any(
        candidate and abs(numerator / candidate - value) <= tolerance
        for candidate in _nearby(pool, target)
    )


def _is_product_of(factor: float, value: float, tolerance: float, pool: Sequence[float]) -> bool:
    if not factor:
        return False
    target = value / factor
    return any(abs(factor * candidate - value) <= tolerance for candidate in _nearby(pool, target))


def _is_derived(value: float, tolerance: float, pool: Sequence[float]) -> bool:
    """这个数能否由池里两个数经一次四则运算还原？——用于识别模型的"心算"。

    只做两数运算：三项求和也能还原，但组合数会失控；而且探针宁可漏判
    （把它算成可疑）也不能把编造错判成心算。
    """
    if len(pool) < 2:
        return False
    for other in pool:
        if other == value:
            continue
        # 和 / 差：量级一致，直接用答案的绝对容差即可
        if _hit(value - other, tolerance, pool) or _hit(other - value, tolerance, pool):
            return True
        if other and value and _is_ratio_of(other, value, tolerance, pool):
            return True
        if value and _is_product_of(other, value, tolerance, pool):
            return True
    return False


def _chunk_pools(evidence: Iterable[str]) -> list[list[float]]:
    """按"每一条工具输出"切分子池。

    派生检测的偶合概率随池大小平方增长：把 222 个数混在一起，两两四则接近 5 万种组合，
    几乎任何编造的数都能被"还原"出来（实测 77% 的人工编造被这样洗白）。
    而模型的真实心算（`35.2 + 26.7 = 61.9`）总是发生在**同一次计算的输出内部**，
    所以把派生限定在单个子池里，既留住心算、又把偶合压回可接受范围。
    """
    chunks: list[list[float]] = []
    for chunk in evidence:
        values = _pool([chunk]) if chunk else []
        if values:
            chunks.append(values)
    return chunks


def _is_derived_in(value: float, tolerance: float, chunks: Sequence[Sequence[float]]) -> bool:
    return any(_is_derived(value, tolerance, chunk) for chunk in chunks)


def check_answer(
    answer: str,
    evidence: Iterable[str],
    *,
    max_samples: int = 5,
    explain_derived: bool = False,
) -> NumberCheck:
    """比对答案里的数值与证据里的数值，返回统计结果。不修改任何输入。

    **命中**用全池（引用上一轮算出的数字是合法行为），**派生解释**只在单条工具输出内部找关系。

    ``explain_derived`` 控制是否用「两数四则运算」去解释没命中的数。这是**召回与精度的取舍开关**：

    - **开着 + 合并池**：心算（`61.9%` = 35.2 + 26.7）被认成合法、可疑率降到 0，
      但 222 个数的全域两两四则足以覆盖很大一片取值，**77% 的人工编造被一起洗白**。
    - **开着 + 分段池**：派生只允许在同一份工具输出内部成立，偶合大幅减少。
    - **关掉**：心算进 samples，可疑率回升，但编造 100% 检出。

    探针的定位是"给人看的线索"而不是自动裁判：漏报会让人以为没问题，误报只是多看一眼。
    """
    chunks = _chunk_pools(evidence)
    pool = sorted({value for chunk in chunks for value in chunk})

    suspicious: list[str] = []
    matched = 0
    derived = 0
    total = 0
    for raw, pct, unit in _tokenize(answer):
        display = f"{raw}{unit}{pct}"
        if not _is_meaningful(display):
            continue
        total += 1
        candidates = _candidates(raw, pct, unit)
        if candidates and any(_hit(value, tolerance, pool) for value, tolerance in candidates):
            matched += 1
            continue
        if explain_derived and candidates and any(
            _is_derived_in(value, tolerance, chunks) for value, tolerance in candidates
        ):
            derived += 1
            continue
        suspicious.append(display)

    samples: list[str] = []
    for token in suspicious:
        if token not in samples:
            samples.append(token)
        if len(samples) >= max_samples:
            break

    return NumberCheck(
        total=total,
        matched=matched,
        derived=derived,
        unmatched=len(suspicious),
        ratio=len(suspicious) / total if total else 0.0,
        pool=len(pool),
        samples=tuple(samples),
    )


# ---------------------------------------------------------------- 登记值回填

# 只认 emit 名字，且必须排除 [[chart:xxx]] —— 那是产物占位符，由 prune_chart_refs 处理。
# 名字类用排除法而不是 [A-Za-z0-9_]+ 白名单：模型在中文语境里自发用中文起名
# （实测 2026-10-30 小米财报会话 44 个键全中文），而 emit 侧 parse_emits 的 key 本就
# 不限字符集——白名单会把中文占位符整个跳过：不替换、不报 missing，回填静默失效。
# 排除 `[`/`]`/`:`/空白：前两个防嵌套，`:` 与负前瞻一起双保险挡住 chart: 引用，
# 空白保持"名字是紧凑 token"语义（[[总 收入]] 不匹配，与旧版 ASCII 行为一致）。
_REF = re.compile(r"\[\[\s*(?!(?:chart|artifact)\s*:)\s*([^\[\]:\s]+)\s*\]\]")


@dataclass(frozen=True, slots=True)
class ResolveReport:
    """回填结果。``text`` 是给用户看的最终正文。"""

    text: str
    replaced: int
    missing: tuple[str, ...] = ()
    mismatched: tuple[str, ...] = ()

    @property
    def clean(self) -> bool:
        return not self.missing and not self.mismatched

    def as_dict(self) -> dict[str, object]:
        return {
            "replaced": self.replaced,
            "missing": list(self.missing),
            "mismatched": list(self.mismatched),
        }


def _display(value: object) -> str:
    """登记值转文本：整数加千分位、浮点最多两位小数，避免把表格写成 35.244832%。"""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, int):
        return f"{value:,}"
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
            return str(value)
        if abs(value) < 1:
            # 千分位+两位小数会把 0.352 压成 0.35，小比例要按小数位保留
            return f"{value:.4f}".rstrip("0").rstrip(".") or "0"
        text = f"{value:,.2f}".rstrip("0").rstrip(".")
        return text or "0"
    return str(value)


_TIGHT_LITERAL = re.compile(
    r"(\d[\d,]*(?:\.\d+)?)\s*(?:万|亿|千|分钟|小时|秒)?元?\s*[（(：:，,]?\s*$"
)


def _nearest_number(text: str, start: int, end: int, window: int = 12) -> str | None:
    """占位符**紧邻**的字面值，没有就返回 None。

    只认紧邻是刻意的：模型正确使用占位符时，那里本来就没有数字（数字已被占位符替换），
    放宽到"前面最近的数字"只会抓到别的指标——实测一轮误报 5 条，全是把「2024 年」
    「排名列的 1」「1.32 倍」当成这个占位符的字面值。
    """
    left = text[max(0, start - window) : start]
    match = _TIGHT_LITERAL.search(left)
    return match.group(0).strip() if match else None


def _consistent(token: str, value: object, rel: float = 0.01) -> bool:
    """字面值是否与登记值一致。1% 相对容差覆盖四舍五入与「元 / 万元」换算误差。"""
    if not isinstance(value, (int, float)):
        return True
    target = float(value)
    for candidate, tolerance in _candidates(token, "", ""):
        if abs(candidate - target) <= max(tolerance, abs(target) * rel):
            return True
    # 字面值可能是带量纲的（"281.58 万"），单独再试一次
    match = _NUMBER_RE.search(token)
    if match:
        unit = match.group(3) or ""
        for candidate, tolerance in _candidates(match.group(1), "", unit):
            if abs(candidate - target) <= max(tolerance, abs(target) * rel):
                return True
    return False


def resolve_refs(answer: str, emits: dict[str, object], *, window: int = 40) -> ResolveReport:
    """把 ``[[名字]]`` 换成登记值，并核对旁边写的数字是否自相矛盾。

    这是"值由代码算出、模型只起名字"的兑现环节：模型可以写错字面值，但只要它挂了占位符，
    宿主就用登记值覆盖，并且能指出"你旁边写的那个数和登记值不一致"。

    ``missing`` 是引用了但没登记的名字——保留原样，让前端或人看见"这里本该有个校验"。
    """
    if not answer or "[[" not in answer:
        return ResolveReport(text=answer, replaced=0)

    missing: list[str] = []
    mismatched: list[str] = []
    pieces: list[str] = []
    cursor = 0
    replaced = 0

    for match in _REF.finditer(answer):
        key = match.group(1)
        pieces.append(answer[cursor : match.start()])
        cursor = match.end()

        if key not in emits:
            missing.append(key)
            pieces.append(match.group(0))
            continue

        value = emits[key]
        # 占位符后面紧跟 %，而登记的是小于 1 的比例：按百分比显示，避免「0.35%」这种错
        if (
            isinstance(value, (int, float))
            and 0 < abs(float(value)) <= 1
            and answer[match.end() : match.end() + 1] == "%"
        ):
            value = float(value) * 100
        literal = _nearest_number(answer, match.start(), match.end(), window)
        if literal is not None and not _consistent(literal, value):
            mismatched.append(f"{key}: 文中写 {literal}，登记值 {_display(value)}")

        pieces.append(_display(value))
        replaced += 1
    pieces.append(answer[cursor:])

    return ResolveReport(
        text="".join(pieces),
        replaced=replaced,
        missing=tuple(dict.fromkeys(missing)),
        mismatched=tuple(mismatched),
    )
