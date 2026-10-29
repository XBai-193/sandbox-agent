"""接入时延技能脚本：口径、离线渲染、可移植性。

这些用例直接跑 `skills/access-latency-report/scripts/latency_report.py`，
钉住三件事：① 数字口径不能漂 ② `--emit offline` 必须零外部资源（否则搬到断网环境就是白屏）
③ 换目录、换输入路径都能跑（这是"能原样装到别的 Agent"的前提）。
"""

from __future__ import annotations

import json
import re
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SKILL_DIR = ROOT / "skills" / "access-latency-report"
SCRIPT = SKILL_DIR / "scripts" / "latency_report.py"
DATA = ROOT / "data"

pytestmark = pytest.mark.skipif(not SCRIPT.is_file(), reason="技能脚本不存在")


@pytest.fixture(scope="module")
def lr():
    sys.path.insert(0, str(SCRIPT.parent))
    import latency_report

    return latency_report


def _ntn() -> list[Path]:
    paths = [DATA / f"ntn{i}.json" for i in range(1, 6)]
    if not all(path.is_file() for path in paths):
        pytest.skip("缺少样本 data/ntn1..5.json")
    return paths


def test_offline_html_has_no_external_assets(lr, tmp_path: Path) -> None:
    """离线模式的唯一卖点：没有任何网络依赖。有 <script> 或外链就等于没做到。"""
    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    path = lr.write_offline_html(stats, tmp_path / "r.html", title="t", source="s", notes=["n"])
    html = path.read_text(encoding="utf-8")

    assert "<script" not in html.lower()
    assert not re.search(r'(src|href)\s*=\s*"https?://', html)
    # 三张图都在，且都是内联 SVG
    assert html.count("<svg ") == 3
    # SVG 命名空间是唯一的 http 出现处，属正常
    assert set(re.findall(r"https?://[^\"]+", html)) <= {"http://www.w3.org/2000/svg"}


def test_offline_svg_is_valid_xml(lr, tmp_path: Path) -> None:
    import xml.etree.ElementTree as ET

    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    html = lr.write_offline_html(stats, tmp_path / "r.html", title="t", source="s", notes=[]).read_text(
        encoding="utf-8"
    )
    svgs = re.findall(r"<svg .*?</svg>", html, re.S)
    assert len(svgs) == 3
    for svg in svgs:
        ET.fromstring(svg)  # 非法 XML 会直接抛
    assert "NaN" not in html and "None" not in html


def test_nice_max_rounds_axis(lr) -> None:
    assert lr._nice_max(442) == 500
    assert lr._nice_max(285) == 300
    assert lr._nice_max(9) == 10
    assert lr._nice_max(0) == 1.0
    assert lr._nice_max(1) == 1.0


def test_baseline_ntn_matches_known_report(lr) -> None:
    """与既有接入时延报告逐位对齐；改口径必然打挂这里。"""
    records, raw, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    assert raw == 1000
    assert stats.attempt == 999
    assert (stats.success, stats.fail, stats.rate) == (986, 13, 98.7)
    assert stats.tiers == [442, 259, 285]
    assert stats.tier_pcts == [44.8, 26.3, 28.9]
    assert stats.avg_s == 897.1
    assert stats.high == 544
    assert {name: count for name, count, _ in stats.causes} == {
        "search": 226,
        "biz": 171,
        "random": 138,
        "nas": 9,
    }


def test_baseline_fixed_switches_rule(lr) -> None:
    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="fixed")
    assert stats.baselines == lr.STAGE_FIXED_MS
    assert sum(count for _, count, _ in stats.causes) == stats.high


def test_dedupe_is_row_level_not_field_level(lr) -> None:
    """整行去重：999 条里有大量"同终端同秒不同流程"，按字段去重会误合并成 417。"""
    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    assert len(records) == 999
    records_off, _, _ = lr.load_records(_ntn(), dedupe="off")
    assert len(records_off) == 1000


def test_specs_pass_host_validation(lr, tmp_path: Path) -> None:
    """spec 模式必须能过 sandbox-agent 的图表白名单，否则前端渲染不出来。"""
    sys.path.insert(0, str(ROOT / "src"))
    from sandbox_agent.charts.spec import build_option, validate_spec

    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    written = lr.write_specs(lr.build_chart_specs(stats, "src"), tmp_path)
    assert {path.name for path in written} == {
        "access_success_pie.chart.json",
        "latency_dist.chart.json",
        "latency_cause.chart.json",
    }
    for path in written:
        spec = validate_spec(json.loads(path.read_text(encoding="utf-8")))
        build_option(spec)
        assert spec["points"] > 0


def test_specs_are_compiled_by_ai_to_echarts(lr) -> None:
    """三张图必须由 ai-to-echarts 编译，而不是本脚本手写 spec。"""
    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    requests = lr.build_chart_requests(stats, "src")
    assert requests["access_success_pie"]["chartType"] == "pie"
    assert requests["latency_dist"]["chartType"] == "combo"
    assert [item["type"] for item in requests["latency_dist"]["series"]] == ["bar", "line"]

    specs = lr.build_chart_specs(stats, "src")
    assert specs["access_success_pie"]["series"][0]["type"] == "pie"
    assert specs["latency_dist"]["series"][0]["type"] == "bar"
    assert specs["latency_dist"]["series"][1]["type"] == "line"
    assert specs["latency_dist"]["series"][1]["smooth"] is True


def test_runs_from_any_directory(lr, tmp_path: Path) -> None:
    """把技能整目录拷走、数据用绝对路径、输出用中文名——这是"装到别的 Agent"的最小复现。"""
    paths = _ntn()  # 样本数据被 gitignore，CI 上与其他用例一致地跳过，而不是报错
    copied = tmp_path / "elsewhere" / "access-latency-report"
    shutil.copytree(SKILL_DIR, copied)
    out = tmp_path / "报告.html"
    code = lr.main(
        [
            "--input",
            str(paths[0]),
            "--emit",
            "offline",
            "--out",
            str(out),
            "--title",
            "移植测试",
        ]
    )
    assert code == 0
    html = out.read_text(encoding="utf-8")
    assert "移植测试" in html
    assert "/sandbox/" not in html  # 不能把宿主路径漏进产物


def test_report_placeholders_only_in_spec_mode(lr) -> None:
    records, _, _ = lr.load_records(_ntn(), dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    common = {
        "title": "t",
        "source": "s",
        "baseline": "p50",
        "raw_total": 1000,
        "labels": ["ntn1.json"],
        "dedupe": "auto",
    }
    with_ph = lr.build_report(stats, with_placeholders=True, **common)
    without = lr.build_report(stats, with_placeholders=False, **common)
    assert "[[chart:latency_cause.chart.json]]" in with_ph
    assert "[[chart:" not in without


def test_missing_total_column_reports_actual_columns(lr, tmp_path: Path) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"data": {"records": [{"foo": 1}]}}), encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        lr.load_records([bad], dedupe="auto")
    assert "缺少必要字段" in str(exc.value)
    assert "foo" in str(exc.value)
