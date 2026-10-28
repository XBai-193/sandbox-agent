---
name: access-latency-report
description: 把接入流程记录按固定口径产出一份三节报告——① 接入统计（尝试/成功/失败/成功率）② 接入时延统计（达标 ≤15s、高 15-50s、超高 >50s、平均时延）③ 高时延(>15s)的主因阶段归因。**触发口令严格限定**：只有用户输入里出现「接入时延分析」或「接入时延分析报告」（形如 `xxx接入时延分析`、`xxx接入时延分析报告`，xxx 是数据名/终端名/场景名）时才使用；只上传数据而没说这两个词、或只问接入成功率 / 高时延主因 / 哪个阶段最慢 / 只提到「接入时延」「时延」，一律不触发、不执行本技能（唯一例外：用户直接点名技能名 `access-latency-report` 要求执行，属显式调用）。产出 3 张交互图表 + 一段可直接作为回答的正文。
license: MIT
compatibility: 需要 Python 3.11+ 与 pandas、openpyxl、pyarrow（沙箱镜像 sandbox-agent-runtime:py313 已内置）；完全离线，不需要联网
metadata:
  keywords: 接入时延分析,接入时延分析报告
---

# 接入时延分析报告

## 什么时候用

### 触发口令（硬规则，先看这一条）

**只有当用户这一轮的输入里出现「接入时延分析」这个短语时，才执行本技能**（唯一例外：用户直接点名
`access-latency-report` 技能名要求执行，属显式调用）。对应下面两种形态，
`xxx` 可以是数据文件名、终端名、网元名或场景名，不要求有特定字样：

- `xxx接入时延分析`
- `xxx接入时延分析报告`

其余情况一律**不执行**本技能的任何步骤（不读 references、不跑 `latency_report.py`、不出报告、
不贴报告正文），按普通问答处理即可；想帮忙时最多反问一句"要不要做一份接入时延分析？"。
不触发的典型情况：

- 只上传了接入数据文件，但没说「接入时延分析」；
- 只问「接入成功率多少」「高时延主因是什么」「哪个阶段最慢」等侧面问题；
- 只出现「接入时延」「时延」「接入」这类零散词，凑不出完整口令；
- 用户点名了别的技能，或问的是终端比测 / SSB-SNR / MCS 类问题。

命中口令后按下面步骤执行；**同一会话的后续追问沿用它**，不必每轮再带口令
（宿主只会 pin 一次技能正文，重复注入没有意义）。

### 触发后适用的数据

用户给出**接入流程记录**（接口分页 JSON、人工整理的 Excel、ClickHouse 导出的 csv/parquet），
并想看接入质量。典型问法：

- 「这是 ntn1-5.json，做一下接入时延分析」
- 「宽演终端接入时延分析.xlsx 出一份报告」
- 「ntn 接入时延分析报告」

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

先看清本轮要分析的文件路径（就是用户在消息里给你的那些），再决定跑法。
**本技能不假设数据在哪个目录**——路径原样传给 `--input` 即可。

若数据在 ClickHouse 里（`default.broadband_latency_access_record`）：先把它导出成
parquet/csv 到本地临时目录，再走本技能。脚本本身**不连数据库**。

### 2. 跑脚本（按宿主选一种）

**`--emit spec` 依赖同级 `ai-to-echarts`**：脚本内部调用它的
`scripts/chart.py` 编译三张图，不再手写 spec。两份技能必须放在同一父目录
（sandbox-agent 的 `skills/`、WorkBuddy 的 `.workbuddy/skills/` 都已满足）；
只出单文件 HTML 时用 `--emit offline`，不依赖 `ai-to-echarts`。

脚本是纯 CLI，两种跑法等价，产物相同：

**A. 宿主提供技能执行工具时**（如 sandbox-agent 的 `run_skill_script`）

```text
run_skill_script(
  skill="access-latency-report",
  script="latency_report.py",
  arguments="--input /sandbox/data/ntn1.json --emit spec --spec-dir /sandbox/out --md /sandbox/out/latency_report.md --title 'ntn 接入时延分析'"
)
```

**B. 宿主有 shell / bash 工具时**（Claude Code、Cursor、WorkBuddy 等，最常见）

```bash
# 技能目录 = 本 SKILL.md 所在目录。按常见安装位置自动探测，命中即用
SKILL_DIR=""
for d in .workbuddy/skills/access-latency-report \
         "$HOME/.workbuddy/skills/access-latency-report" \
         .claude/skills/access-latency-report \
         skills/access-latency-report; do
  [ -d "$d" ] && SKILL_DIR="$d" && break
done
[ -n "$SKILL_DIR" ] || { echo "找不到技能目录，请手动指定 SKILL_DIR"; exit 1; }

# 选解释器：优先项目 venv（已装 pandas/openpyxl），退回系统 python
if   [ -x .venv/Scripts/python.exe ]; then PY=.venv/Scripts/python.exe
elif [ -x .venv/bin/python ];         then PY=.venv/bin/python
else PY=python; fi

"$PY" "$SKILL_DIR/scripts/latency_report.py" \
  --input data/ntn1.json data/ntn2.json \
  --emit offline --out latency_report.html --title "ntn 接入时延分析"
```

两个实测要点：

- **输入是 JSON 时，裸 python 就能跑**（脚本只在读表格时才 import pandas）。
- **输入是 xlsx / csv / parquet 时必须用装了 pandas 的解释器**。宿主默认 python 通常没有，
  优先用项目 venv；报 `ModuleNotFoundError` 时按脚本给出的两种解法处理。
- cwd 不在项目根时，`--input` 与 `--out` 都改用绝对路径。

B 方案用 `--emit offline`，产出一个**内联 SVG、零外部依赖**的单文件 HTML（断网也能看），
任何 Agent 都能把它当附件交付。

参数说明（只改前三个，别的不要动）：

| 参数 | 怎么填 |
| --- | --- |
| `--input` | 本轮要分析的全部文件，空格分隔（支持 xlsx / json / csv / parquet） |
| `--title` | 从用户问题里取一个短语，如「ntn 接入时延分析」 |
| `--emit` | `offline`（单文件 HTML，通用）｜`spec`（写 `.chart.json`，仅 sandbox-agent 认）｜`html`（ECharts CDN 版） |
| `--out` | `--emit offline/html` 时的 HTML 路径 |
| `--spec-dir` | `--emit spec` 时 `.chart.json` 的输出目录 |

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

**把 `===== 报告正文 =====` 到 `SUMMARY` 之间的内容原样作为回答输出**，再附上产物文件。

只有 `--emit spec` 产出的报告正文里才有 `[[chart:xxx.chart.json]]` 占位符，
它们**必须独占一段**（sandbox-agent 前端会替换成图）。用 `--emit offline` 时正文没有占位符，
图表在 HTML 里，回答中不要出现 `[[chart:]]` 字样。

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

取决于 `--emit`：

| 模式 | 产物 | 谁认 |
| --- | --- | --- |
| `offline` | 1 个 HTML，图表是内联 SVG，**零外部依赖** | 任何 Agent / 浏览器，断网可看 |
| `html` | 1 个 HTML，图表走 ECharts CDN | 有网的环境 |
| `spec` | 3 个 `.chart.json`（由 `ai-to-echarts` 编译，含饼图 + 两个柱线组合） | 仅 sandbox-agent 前端 |
| `both` | spec + html | sandbox-agent，且想额外留一份 HTML |

**不要**自己再画图、也不要手改 `.chart.json` 的字段（那是受限白名单，多一个字段会被拒绝）。

## 移植到别的 Agent 时要改什么

本技能的**计算部分与宿主无关**（纯 CLI + pandas），换 Agent 只需处理三处：

| 宿主差异 | 处理方式 |
| --- | --- |
| 执行方式 | 有 `run_skill_script` 就用它；否则用 shell 跑 `python scripts/latency_report.py`（见「执行步骤」A/B） |
| 数据路径 | 把 `/sandbox/data/xxx` 换成该环境的实际路径，`--input` 原样接收 |
| 图表交付 | 优先 `--emit offline`（单文件、零依赖）；只有宿主认 `.chart.json` 时才用 `--emit spec`，并确保同级安装 `ai-to-echarts` |

详细步骤与各宿主对照见同目录 `PORTABILITY.md`。

## 边界

- 用户只想看某一维度（如"按终端看时延"）：本技能不覆盖，如实说明，另行分析。
- 数据缺 `总时延` 字段：脚本会报错并列出实际列名，按提示改数据源，不要猜。
- 失败原因：当前数据只有 `accessSuccess` 与 `reason` 文本，没有失败阶段字段；
  不要编造"失败主要发生在 X 阶段"。
