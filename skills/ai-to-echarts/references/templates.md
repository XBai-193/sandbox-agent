# 宿主 spec 骨架

`chart.py` 生成的 `.chart.json` 是 **sandbox-agent 的受限 spec**，不是完整 ECharts option。
主机在回传产物时会再补主题、图例、dataZoom、aria。下面是各图型的骨架，**由脚本生成，
不要手抄**；这里只用于排查"脚本产出的形状对不对"。

顶层只允许七个字段：

```json
{ "schema": 1, "title": "...", "subtitle": "...", "xAxis": {}, "yAxis": {}, "series": [], "source": "..." }
```

## 竖向柱状图 / 堆叠柱状图

```json
{
  "schema": 1,
  "title": "各区域销售额",
  "subtitle": "",
  "source": "sales.xlsx · n=288",
  "xAxis": { "type": "category", "data": ["华东", "华南", "华北"] },
  "yAxis": { "name": "万元" },
  "series": [
    { "type": "bar", "name": "销售额", "data": [99.2, 75.1, 60.4] }
  ]
}
```

堆叠：每条 series 加 `"stack": "total"`。

## 横向条形图

`x=value`、`y=category`；宿主负责 `inverse: true`，保证第一项在最上方。

```json
{
  "schema": 1,
  "title": "Top 13 客户",
  "source": "crm.xlsx",
  "xAxis": { "type": "value", "name": "万元" },
  "yAxis": { "type": "category", "data": ["客户01", "客户02", "客户03"] },
  "series": [{ "type": "bar", "name": "金额", "data": [13, 12, 11] }]
}
```

## 折线图（类目轴）

```json
{
  "schema": 1,
  "title": "月度趋势",
  "source": "orders.csv",
  "xAxis": { "type": "category", "data": ["1月", "2月", "3月"] },
  "yAxis": { "name": "单" },
  "series": [{ "type": "line", "name": "订单", "data": [12, 20, 8] }]
}
```

面积填充：series 加 `"area": true`。平滑：`"smooth": true`。

## 折线图（时间轴）

```json
{
  "schema": 1,
  "title": "项目关键节点",
  "source": "milestones.csv",
  "xAxis": { "type": "time" },
  "yAxis": { "name": "小时" },
  "series": [
    {
      "type": "line",
      "name": "加班时长",
      "data": [["2024-01-05", 12], ["2024-03-18", 20], ["2024-06-02", 8]]
    }
  ]
}
```

`xAxis.type=time` 时没有 `data`；`series.data` 是 `[时间, 数值]` 对，不允许 null。

## 饼图 / 环形图

```json
{
  "schema": 1,
  "title": "区域销售额占比",
  "subtitle": "单位：万元",
  "source": "sales.xlsx",
  "series": [
    {
      "type": "pie",
      "name": "销售额",
      "data": [
        { "name": "华东", "value": 40 },
        { "name": "华南", "value": 25 },
        { "name": "华北", "value": 20 }
      ]
    }
  ]
}
```

饼 / 环共用 `pie` 类型；宿主渲染为环形样式（内半径 40%）。

## 散点图

```json
{
  "schema": 1,
  "title": "投入产出",
  "source": "ops.csv",
  "xAxis": { "type": "value", "name": "投入" },
  "yAxis": { "type": "value", "name": "产出" },
  "series": [
    { "type": "scatter", "name": "门店A", "data": [[8, 82], [10, 85]] }
  ]
}
```

## 雷达图

`xAxis.data` 是维度名；`series.data` 是每个维度的数值。

```json
{
  "schema": 1,
  "title": "能力评估",
  "source": "hr.csv",
  "xAxis": { "type": "category", "data": ["技能", "沟通", "交付", "学习"] },
  "series": [
    { "type": "radar", "name": "张三", "data": [80, 70, 90, 85] },
    { "type": "radar", "name": "李四", "data": [70, 75, 80, 88] }
  ]
}
```

宿主会按每维最大值做 nice 取整（如 85 → 100），不会改数据。

## 漏斗图

```json
{
  "schema": 1,
  "title": "转化漏斗",
  "subtitle": "单位：人",
  "source": "funnel.csv",
  "series": [
    {
      "type": "funnel",
      "name": "人数",
      "data": [
        { "name": "曝光", "value": 1000 },
        { "name": "点击", "value": 320 },
        { "name": "下单", "value": 80 },
        { "name": "支付", "value": 40 }
      ]
    }
  ]
}
```

## 仪表盘

```json
{
  "schema": 1,
  "title": "季度完成率",
  "source": "okr.csv",
  "series": [
    { "type": "gauge", "name": "完成率", "data": [{ "name": "季度目标", "value": 72 }] }
  ]
}
```

只接受 1 个值、0–100；`unit` 只能是 `%`，宿主固定 `detail.formatter: "{value}%"`。

## 柱线组合（combo，宿主扩展）

```json
{
  "schema": 1,
  "title": "接入时延分布",
  "subtitle": "成功接入 986 次 · 柱=次数，折线=占比%",
  "source": "ntn1-5.json · 分析 999 条",
  "xAxis": { "type": "category", "name": "时延档位", "data": ["达标(≤15s)", "高(15-50s]", "超高(>50s)"] },
  "yAxis": { "name": "次数 / 占比%" },
  "series": [
    { "type": "bar", "name": "次数", "data": [442, 259, 285] },
    { "type": "line", "name": "占比%", "data": [44.8, 26.3, 28.9], "smooth": true }
  ]
}
```

请求侧写法：`chartType: "combo"`，每条 series 带 `type: "bar" | "line"`；至少各一条。

