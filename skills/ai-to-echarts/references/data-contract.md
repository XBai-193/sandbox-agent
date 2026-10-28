# 数据契约

技能只接受**一个 JSON 对象**。顶层出现未声明的键一律拒绝——`charttype` 这类拼写错误
如果被静默忽略，会退化成"自动选型"，而用户永远不知道。实现在 `scripts/chart.py`。

## 字段

| 字段 | 类型 | 必填 | 适用 | 规则 |
|---|---|---|---|---|
| `contractVersion` | string | 否 | 全部 | 只支持 `"1"`；省略按 `"1"` 处理 |
| `title` | string | 否 | 全部 | ≤80 字符；缺省时用系列名兜底并告警 |
| `subtitle` | string | 否 | 全部 | ≤80 字符；饼 / 环 / 漏斗的 `unit` 会写进这里 |
| `source` | string | **建议** | 全部 | 数据出处；缺省写"未注明数据源"并告警 |
| `categories` | string[] | 除 `scatter` / `time` 外必填 | 全部 | 去首尾空格；非空、不重复；≤50 项；`gauge` 长度必须为 1 |
| `time` | `(string \| number)[]` | 否 | `line` | ISO 8601 字符串或 epoch 毫秒；与 `categories` 互斥；严格递增；≤500 |
| `series` | object[] | 是 | 全部 | 每条为 `{ name, data }`；combo 额外带 `type` / `smooth`；1–8 条（雷达 ≤6） |
| `series[].name` | string | 是 | 全部 | ≤40 字符；多条系列时不得重名 |
| `series[].data` | array | 是 | 全部 | 形状由 `chartType` 决定，见下 |
| `series[].type` | `bar \| line` | 仅 `combo` | `combo` | 声明该系列画成柱还是线；其他图型出现即拒绝 |
| `series[].smooth` | boolean | 否 | `line` / `combo` 的 line | 平滑折线；bar 出现即拒绝 |
| `chartType` | string | 否 | 全部 | 缺省时只在 `bar` / `line` 之间自动选 |
| `unit` | string | 否 | 除 `scatter` / `radar` 外 | ≤20 字符；`gauge` 只允许 `"%"` |
| `horizontal` | boolean | 否 | `bar` / `stackedBar` | 显式强制横 / 竖；与规则冲突时告警但服从显式值 |
| `area` | boolean | 否 | `line` | 面积填充 |
| `axisNames` | `{ x?, y? }` | 否 | `scatter` | 轴名；其他类型出现即拒绝 |

## chartType

大小写不敏感，两端空格忽略。允许的别名（精确匹配，不做模糊推断）：

| 别名 | 归一为 |
|---|---|
| 柱状图 / 柱形图 / 条形图 / bar chart | `bar` |
| 堆叠柱 / 堆叠柱状图 | `stackedBar` |
| 折线图 / 曲线图 / line chart | `line` |
| 饼图 / pie chart | `pie` |
| 环形图 / 圆环图 / donut chart | `donut` |
| 散点图 | `scatter` |
| 雷达图 | `radar` |
| 漏斗图 | `funnel` |
| 仪表盘 / 仪表图 | `gauge` |
| 柱线组合 / 组合图 | `combo` |

其他值一律拒绝，并列出合法取值。

## 数据形状

| chartType | categories | `series[].data` | 长度约束 | series 数 | 附加约束 |
|---|---|---|---|---|---|
| `bar` | 必填，≥1 | `(number \| null)[]` | 等于 categories | 1–8 | — |
| `stackedBar` | 必填，≥1 | `(number \| null)[]` | 等于 categories | 1–8 | 1 条时告警"堆叠无意义" |
| `line`（类目轴） | 必填，≥1 | `(number \| null)[]` | 等于 categories | 1–8 | 1 个类目时告警 |
| `line`（时间轴） | **禁止**（用 `time`） | `number[]`，**不允许 null** | 等于 time | 1–8 | time 严格递增 |
| `pie` / `donut` | 必填，≥2 | `number[]`，非负 | 等于 categories | 1 | 有效扇区 ≥2；全零拒绝 |
| `scatter` | **禁止出现** | `[number, number][]` | 各 series 独立 | 1–8 | 可带 `axisNames` |
| `radar` | 必填，≥3（维度名） | `number[]` | 等于 categories | 1–6 | 含 null 拒绝 |
| `funnel` | 必填，≥2（阶段名） | `number[]`，非负 | 等于 categories | 1 | 有效阶段 ≥2 |
| `gauge` | 必填，长度 1 | `number[]`，长度 1 | 必须为 1 | 1 | 值域 0–100；`unit` 仅 `%` |
| `combo` | 必填，≥1 | `(number \| null)[]` | 等于 categories | 2–8 | 每条 series 必须带 `type`；至少各一条 bar / line |

**series 上限来自配色容量**：宿主主题只有 8 色，第 9 条会与第 1 条撞色。超过上限时拒绝，
并建议"合并系列或拆成多张图"。

**类目上限 50**：这是"上游还没聚合"的高置信信号。类目 >50 直接拒绝；不规则时间请改用
`time`，最多 500 点。

## 无损修复（修复后告警）

| 输入 | 输出 | 说明 |
|---|---|---|
| `" 华东 "` | `"华东"` | 只 trim，不改写内容 |
| `"1234"` | `1234` | 纯数字字符串 |
| `"1,234"` / `"1，234"` | `1234` | 仅去除千分位，不改变数量级 |
| `"-"` / `""` / `"N/A"` / `"null"` / `null` / `NaN` / `Infinity` | `null` | 缺失值，不是 0 |

一次输出内合并为一条告警，例如：

```text
⚠️ 已修复：series[0].data[2] 的字符串 "1,234" 转为数值
```

## 拒绝矩阵（节选）

| 情况 | 上游需要做什么 |
|---|---|
| 顶层不是对象；出现未知字段 | 删除未知字段，或改用契约内字段 |
| `categories` 与 `time` 同时出现 | 只保留一种 |
| `categories` 为空 / 重复 / >50 | 聚合、改名、或改用 `time` |
| `series[].data` 长度 ≠ categories / time | 补齐（用 null）或删除多余项 |
| `series[].name` 为空 / 重复 | 给系列起唯一名字 |
| 数值是 `"12小时"` / `"12.5%"` / `true` / 对象 | 拆出数值；单位放 `unit` |
| 散点传了 `categories` | 删除 categories，data 改成 `[[x, y], ...]` |
| 时间轴非严格递增 / 重复 / 含 null | 排序合并；或改用 categories |
| 饼 / 漏斗负值，或有效项 <2 | 修正数值，或改用柱状图 |
| `gauge` 的 categories ≠1 / 值不在 0–100 / unit 不是 `%` | 改用柱状图 / 折线图 |
| `combo` 少于 2 条系列，或缺少 bar / line，或某条 series 没写 `type` | 补齐两种系列；普通图表请改用 bar / line |
| 普通图型的 series 写了 `type` / bar 写了 `smooth` | 删除；`type` 只属于 combo，`smooth` 只属于 line |
| `radar` 含 null / 维度 <3 | 补齐维度；二维数据用折线 |
| 系列数超过上限 | 合并系列，或拆成多张图 |
| 全部数值为 null / 全 0（饼、漏斗） | 检查数据 |

## 错误话术

统一三段式，不要只说"数据错误"：

```text
无法生成图表：series[0] 有 8 个值，categories 有 10 项
原因：类目与系列必须一一对应，缺值不能被推断
上游需要：补齐 2 个值（缺失用 null），或删除多余类目
```

拒绝时**不要**输出半成品 spec，也不要建议"我可以帮你改成饼图"这类越界方案。

## 输出

成功时：

1. 写 `/sandbox/out/<name>.chart.json`（宿主受限 spec，不是完整 option）；
2. stdout 打印 `[ai-to-echarts] 选型：...`、`[ai-to-echarts] 产物：...`、
   `⚠️` 告警（如有）、最后一行 `SUMMARY {...}`；
3. 正文用 `[[chart:<name>.chart.json]]` 引用。

`SUMMARY` 字段：`ok` / `chartType` / `chartTypeSource` / `series` / `points` /
`orientation` / `warnings` / `repairs` / `file`。
