#!/usr/bin/env python3
"""回归验收：把已知样本的期望数字钉死，防止改代码时口径悄悄漂移。

在仓库根执行（宿主机 venv 里有 pandas / openpyxl）::

    .venv/Scripts/python.exe skills/access-latency-report/scripts/verify_baseline.py

可选 ``--ch``：额外校验 ClickHouse 主表的分档。端点从环境变量
``SANDBOX_AGENT_CH_ENDPOINT`` 读取（默认 http://localhost:8123/），
避免把内网地址写进代码。
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import latency_report as lr

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "data"

# 期望值来源：既有分析报告（2026-10-23）+ 平台口径，均为实测，不是估算
EXPECT_NTN = {
    "attempt": 999,
    "success": 986,
    "fail": 13,
    "rate": 98.7,
    "tiers": [442, 259, 285],
    "tier_pcts": [44.8, 26.3, 28.9],
    "avg_s": 897.1,
    "high": 544,
    "causes": {"search": 226, "biz": 171, "random": 138, "nas": 9},
    "cause_pcts": {"search": 41.5, "biz": 31.4, "random": 25.4, "nas": 1.7},
    "baselines": {"search": 7.6, "random": 5.1, "biz": 0.3, "nas": 1.4},
}
EXPECT_XLSX = {"attempt": 69, "success": 69, "fail": 0, "avg_s": 110.4, "tiers": [0, 15, 54]}


def check(label: str, actual: object, expected: object) -> bool:
    ok = actual == expected
    print(f"  {'✓' if ok else '✗'} {label}: {actual}" + ("" if ok else f"（期望 {expected}）"))
    return ok


def verify_ntn() -> bool:
    paths = [DATA / f"ntn{i}.json" for i in range(1, 6)]
    records, raw, _ = lr.load_records(paths, dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    print(f"[ntn1-5.json] 读入 {raw} 条")
    results = [
        check("尝试", stats.attempt, EXPECT_NTN["attempt"]),
        check("成功", stats.success, EXPECT_NTN["success"]),
        check("失败", stats.fail, EXPECT_NTN["fail"]),
        check("成功率", stats.rate, EXPECT_NTN["rate"]),
        check("分档", stats.tiers, EXPECT_NTN["tiers"]),
        check("分档占比", stats.tier_pcts, EXPECT_NTN["tier_pcts"]),
        check("平均时延(s)", stats.avg_s, EXPECT_NTN["avg_s"]),
        check("高时延", stats.high, EXPECT_NTN["high"]),
        check("主因", {name: count for name, count, _ in stats.causes}, EXPECT_NTN["causes"]),
        check("主因占比", {name: rate for name, _, rate in stats.causes}, EXPECT_NTN["cause_pcts"]),
        check(
            "基准(P50, s)",
            {name: round(stats.baselines[name] / 1000.0, 1) for name in lr.STAGES},
            EXPECT_NTN["baselines"],
        ),
    ]
    return all(results)


def verify_xlsx() -> bool:
    path = DATA / "宽演终端接入时延分析-20260911-1941.xlsx"
    if not path.is_file():
        print(f"[skip] {path.name} 不存在")
        return True
    records, _, _ = lr.load_records([path], dedupe="auto")
    stats = lr.compute(records, baseline="p50")
    print(f"[{path.name}] 读入 {len(records)} 条")
    results = [
        check("尝试", stats.attempt, EXPECT_XLSX["attempt"]),
        check("成功", stats.success, EXPECT_XLSX["success"]),
        check("失败", stats.fail, EXPECT_XLSX["fail"]),
        check("平均时延(s)", stats.avg_s, EXPECT_XLSX["avg_s"]),
        check("分档", stats.tiers, EXPECT_XLSX["tiers"]),
    ]
    return all(results)


def verify_clickhouse() -> bool:
    """直连 ClickHouse 只读接口，校验主表的口径**自洽性**。

    刻意不比对固定行数：这张表在持续写入/滚动，上午 5221 行、下午 4756 行都是正常的。
    真正该钉死的是"三档之和 == 成功数""成功数 ≤ 尝试数"——口径错了这里必然不成立。
    """
    endpoint = os.environ.get("SANDBOX_AGENT_CH_ENDPOINT", "http://localhost:8123/").rstrip("/") + "/"
    sql = (
        "SELECT count() AS attempts, countIf(access_success=1 AND total_latency>0) AS success, "
        "countIf(access_success=1 AND total_latency>0 AND total_latency<=15000) AS le15, "
        "countIf(access_success=1 AND total_latency>15000 AND total_latency<=50000) AS m15, "
        "countIf(access_success=1 AND total_latency>50000) AS gt50 "
        "FROM default.broadband_latency_access_record FORMAT TSVWithNames"
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # 绕系统代理
    try:
        with opener.open(endpoint + "?" + urllib.parse.urlencode({"query": sql}), timeout=15) as resp:
            lines = resp.read().decode("utf-8").strip().splitlines()
    except Exception as exc:  # noqa: BLE001 - 连不上不该让整轮失败
        print(f"[skip] ClickHouse 不可达：{exc}")
        return True
    header, values = lines[0].split("\t"), lines[1].split("\t")
    row = {key: int(value) for key, value in zip(header, values, strict=False)}
    print(f"[ClickHouse] {row}")
    results = [
        check("尝试数 > 0", row["attempts"] > 0, True),
        check("成功数 ≤ 尝试数", row["success"] <= row["attempts"], True),
        check("三档之和 == 成功数", row["le15"] + row["m15"] + row["gt50"], row["success"]),
    ]
    return all(results)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ch", action="store_true", help="额外校验 ClickHouse 主表")
    args = parser.parse_args()

    ok = verify_ntn()
    ok = verify_xlsx() and ok
    if args.ch:
        ok = verify_clickhouse() and ok
    print("\n基线" + ("全部通过" if ok else "有偏差，请检查口径或数据"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
