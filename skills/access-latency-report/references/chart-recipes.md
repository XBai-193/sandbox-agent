# 图表配方（chart-recipes）

三张图都写成 `/sandbox/out/*.chart.json`，由宿主 `charts/spec.py` 校验后转成 ECharts option。
**多一个字段就会被拒绝**，所以下面只列允许的形状。

## 白名单（`charts/spec.py:20-33`）

- 顶层只能是：`schema` `title` `subtitle` `xAxis` `yAxis` `series` `source`
- `xAxis` / `yAxis` 只能是：`type`（`category`/`value`）`name` `data`
- `series` 每项只能是：`type`（`line`/`bar`/`scatter`/`pie`）`name` `data` `stack` `area` `smooth`
- 饼图必须单独成图（不能和其它系列混在一张）
- 限额：≤8 系列 / 单系列 ≤500 点 / 合计 ≤2000 点 / 饼图 ≤30 片 / 单文件 ≤256 KB / 单次执行 ≤4 张
- `title` ≤80 字符、系列名 ≤40、`source` ≤120

## 1. 成功率饼图 `access_success_pie.chart.json`

```json
{"schema":1,"title":"接入成功率","subtitle":"尝试 999 次 · 成功 986 次 · 失败 13 次 · 98.7%",
 "series":[{"type":"pie","name":"接入结果",
   "data":[{"name":"成功","value":986},{"name":"失败","value":13}]}],
 "source":"ntn1-5.json · 读入 1000 条 · 分析 999 条"}
```

扇区名只放「成功/失败」：ECharts 会自动拼成 `成功 98.7%`，名字里再写次数会重复且容易超 40 字。

## 2. 时延分档组合图 `latency_dist.chart.json`

```json
{"schema":1,"title":"接入时延分布","subtitle":"成功接入 986 次 · 柱=次数，折线=占比% · 平均 897.1s",
 "xAxis":{"type":"category","name":"时延档位","data":["达标(≤15s)","高(15-50s]","超高(>50s)"]},
 "yAxis":{"name":"次数 / 占比%"},
 "series":[{"type":"bar","name":"次数","data":[442,259,285]},
           {"type":"line","name":"占比%","data":[44.8,26.3,28.9],"smooth":true}],
 "source":"..."}
```

## 3. 主因组合图 `latency_cause.chart.json`

```json
{"schema":1,"title":"高时延(>15s)主因分布","subtitle":"高时延 544 次 · 柱=次数，折线=占比% · 基准=各阶段P50",
 "xAxis":{"type":"category","name":"主因阶段","data":["搜网","业务","随机接入","NAS"]},
 "yAxis":{"name":"次数 / 占比%"},
 "series":[{"type":"bar","name":"次数","data":[226,171,138,9]},
           {"type":"line","name":"占比%","data":[41.5,31.4,25.4,1.7],"smooth":true}],
 "source":"..."}
```

## 为什么只有一根 y 轴

协议把 `yAxis.type` 强制成 `value`、且只支持单轴，所以「次数」和「占比%」共用一根轴
（与既有报告一致）。不要试图加第二根轴——会被 `validate_spec` 拒绝。

`--emit html` 生成的单文件 HTML **不受这个限制**（那张图是 HTML 里手写的 ECharts option，
用的是双 y 轴），但 HTML 只能离线打开，容器里不要生成它。

## 产物命名

只用 `[A-Za-z0-9_.-]`。`_sync_artifacts` 用 `find -printf '%p\t%s\t%T@'` 解析产物清单，
文件名里带 tab/换行会让解析错位。另外产物按 `(size, mtime)` 判重，**每次都要覆盖写**，
否则重跑同一问题不会触发前端更新。
