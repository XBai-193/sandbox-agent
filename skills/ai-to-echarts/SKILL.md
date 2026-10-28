---
name: ai-to-echarts
description: >
  把上游已经算好的 categories / time + series 数据编译成 sandbox-agent 的受限
  .chart.json（ECharts 交互图），负责选型、横向/竖向、null、单位、图例与限额校验；
  不聚合、不排序、不读文件。用户提到图表、画图、柱状图、条形图、折线图、饼图、环形图、
  散点图、雷达图、漏斗图、仪表盘、占比、趋势、排名、TopN、ECharts 时使用。
license: MIT
compatibility: 需要 Python 3.11+；零第三方依赖。由 sandbox-agent 的 run_skill_script 调用，产物写入 /sandbox/out。
metadata:
  keywords: 图表,一个图表,一张图表,图表生成,生成图表,画图,做一个图,画个图,出个图,看占比,可视化,柱状图,条形图,折线图,饼图,环形图,散点图,雷达图,漏斗图,仪表盘,组合图,柱线组合,占比,趋势图,排名图,TopN,echarts
---

# ai-to-echarts（sandbox-agent 宿主版）

把**已经算好的数据**翻译成一张**可渲染的交互图**。技能只保证一件事：
**图上的每个值，都等于你给的值**。

## 本宿主怎么用

上游已经用 pandas 完成了聚合 / 筛选 / 排序。技能不做这些，只做三件事：

1. 把聚合结果写成请求 JSON；
2. 跑 `scripts/chart.py`，由它完成契约校验、选型、排版决策，输出受限 `.chart.json`；
3. 宿主再把 `.chart.json` 补成暗色主题的完整 ECharts option，前端渲染。

```text
run_python: 写 /sandbox/work/<name>.chart.request.json
      ↓
run_skill_script(skill="ai-to-echarts", script="chart.py",
                 arguments="--input /sandbox/work/<name>.chart.request.json --out /sandbox/out --name <name>")
      ↓
/sandbox/out/<name>.chart.json  →  宿主校验 + 主题注入  →  前端交互图
```

**不要手写 `.chart.json`，也不要直接拼 ECharts option。** 请求 JSON 是唯一入口。

## 请求长什么样

```json
{
  "title": "各区域加班时长",
  "source": "加班明细.xlsx · n=128",
  "categories": ["华东", "华南", "华北"],
  "series": [{ "name": "加班时长", "data": [128, 96, 152] }],
  "chartType": "bar",
  "unit": "小时"
}
```

两条硬约束：

- **值等于输入**：不除以 10000、不补 0、不四舍五入、不取绝对值。
- **顺序等于输入**：不排序；横向条形的"第一项在最上"由宿主用 `inverse` 实现。

## 支持的图型

| chartType | 数据形状 | 何时用 |
|---|---|---|
| `bar`（别名：柱状图 / 条形图） | `categories` + `series[].data`（number / null） | 类别对比、排名 |
| `stackedBar`（堆叠柱状图） | 同上，多条系列自动 `stack` | 部分-整体随类目变化 |
| `line`（折线图） | 类目轴同上；或 `time` + `series[].data`（number，**不允许 null**） | 趋势、时间序列 |
| `pie` / `donut`（饼图 / 环形图） | `categories` + **1 条** `series`，值为非负数 | 占比（必须显式指定） |
| `scatter`（散点图） | **无** `categories`；`series[].data = [[x, y], ...]`；可带 `axisNames` | 两变量关系、分布 |
| `radar`（雷达图） | `categories` ≥3 个维度 + 1–6 条 `series` | 多维能力对比 |
| `funnel`（漏斗图） | `categories` + **1 条** `series`，值为非负数 | 转化 / 阶段流失 |
| `gauge`（仪表盘） | `categories` 恰好 1 项 + **1 条** `series`，值 0–100，`unit` 只能是 `%` | 单一完成率 |
| `combo`（柱线组合，宿主扩展） | `categories` + 2–8 条 `series`，每条带 `type: bar \| line` | 同一类目上同时看数量与占比 |

缺省 `chartType` 时，技能**只在 `bar` / `line` 之间选**：

```text
time 存在                                    → line
categories.length >= 3 且全部像时间          → line
其他                                         → bar
```

饼 / 环 / 散点 / 雷达 / 漏斗 / 仪表盘 / `combo` **必须显式指定**——它们的语义无法从
`categories + series` 的形状猜出来。完整规则见
[references/chart-selection.md](references/chart-selection.md)。

## 执行步骤

### 1. 确认上游已经聚合

技能不读 CSV / Excel / 数据库，也不做 TopN 筛选、求和、分桶。类目 ≤50（`time` 轴 ≤500 点），
系列 ≤8，合计 ≤2000 点。超过就先在 pandas 里聚合。

### 2. 写请求

```python
import json

request = {
    "title": "各区域月度销售额",
    "source": "sales_2024.xlsx · n=12480",
    "categories": ["1月", "2月", "3月"],
    "series": [{"name": "华东", "data": [12.3, 15.0, 9.8]}],
    "chartType": "line",
    "unit": "万元",
}
with open("/sandbox/work/region_trend.chart.request.json", "w", encoding="utf-8") as f:
    json.dump(request, f, ensure_ascii=False)
```

### 3. 调脚本

```text
run_skill_script(
  skill="ai-to-echarts",
  script="chart.py",
  arguments="--input /sandbox/work/region_trend.chart.request.json --out /sandbox/out --name region_trend"
)
```

也可以在本机直接跑（开发 / 其他 Agent）：

```bash
python scripts/chart.py --input request.json --out /sandbox/out --name region_trend
```

### 4. 读输出

成功时 stdout 形如：

```text
[ai-to-echarts] 选型：line（显式指定）
[ai-to-echarts] 产物：/sandbox/out/region_trend.chart.json
SUMMARY {"ok": true, "chartType": "line", "series": 1, "points": 3, ...}
```

- `SUMMARY {...}` 是唯一结果来源：回答里的系列数、点数、告警数必须与它一致。
- 正文用 `[[chart:region_trend.chart.json]]` 引用图，**独占一段**，只引用一次。
- 告警（`⚠️`）写在图的说明之后，不要塞进 spec。

拒绝时只打印三段式，不写半成品文件：

```text
无法生成图表：series[0].data 有 2 个值，categories 有 3 项
原因：类目与系列必须一一对应，缺值不能被推断
上游需要：补齐 1 个值（缺失用 null）
```

按提示改请求，不要改技能脚本、不要自己拼 option。

## 硬规则

1. **值等于输入**：不做除法、不缩放、不补 0、不四舍五入。
2. **顺序等于输入**：不排序；横向条形由宿主用 `yAxis.inverse: true` 让第一项在最上方。
3. **null 不是 0**：折线断线、柱子缺柱、饼 / 漏斗跳过并告警；时间轴不允许 null。
4. **单位只有一个落点**：柱 / 线 / 横向条形进轴名；饼 / 漏斗进副标题；仪表盘固定 `%`；
   雷达 / 散点忽略并告警（用维度名 / `axisNames`）。
5. **单系列不出图例**；多系列图例由宿主放在底部 / 顶部。
6. **不做聚合、不排序、不合并"其他"、不预置百分比**。
7. **不改主题**：请求里不要写颜色、字号、`itemStyle`、`formatter`；宿主统一注入暗色主题。
8. **拒绝优于猜测**：无法在不编造数据的前提下画出来，就不画。
9. **时间轴只认 `time`**：`time` 严格递增且不允许 null；不规则时间不要塞进 `categories`。

## 宿主差异（和上游 skill 的关键区别）

| 上游 skill | 本宿主 |
|---|---|
| 输出完整 option（light theme） | 输出受限 `.chart.json`；宿主注入暗色主题、安全白名单、dataZoom、aria |
| Node 脚本 `validate.mjs` / `build.mjs` | `scripts/chart.py`（纯 Python，容器内可直接跑） |
| 模板在 `assets/templates/*.json` | 模板语义在 [references/templates.md](references/templates.md)；具体 option 由宿主生成 |
| 图表背景固定白色 | 宿主深色界面，**不要**设置背景 / 文字颜色 |
| 支持雷达 / 漏斗 / 仪表盘 | **已支持**，由宿主 `charts/spec.py` 渲染 |

## 文件地图

- [references/data-contract.md](references/data-contract.md) — 字段、校验矩阵、错误分级
- [references/chart-selection.md](references/chart-selection.md) — 自动选型与显式覆盖
- [references/layout-rules.md](references/layout-rules.md) — 横向 / 时间轴 / 标签 / 图例 / 单位
- [references/templates.md](references/templates.md) — 每种图型的 `.chart.json` 骨架
- [references/checklist.md](references/checklist.md) — 提交前自检
- [references/anti-patterns.md](references/anti-patterns.md) — 常见错误
- [references/theme.md](references/theme.md) — 宿主主题与"不要写颜色"
- [examples/](examples/) — 九份可直接复制的请求 JSON
- [scripts/chart.py](scripts/chart.py) — 确定性编译器（请求 → spec）

## 边界

- 不做 HTML、不挂载 DOM、不 `echarts.init`。
- 不做地图 / 桑基 / 树图 / 关系图 / K 线 / 箱线图 / 热力图 → 用 matplotlib 出 PNG。
- 不做双 Y 轴、条件格式化、数字千分位 / 万 / 亿换算、`dataZoom` 配置。
- 数据缺字段、长度不齐、负值进入饼图：拒绝并说明上游要补什么，不要猜。
