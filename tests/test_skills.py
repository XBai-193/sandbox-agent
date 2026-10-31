"""技能发现：frontmatter 解析、目录扫描、关键词匹配、中间件装配。

这些用例全都不依赖 Docker，也不依赖 deepagents 的网络能力——技能是数据，
"读不懂就别加载"这件事必须能在纯单测里钉住。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from sandbox_agent.config import Settings
from sandbox_agent.skills import (
    build_skills_middleware,
    match_skills,
    parse_frontmatter,
    scan_skills,
)

SKILL_TEXT = """\
---
name: demo
description: 演示技能：把一堆记录算成一张表
license: MIT
metadata:
  keywords: 演示, 时延, 接入
---
# Demo

正文第一段。
"""


def _write_skill(root: Path, name: str, text: str | None = None) -> Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "SKILL.md").write_text(text if text is not None else SKILL_TEXT.replace("demo", name), encoding="utf-8")
    (directory / "scripts").mkdir(exist_ok=True)
    (directory / "scripts" / "run.py").write_text("print('ok')\n", encoding="utf-8")
    return directory


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        workspace_dir=tmp_path / "workspace",
        skills_dir=tmp_path / "skills",
        **overrides,
    )


def test_frontmatter_parsed_with_nested_keywords() -> None:
    meta, body = parse_frontmatter(SKILL_TEXT)
    assert meta["name"] == "demo"
    assert meta["description"].startswith("演示技能")
    assert meta["metadata.keywords"] == "演示, 时延, 接入"
    assert "---" not in body
    assert body.lstrip().startswith("# Demo")


def test_frontmatter_block_scalar() -> None:
    text = "---\nname: x\ndescription: >\n  第一行\n  第二行\n---\n正文\n"
    meta, body = parse_frontmatter(text)
    assert meta["description"] == "第一行 第二行"
    assert body.strip() == "正文"


def test_scan_reads_scripts(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    skills = scan_skills(settings)
    assert [skill.name for skill in skills] == ["demo"]
    assert skills[0].scripts == ("run.py",)
    assert skills[0].keywords == ("演示", "时延", "接入")


def test_scan_skips_name_mismatch(tmp_path: Path) -> None:
    """规范要求 name 等于父目录名；不满足就不暴露，否则模型按名字读不到文件。"""
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "wrong-dir", SKILL_TEXT)  # name: demo ≠ wrong-dir
    assert scan_skills(settings) == []


def test_scan_skips_broken_skill(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "good")
    broken = settings.skills_dir / "broken"
    broken.mkdir(parents=True)
    (broken / "SKILL.md").write_text("", encoding="utf-8")  # 没有 frontmatter / description
    assert [skill.name for skill in scan_skills(settings)] == ["good"]


def test_scan_missing_dir_is_empty(tmp_path: Path) -> None:
    assert scan_skills(_settings(tmp_path)) == []


def test_disabled_returns_nothing(tmp_path: Path) -> None:
    settings = _settings(tmp_path, skills_enabled=False)
    _write_skill(settings.skills_dir, "demo")
    assert scan_skills(settings) == []
    assert build_skills_middleware(settings) == []


def test_match_hits_keywords(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    skills = scan_skills(settings)
    assert [skill.name for skill in match_skills("帮我做一下接入时延分析", skills)] == ["demo"]
    assert match_skills("画个销售趋势图", skills) == []


def test_match_ranks_by_score(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    other = SKILL_TEXT.replace("name: demo", "name: other").replace("演示, 时延, 接入", "演示一下")
    _write_skill(settings.skills_dir, "other", other)
    skills = scan_skills(settings)
    hits = match_skills("演示一下时延", skills, limit=2)
    assert [skill.name for skill in hits] == ["demo", "other"]  # 同分时按名字排序


def test_middleware_built_only_when_skill_exists(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    assert build_skills_middleware(settings) == []
    _write_skill(settings.skills_dir, "demo")
    middleware = build_skills_middleware(settings)
    assert [type(item).__name__ for item in middleware] == ["SkillsMiddleware"]


def test_script_path_rejects_traversal(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    skill = scan_skills(settings)[0]
    assert skill.script_path("run.py") is not None
    for bad in ("../run.py", "/etc/passwd", "..", "", "sub/run.py"):
        assert skill.script_path(bad) is None


def test_repo_skill_matches_its_own_name() -> None:
    """仓库自带的技能必须能被扫到并且 name 与目录名一致（防止改目录名后静默失效）。"""
    root = Path(__file__).resolve().parents[1] / "skills"
    if not root.is_dir():
        pytest.skip("仓库没有 skills/ 目录")
    settings = Settings(_env_file=None, skills_dir=root)
    names = [skill.name for skill in scan_skills(settings)]
    assert "access-latency-report" in names
    assert "ai-to-echarts" in names


def test_latency_skill_needs_trigger_phrase() -> None:
    """接入时延分析只认「接入时延分析」口令：侧面提问不能把它 pin 进来。

    需求方明确要求：只有 `xxx接入时延分析` / `xxx接入时延分析报告` 才执行本技能。
    这条约束靠两处保证——description（模型判断）与 metadata.keywords（确定性 pin），
    后者一旦被人加回「接入时延」「时延分析」这类宽词，本用例就会红。
    """
    root = Path(__file__).resolve().parents[1] / "skills"
    if not (root / "access-latency-report" / "SKILL.md").is_file():
        pytest.skip("仓库没有 access-latency-report 技能")
    settings = Settings(_env_file=None, skills_dir=root)
    skills = [skill for skill in scan_skills(settings) if skill.name == "access-latency-report"]

    assert [skill.name for skill in match_skills("ntn1-5 接入时延分析", skills)] == ["access-latency-report"]
    assert [skill.name for skill in match_skills("宽演终端接入时延分析报告", skills)] == ["access-latency-report"]
    # 显式点名技能名是既定能力（产品既有约定），不算"误触发"，保留
    assert [skill.name for skill in match_skills("用 access-latency-report 跑一下", skills)] == ["access-latency-report"]

    for side_question in ("这批终端的接入成功率多少", "高时延主要卡在哪个阶段", "接入时延太高了帮我看看"):
        assert match_skills(side_question, skills) == []


def test_skill_description_stays_routing_sized() -> None:
    """description 是每轮都进系统提示的**路由信息**，不是操作规程。

    实测代价（2026-10-30）：338 字的"严格触发口令 + 反例清单"让模型在思考里反复自我推翻，
    同一条口令被重复引用 12 次，直到把输出预算烧光（finish_reason=length、正文 0 字）。
    详规应该写在 SKILL.md 正文里——正文只在命中后才被读取，不占每轮上下文。
    """
    root = Path(__file__).resolve().parents[1] / "skills"
    if not root.is_dir():
        pytest.skip("仓库没有 skills/ 目录")
    settings = Settings(_env_file=None, skills_dir=root)
    for skill in scan_skills(settings):
        assert len(skill.description) <= 240, (
            f"{skill.name} 的 description 有 {len(skill.description)} 字（上限 240）："
            "路由信息写描述，判定细则写正文"
        )


def test_pin_is_recorded_once_per_session(tmp_path: Path) -> None:
    """同一会话不重复 pin：否则每轮注入一份技能全文，历史会被撑爆。"""
    from types import SimpleNamespace

    from sandbox_agent.runner import skills_to_pin

    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    session = SimpleNamespace(settings=settings, pinned_skills=set())

    assert skills_to_pin(session, "帮我做接入时延分析") == ["demo"]
    assert skills_to_pin(session, "接入时延再看一遍") == []  # 已 pin 过
    assert session.pinned_skills == {"demo"}
    assert skills_to_pin(session, "画个销售趋势") == []


def test_agent_system_prompt_lists_skills(tmp_path: Path) -> None:
    """装配之后，系统提示里必须真的出现技能索引——否则模型根本不知道有这个技能。"""
    from types import SimpleNamespace

    from langchain_core.messages import AIMessage, HumanMessage

    from sandbox_agent.agent import build_agent
    from tests.scripted_model import ScriptedChatModel

    settings = _settings(tmp_path)
    _write_skill(settings.skills_dir, "demo")
    captured: dict[str, str] = {}

    class SpyModel(ScriptedChatModel):
        def _generate(self, messages, stop=None, run_manager=None, **kwargs):  # type: ignore[no-untyped-def]
            captured["system"] = str(messages[0].content)
            return super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)

    session = SimpleNamespace(settings=settings, runtime=SimpleNamespace(), pinned_skills=set())
    agent = build_agent(session, model=SpyModel(responses=[AIMessage(content="ok")]))
    # 带 checkpointer 的图必须给 thread_id，否则 langgraph 直接拒绝执行
    agent.invoke(
        {"messages": [HumanMessage(content="hi")]},
        config={"recursion_limit": 5, "configurable": {"thread_id": "t1"}},
    )

    system = captured["system"]
    assert "## 技能（Skills）" in system  # 中间件注入的技能段
    assert "demo" in system  # 技能索引（name）
    assert "演示技能" in system  # description 也进来了
    assert "read_file" in system  # 告诉模型用什么工具读全文
    assert "命中技能必须先" in system or "照抄执行" in system  # SKILL_RULES 已拼接
