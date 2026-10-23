---
name: access-latency-report
description: 把接入流程记录按固定口径产出一份三节报告——① 接入统计（尝试/成功/失败/成功率）② 接入时延统计（达标 ≤15s、高 15-50s、超高 >50s、平均时延）③ 高时延(>15s)的主因阶段归因。用户上传接入时延数据、或问「xxx 接入时延分析 / 接入成功率多少 / 高时延主因是什么 / 哪个阶段最慢」时使用。产出 3 张交互图表 + 一段可直接作为回答的正文。
license: MIT
compatibility: 需要 Python 3.11+ 与 pandas、openpyxl、pyarrow（沙箱镜像 sandbox-agent-runtime:py313 已内置）；完全离线，不需要联网
metadata:
  keywords: 接入时延,时延分析,接入成功率,高时延,主因,接入记录,搜网,随机接入,业务波束,NAS,ntn,宽带终端
---

# 接入时延分析报告

## 什么时候用

用户给出**接入流程记录**（接口分页 JSON、人工整理的 Excel、ClickHouse 导出的 csv/parquet），
并想看接入质量。典型问法：

- 「这是 ntn1-5.json，做一下接入时延分析」
- 「这批终端的接入成功率多少，高时延主要卡在哪个阶段」
- 「宽演终端接入时延分析.xlsx 出一份报告」

不适用：终端比测 / SSB-SNR / MCS 类问题（那是 `TerminalCompareTools` 的领域）、单条记录的
信令级深挖（用 `checkLatencySubStages` 或人工看日志）。

## 三条铁律

1. **必须跑脚本，不许手算。** 正文里的每个数字都来自脚本 stdout 的 `SUMMARY {...}`，
   逐字抄，不要四舍五入、不要换单位、不要"修正"看起来不合理的值。
2. **必须交代口径。** 报告第四节已经写好了样本量、去重、失败剔除、基准来源、分母；
   照抄，不要删。
3. **抽样就是抽样。** 若 `total`（接口总条数）大于实际读入条数，正文必须保留
   "读入 N 条 / 分析 M 条"的表述，不许说"全量"。

## 执行步骤

### 1. 确认数据在哪

- 用户上传的文件在 `/sandbox/data`，先 `list_data_files` 看一眼；不确定结构再 `inspect_data_file`。
- 若数据在库里：先用 `ch_export_query` 把 `default.broadband_latency_access_record` 导出成
  parquet 到 `/sandbox/data`，再走本技能（容器断网，脚本不能直连数据库）。

### 2. 一条命令出全套

```text
run_skill_script(
  skill="access-latency-report",
  script="latency_report.py",
  arguments="--input /sandbox/data/ntn1.json /sandbox/data/ntn2.json /sandbox/data/ntn3.json /sandbox/data/ntn4.json /sandbox/data/ntn5.json --emit spec --spec-dir /sandbox/out --md /sandbox/out/latency_report.md --title 'ntn 接入时延分析'"
)
```

参数说明（只改这两个，别的不要动）：

| 参数 | 怎么填 |
| --- | --- |
| `--input` | 本轮要分析的全部文件，空格分隔；容器内一律以 `/sandbox/data/` 开头 |
| `--title` | 从用户问题里取一个短语，如「ntn 接入时延分析」「7 月宽带终端接入时延分析」 |

可选：`--baseline fixed` 用平台阈值（搜网 10s / 随机接入 2.5s / 业务 0.4s / NAS 2.1s）
作为阶段基准；默认 `p50`（各阶段时延中位数），适合数据里没有基准字段的情况。

### 3. 把结果讲出来

脚本会打印：

```text
[access-latency-report] 数据源：...
[access-latency-report] 产物：...
===== 报告正文（可直接作为回答，[[chart:]] 会被前端替换成图）=====
# ...
...
SUMMARY {...}
```

**把 `===== 报告正文 =====` 到 `SUMMARY` 之间的内容原样作为回答输出**，
`[[chart:access_success_pie.chart.json]]` 这类行**保持独占一段**——前端会把它们替换成图。
需要补充一句结论时，加在第一节之前，且只能用 SUMMARY 里的数字。

## 口径（脚本已实现，这里只作解释）

```
尝试接入次数 N = 去重后记录数（含失败）
成功 S         = accessSuccess=1 且 总时延 > 0
成功率         = S / N
时延分母       = S          ← 失败记录 total=-1，不进时延统计
达标 T1 ≤15s ；高 T2 (15s,50s] ；超高 T3 >50s
平均时延       = mean(总时延 of S) / 1000（秒，保留 1 位）
高时延集合 H   = T2 ∪ T3
主因           = argmax_k (阶段时延_k − 基准_k) / 基准_k ，仅比阶段时延 > 0 的阶段
基准           = 各阶段时延中位数（默认）或平台固定阈值（--baseline fixed）
```

主因判定规则必须出现在正文里（脚本已生成，不要删）：**当接入总时延超过 15 秒时，逐阶段比对
各阶段是否超出时延基准；对超出基准的阶段计算「时延超出基准值的比例」，取比例最大的阶段
作为本次高时延的主因。**

## 数据陷阱（脚本已处理，遇到异常时对照排查）

| 陷阱 | 现象 | 处理 |
| --- | --- | --- |
| Excel 第 2 行是阈值行 | 均值恰好接近 15000 | 总时延不是数字的行直接跳过 |
| 列名带单位 `(ms)` | `KeyError` | 列名归一化后再匹配 |
| 接口分页重叠 | 5 个文件 1000 条去重后 999 条 | 按**整行**去重（不是按字段） |
| `totalLatency = -1` | 均值被拉低 | 那是失败记录，只计入成功率分母 |
| `maxLatency` | 当成毫秒值算出 4 亿秒 | 它是 0/1/2/3 的定段编码，**不是时延** |
| 阶段值为空 / -1 | 中位数算错 | 视为该阶段无耗时，不参与基准 |
| `conclusion=不分析` 占比高 | 结论分布失真 | 本报告不统计结论分布，无需处理 |

## 产物

3 个图表 spec + 1 份 Markdown，全部写到 `/sandbox/out`（自动回传，前端直接渲染）：

- `access_success_pie.chart.json` — 成功率饼图
- `latency_dist.chart.json` — 分档「柱(次数)+折线(占比%)」
- `latency_cause.chart.json` — 主因「柱(次数)+折线(占比%)」
- `latency_report.md` — 同上正文，供下载

**不要**自己再画图、也不要改这三张图的字段（图表 spec 是受限白名单，多一个字段会被拒绝）。

## 边界

- 用户只想看某一维度（如"按终端看时延"）：本技能不覆盖，如实说明，用 `run_python` 另行分析。
- 数据缺 `总时延` 字段：脚本会报错并列出实际列名，按提示改数据源，不要猜。
- 失败原因：当前数据只有 `accessSuccess` 与 `reason` 文本，没有失败阶段字段；
  不要编造"失败主要发生在 X 阶段"。
