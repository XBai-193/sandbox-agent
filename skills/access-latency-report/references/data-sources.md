# 数据源与陷阱（data-sources）

## 三种输入

### 1. 接口分页 JSON（`ntn*.json`）

```json
{"code":1,"message":"SUCCESS","data":{"total":5070,"pageNum":1,"pageSize":200,
 "records":[{"fileId":544,"deviceId":"6023","startTime":"2026-08-31 23:37:00.098",
  "accessSuccess":1,"accessType":"随遇转业务","searchLatency":688647,
  "randomLatency":4968,"bizLatency":1459,"nasLatency":1661,"totalLatency":696735,
  "maxLatency":0,"conclusion":"疑似单终端问题","reason":"..."}]}}
```

- 一个文件只是**一页**（`pageSize=200`）。`data.total=5070` 但只拿到 1000 条时，正文必须写"读入 N 条"。
- 多文件之间会有重叠行，按整行去重（脚本 `--dedupe auto` 默认开启）。
- 失败记录 `accessSuccess=0` 且 `totalLatency=-1`。

### 2. 人工整理的 Excel

- 表头在第 1 行，**第 2 行是阈值说明**（`搜网 ≤10000`、`总时延 ≤15000`…），不是数据。
- 列名带单位：`搜网阶段(ms)`、`总时延(ms)`。
- `随遇流程(ms)` 在"凝视波束"场景下为空，视为 0。
- 脚本周转：总时延单元格不是数字的行一律跳过。

### 3. ClickHouse 导出

库表 `default.broadband_latency_access_record`（列名见 metrics.md）。**容器断网**，
必须先在宿主侧 `ch_export_query` 导出 parquet 到 `/sandbox/data`，再作为 `--input`。

```sql
SELECT device_id, satellite_number, start_time, end_time, access_success, access_type,
       search_latency, random_latency, biz_latency, nas_latency, total_latency,
       pci, beam, wave_position
FROM default.broadband_latency_access_record
WHERE start_time >= '2026-08-01' AND start_time < '2026-09-01'
LIMIT 200000
```

导出的是唯一表，不做整行去重（脚本按后缀自动判断：csv/parquet → `dedupe=off`）。

## 八个坑

| # | 坑 | 后果 | 脚本怎么处理 |
| --- | --- | --- | --- |
| 1 | Excel 第 2 行阈值行 | 均值被 15000 污染 | 非数字行跳过 |
| 2 | 列名带 `(ms)` | KeyError | 列名归一化（去括号、小写、去下划线）后匹配别名 |
| 3 | 空值语义 | 中位数算错 | `-1`/空 → 0；基准计算时排除 0 |
| 4 | 分页 `total` | 误称"全量" | 正文只报"读入/分析"条数 |
| 5 | `totalLatency=-1` | 均值被拉低 | 只计入成功率分母 |
| 6 | 跨文件重复 | 成功次数虚高 | 整行去重 |
| 7 | `maxLatency` | 误当毫秒 | 不在字段映射里，脚本根本不读 |
| 8 | `conclusion=不分析` | 结论分布失真 | 本报告不统计结论分布 |

## 字段别名表（脚本内 `ALIASES`）

匹配顺序：先完全相等，再包含。所以 `access_success` 不会被 `access_success_count` 抢走。

```
search   : searchlatency / 搜网阶段 / 搜网
random   : randomlatency / 随遇流程 / 随遇 / 随机接入
biz      : bizlatency / 业务波束交互流程 / 业务波束 / 业务交互
nas      : naslatency / nas交互流程 / nas
total    : totallatency / 总时延
success  : accesssuccess / 是否成功
```

列名不在上表时脚本会报错并列出实际列名——按提示改数据源或补别名，不要猜。
