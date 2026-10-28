"""技能：把「方法」做成数据，用 deepagents 的 SkillsMiddleware 做渐进披露。

为什么用外部中间件而不是自己写：技能机制的关键不在"读文件"，而在
① 只把 name/description 注入系统提示（省 token）② 模型自己决定何时读全文
③ 同一份 SKILL.md 能被别的 agent 产品直接复用。这三件事 deepagents 已经
按 Agent Skills 规范实现好了，自己重写只会得到一份不兼容的私有格式。

本模块只负责三件事：
- 把 ``skills_dir`` 挂成 ``SkillsMiddleware`` 的只读后端（技能的"发现"）；
- 给每轮提问做一遍关键词匹配，用于 pinned_skills 的确定性兜底；
- 给工具层提供脚本科目的安全解析（技能名 + scripts/ 白名单）。
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .config import Settings

logger = logging.getLogger(__name__)

SKILL_FILE = "SKILL.md"
# 与 Agent Skills 规范一致：小写字母数字 + 连字符，且必须等于父目录名
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)\r?\n---[ \t]*\r?\n", re.S)
_KEYWORD_SPLIT_RE = re.compile(r"[,，、;；]+")

# 传给 SkillsMiddleware 的提示模板：必须保留三个槽位，否则中间件构造期直接 ValueError。
# 中文重写是刻意的——默认模板讲的是「web-research / 量子计算」这类例子，
# 与我们的数据沙箱语境不符，模型容易把技能当成"联网搜索"。
SKILLS_SYSTEM_PROMPT_ZH = """\
## 技能（Skills）

你的技能库里存放着经过验证的领域方法论。这里只列出技能名与用途，正文按需读取。

{skills_locations}{skills_load_warnings}

**可用技能：**

{skills_list}

**用法（渐进披露）：**

1. **判断是否适用**：用户的任务命中了某个技能的用途时，才去读它
2. **读完整说明**：用 `read_file` 读技能列表里给出的路径，**必须传 `limit=1000`**
   （默认 100 行不够，技能正文通常更长）
3. **照做**：技能正文里的命令、参数、口径都要照抄执行，不要凭经验改写
4. **按需读附件**：正文里引用的 references/ 文件同样用 `read_file` 读

**本环境的额外约定（技能作者已知，你也必须遵守）：**

- 数据文件在 `/sandbox/data`，**不能用 `read_file` 读**——请在 `run_python` 里用 pandas
  读，或直接用 `inspect_data_file` 看结构。`read_file` 只能读 `/skills/` 下的技能文件。
- 技能自带的脚本用 `run_skill_script(技能名, 脚本名, 参数)` 执行，产物写到 `/sandbox/out`。
- 技能要求"数字只抄脚本输出的 SUMMARY"时，一个字都不要自己算。

**如果用户明确点名了某个技能**（例如「用 access-latency-report 跑一下」），
系统会直接把该技能的正文贴进对话——此时不必再 `read_file`，按正文执行即可。
"""


@dataclass(frozen=True, slots=True)
class SkillMeta:
    """技能的元信息。正文不在这里：正文由中间件按需喂给模型。"""

    name: str
    description: str
    keywords: tuple[str, ...]
    root: Path
    scripts: tuple[str, ...]

    def script_path(self, script: str) -> Path | None:
        """解析 ``scripts/<name>``。任何路径成分都拒绝——这是防穿越的唯一入口。"""
        value = (script or "").strip()
        if not value or "/" in value or "\\" in value or value in {".", ".."}:
            return None
        scripts_root = (self.root / "scripts").resolve()
        target = (scripts_root / value).resolve()
        if not target.is_relative_to(scripts_root) or not target.is_file():
            return None
        return target


def skills_root(settings: Settings) -> Path:
    return Path(settings.skills_dir).expanduser().resolve()


def _split_keywords(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in _KEYWORD_SPLIT_RE.split(value) if part.strip())


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """极简 frontmatter 解析：只取顶层 ``key: value`` 与 ``metadata:`` 下的一层缩进。

    刻意不引 YAML：技能是运维手写的资产，支持的语法越少，"看着对、解析成别的东西"
    的坑就越少。``description`` 允许用 ``|`` / ``>`` 起头的折行块，其余字段按单行处理。
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text

    raw = match.group(1)
    meta: dict[str, str] = {}
    lines = raw.splitlines()
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        key, value = key.strip().lower(), value.strip().strip("'\"")

        if value in {"|", ">", "|-", ">-"}:
            # 折行块：一直吃到缩进结束
            block: list[str] = []
            while index < len(lines) and (not lines[index].strip() or lines[index].startswith((" ", "\t"))):
                block.append(lines[index].strip())
                index += 1
            meta[key] = " ".join(part for part in block if part).strip()
            continue

        if not value and key in {"metadata", "annotations"}:
            # 一层嵌套：把 `  keywords: a, b` 收成 `metadata.keywords`
            while index < len(lines) and lines[index].startswith((" ", "\t")):
                nested = lines[index].strip()
                index += 1
                if not nested or ":" not in nested:
                    continue
                nkey, _, nvalue = nested.partition(":")
                meta[f"{key}.{nkey.strip().lower()}"] = nvalue.strip().strip("'\"")
            continue

        if key not in meta:  # 同名键先到先得，避免嵌套块覆盖顶层
            meta[key] = value
    return meta, text[match.end() :]


def _load_skill(directory: Path) -> SkillMeta | None:
    path = directory / SKILL_FILE
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        logger.warning("读取技能失败 %s: %s", path, exc)
        return None

    meta, _body = parse_frontmatter(text)
    name = (meta.get("name") or directory.name).strip()
    if name != directory.name or not SKILL_NAME_RE.match(name):
        # 规范要求 name 必须等于目录名；不满足就不暴露，免得模型按名字读不到文件
        logger.warning("跳过技能 %s：frontmatter 的 name=%r 与目录名不一致或不合规", path, name)
        return None
    description = (meta.get("description") or "").strip()
    if not description:
        # description 是模型判断"要不要用"的唯一依据；空描述等于不可用，宁可不上架
        logger.warning("跳过技能 %s：frontmatter 缺少 description", path)
        return None

    scripts_dir = directory / "scripts"
    scripts = (
        tuple(sorted(p.name for p in scripts_dir.iterdir() if p.is_file())) if scripts_dir.is_dir() else ()
    )
    return SkillMeta(
        name=name,
        description=description,
        keywords=_split_keywords(meta.get("metadata.keywords", "") or meta.get("keywords", "")),
        root=directory,
        scripts=scripts,
    )


def scan_skills(settings: Settings) -> list[SkillMeta]:
    """扫描技能目录。任何单个技能写坏都只能跳过，绝不能让会话起不来。"""
    root = skills_root(settings)
    if not settings.skills_enabled or not root.is_dir():
        return []
    found: list[SkillMeta] = []
    for directory in sorted(root.iterdir()):
        if not directory.is_dir():
            continue
        try:
            skill = _load_skill(directory)
        except Exception as exc:  # noqa: BLE001 - 技能是数据，坏一个不该影响全局
            logger.warning("解析技能失败 %s: %s", directory, exc)
            continue
        if skill is not None:
            found.append(skill)
    return found


def get_skill(settings: Settings, name: str) -> SkillMeta | None:
    target = (name or "").strip()
    return next((skill for skill in scan_skills(settings) if skill.name == target), None)


def match_skills(question: str, skills: list[SkillMeta], *, limit: int = 2, min_score: int = 3) -> list[SkillMeta]:
    """关键词打分，用于 pinned_skills 的确定性兜底。

    命中名字算 6 分，每个关键词按长度加分（上限 6）。阈值 3 意味着长度 ≥3 的关键词
    单独出现就足够命中——所以关键词要写"口令"级的完整短语（`access-latency-report`
    只登记「接入时延分析」），写成「接入时延」这类宽词会把技能误 pin 进来。
    """
    text = (question or "").lower()
    if not text.strip():
        return []
    scored: list[tuple[int, str, SkillMeta]] = []
    for skill in skills:
        score = 6 if skill.name.lower() in text else 0
        for keyword in skill.keywords:
            lowered = keyword.lower()
            if len(lowered) >= 2 and lowered in text:
                score += min(len(lowered), 6)
        if score >= min_score:
            scored.append((score, skill.name, skill))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [skill for _, _, skill in scored[:limit]]


def build_skills_middleware(settings: Settings) -> list[Any]:
    """组装 SkillsMiddleware；没有技能时返回空列表（不注册任何额外能力）。

    后端只指向 ``skills_dir`` 的父目录，源路径固定 ``/skills/``：中间件只会
    ``ls`` + ``download_files``，不写盘，所以模型的写操作进不了这里。
    """
    if not settings.skills_enabled:
        return []
    root = skills_root(settings)
    if not root.is_dir() or not scan_skills(settings):
        return []

    try:
        from deepagents.backends.filesystem import FilesystemBackend
        from deepagents.middleware.skills import SkillsMiddleware
    except ImportError as exc:  # pragma: no cover - 依赖缺失时要能自解释
        logger.warning("deepagents 不可用，技能功能已禁用：%s", exc)
        return []

    backend = FilesystemBackend(root_dir=str(root.parent), virtual_mode=True)
    return [
        SkillsMiddleware(
            backend=backend,
            sources=["/skills/"],
            system_prompt=SKILLS_SYSTEM_PROMPT_ZH,
        )
    ]
