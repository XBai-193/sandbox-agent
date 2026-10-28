# ai-to-echarts 集成：可行性与价值评估

> 结论：**可行，建议采用"技能负责决策 + Python 编译器负责落地 + 宿主负责主题/安全"的分层方案。**
> 已完成 Stage 1（9 种图型全部走技能，含宿主扩展 combo），无新增运行时依赖，242 个测试通过，9 份示例经 ECharts SSR 渲染成功。

## 1. 目标

把 `~/.agents/skills/ai-to-echarts` 的方法论接入 `sandbox-agent`，让**所有交互图生成任务**都由
这个技能完成，同时回答两个问题：

1. 能不能接？代价是什么？
2. 接完值不值？收益落在哪些可观测指标上？

## 2. 现状与差异

`sandbox-agent` 原有的图表链路是自研的：

```text
模型手写 .chart.json（受限 spec）
  → charts/spec.py 校验（7 个顶层字段）
  → build_option 注入暗色主题 / 图例 / dataZoom
  → Vue ChartCard 渲染
```

上游 `ai-to-echarts` 的链路是：

```text
模型/上游给 {categories, series, chartType, unit}
  → Node validate.mjs / build.mjs
  → 完整 ECharts option（固定白色浅色主题）
  → 宿主自己 setOption
```

直接替换会踩到五个硬冲突：

| # | 冲突 | 影响 | 结论 |
|---|---|---|---|
| 1 | 输出物不同：option vs 受限 spec | 直接接会绕开白名单，`formatter` / 外链 / `itemStyle` 重新暴露 | **不能替换宿主校验** |
| 2 | 主题不同：浅色白底 vs 深色透明底 | 白底图在深色界面里像补丁；反过来深色字叠深色底不可读 | 主题必须由宿主注入 |
| 3 | 运行时不同：Node vs Python 容器 | 沙箱镜像没装 Node；`run_skill_script` 只执行 Python 的 `main()` | 需要 Python 编译器 |
| 4 | 图型不同：上游 9 种 / 宿主原 4 种 | 雷达 / 漏斗 / 仪表盘在宿主里原本走 matplotlib | 需扩展宿主 spec 与前端 |
| 5 | 安全模型不同：纯 JSON 信任 vs 白名单重建 | 直接吃 option 等于让模型写前端代码 | 保留宿主白名单 |

因此，"把 skill 原样拷进 `skills/`"不可行；必须做**契约适配**。

## 3. 方案对比

| 方案 | 做法 | 可行性 | 安全 | 维护成本 | 价值 |
|---|---|---|---|---|---|
| A. 直接替换 | 模型写请求，宿主跑 Node `build.mjs`，前端 setOption | 低（宿主无 Node；跨平台差） | 低（完整 option 绕过白名单） | 高 | 仅图型增加 |
| B. 技能 + 编译器（采用） | 技能规定契约与规则；Python `chart.py` 编译成受限 spec；宿主注入主题 | **高** | **高** | 中（需同步上游规则） | **高** |
| C. 只做提示词 | 保留原 spec，SKILL.md 改成写作指南 | 高 | 高 | 低 | 低（仍靠模型自觉，无法强制） |

选择 B 的理由：

- 技能的价值在**规则**（选型、横向、null、单位、拒绝），不在那 230 行 JS；
- 规则落成 Python 后可在容器内跑，且能在测试里逐条钉住；
- spec 仍是唯一跨端契约，主题、安全、dataZoom 继续由宿主统一负责；
- 上游 Node 脚本可作为开发期"黄金输出"对照，生产不依赖。

## 4. 落地架构

```text
skills/ai-to-echarts/
├── SKILL.md                     # 触发条件、工作流、宿主差异
├── references/                  # 契约、选型、排版、模板、自检、反模式、主题
├── examples/                    # 9 份请求 JSON（覆盖 9 种图型）
└── scripts/chart.py             # 确定性编译器（纯 stdlib，容器内直接跑）
```

四层职责：

| 层 | 文件 | 职责 |
|---|---|---|
| 方法层 | `SKILL.md` + `references/` | 告诉模型什么时候用、请求长什么样、规则是什么 |
| 编译层 | `scripts/chart.py` | 校验 / 修复 / 选型 / 横竖决策 / 生成受限 spec；拒绝时给三段式原因 |
| 宿主层 | `src/sandbox_agent/charts/spec.py` | 白名单、限额、PII / 外链拦截、暗色主题、图例、dataZoom、aria |
| 展示层 | `web/src/components/ChartCard.vue` | ECharts 按需注册 7 种图型 + 渲染 + PNG 导出 |

调用链：

```text
模型 run_python 写 /sandbox/work/x.chart.request.json
  → run_skill_script(ai-to-echarts, chart.py, --input ... --out /sandbox/out --name x)
  → /sandbox/out/x.chart.json
  → runtime._sync_artifacts：load_chart() 校验并覆写为 option
  → SSE artifact → ChartCard.setOption
```

## 5. 已完成的改造

### 5.1 技能侧

- 复制并改写 `SKILL.md`：把"输出完整 option"改成"输出宿主 spec"，补充宿主差异、调用示例、
  9 种图型、硬规则与边界。
- 新增 `references/`：`data-contract.md`、`chart-selection.md`、`layout-rules.md`、`templates.md`、
  `checklist.md`、`anti-patterns.md`、`theme.md`。
- 新增 `examples/`：柱、时间折线、饼、横向 TopN、雷达、仪表盘、散点、漏斗、柱线组合，共 9 份。
- 新增 `scripts/chart.py`（约 1000 行）：纯 Python、零依赖，支持
  - 契约校验：未知字段、类型、长度、重复类目、字符串数字、千分位、null 标记；
  - 自动选型：`time` / 时间序类目 → line，其余 → bar；
  - 排版决策：>12 类目或 >6 类目且长标签 → 横向；显式 `horizontal` 优先；
  - 10 种 `chartType` 归一与各自的数据形状校验（含宿主扩展 combo）；
  - 拒绝话术：`无法生成图表 / 原因 / 上游需要` 三段式；
  - stdout 输出 `SUMMARY {...}` 作为唯一结果来源。

### 5.2 宿主侧

`charts/spec.py` 扩展：

- `CHART_TYPES` 从 4 类扩到 7 类（`line/bar/scatter/pie/radar/funnel/gauge`），
  并保留 **bar + line 柱线组合**（compiler 侧对应宿主扩展 `combo`）；
- `xAxis` 支持 `category / value / time`，时间轴强制 `[时间, 数值]` 对且不允许 null；
- 横向条形：`x=value / y=category`，build_option 自动 `inverse: true`；
- 散点：双 value 轴 + `[[x, y]]`；
- 雷达：`xAxis.data` 作维度，按每维最大值做 nice 上界；
- 漏斗 / 仪表盘：无网格，独立主题与标签；
- 兼容历史 **bar + line 柱线组合**（latency 报告依赖它）；
- 仍然拒绝未知字段、外链、PII、超限。

`ChartCard.vue` 增加 `RadarChart / FunnelChart / GaugeChart / RadarComponent` 的具名注册；
仍走异步组件，首屏不受影响。

### 5.3 提示词与工具描述

- `SYSTEM_PROMPT` 的图表一节改为固定四步：读技能 → 写请求 → `run_skill_script` → 引用
  `[[chart:...]]`；明确"不要手写 `.chart.json`"。
- `SKILL_RULES` 增加图表任务必须走 `ai-to-echarts` 的硬约束。
- `run_python` 工具描述同步更新。

### 5.4 测试

- 新增 `tests/test_ai_to_echarts_skill.py`：23 个用例，覆盖 9 种图型、自动选型、横向规则、
  null 跳过、字符串修复、时间轴、combo、拒绝话术、示例全量编译、技能发现与关键词 pin。
- `tests/test_chart_spec.py` 增加 7 个用例：横向、时间轴、散点、雷达 / 漏斗 / 仪表盘、
  柱线组合、混合系列拒绝、仪表盘值域。
- 新增 `tests/test_latency_skill.py` 用例：确认报告的三张图由 `ai-to-echarts` 编译。
- 全量：**242 passed**（基线：Docker 不可用时 199 passed + 12 skipped；Docker 可用后原 12 个用例执行，
  即 211 + 新增 31 = 242）。

### 5.5 access-latency-report（第三点改造）

`--emit spec` 不再手写三张 spec：

- `build_chart_requests()` 生成 1 个饼图请求 + 2 个 combo 请求；
- `build_chart_specs()` 用 in-process import 加载同级 `ai-to-echarts/scripts/chart.py`，
  调 `compile_request()` 生成 spec；
- `run_skill_script` 改为同步**全部**技能（`tools/skills.py`），保证容器内同时存在
  `/sandbox/skills/access-latency-report/` 与 `/sandbox/skills/ai-to-echarts/`；
- `test_agent_e2e` 在真实 Docker 容器里跑通「读技能正文 → 跑 latency 脚本 → 三张图回传」，
  并断言两张 combo 图的 series 类型是 `["bar", "line"]`。

依赖：`--emit spec` 要求两份技能安装在同一父目录；只出单文件 HTML 时用 `--emit offline`，
不依赖 `ai-to-echarts`。

## 6. 可行性判断

| 维度 | 判断 | 依据 |
|---|---|---|
| 技术 | 可行 | Python 3.13 容器可直接跑；零依赖；9 份示例全部编译 + SSR 渲染成功 |
| 安全 | **不降级** | 技能只写受限 spec；宿主白名单、限额、PII / 外链拦截均保留 |
| 兼容 | 兼容 | 旧 spec 仍可用；bar+line 组合保留；access-latency-report 已改走技能且 E2E 通过 |
| 部署 | 无新增依赖 | 不需要 Node / npm / echarts SSR；镜像不变 |
| 可维护 | 中等 | 规则是"移植"而非"直接引用"，上游更新需同步；已有 31 个新增测试兜底 |
| 性能 | 可忽略 | 编译器是纯 CPU 的 JSON 校验/拼装，毫秒级；不增加模型调用轮次 |

### 为什么不用 Node 原脚本

- 沙箱镜像没有 Node，且 `run_skill_script` 按 `runpy` 执行，`.mjs` 直接不可用；
- 宿主进程也不保证有 Node（Web 产物是预构建的，运行时只需要 Python）；
- 为图表链路引入 Node 运行时会破坏"单 Python 进程 + Docker 沙箱"的部署模型。

### 为什么不用完整 option

`ai-to-echarts` 的 option 里允许 `tooltip.formatter`、`itemStyle` 等字符串字段。即使模板是固定的，
只要模型能写 option，就能塞入 HTML / 外链前缀。保留宿主 spec，才能继续用"白名单重建"的方式保证安全。

## 7. 价值收益

### 7.1 能力扩展（可直接感知）

| 能力 | 集成前 | 集成后 |
|---|---|---|
| 横向条形（TopN） | 只能竖向，标签挤压 | >12 类目自动横向，第一项在最上 |
| 真实时间轴 | 类目轴等距，误导不规则时间 | `time` 轴 + 严格递增校验 |
| 散点 | 类目 + 数值，x 无意义 | 双数值轴 + `[x,y]` |
| 雷达图 | 只能 matplotlib PNG | 交互图 |
| 漏斗图 | 只能 matplotlib PNG | 交互图 |
| 仪表盘 | 只能 matplotlib PNG | 交互图 |
| 堆叠柱 | spec 支持但无规则指导 | `stackedBar` + 单系列告警 |
| 柱线组合 | 已有 | 保留 |

### 7.2 质量与一致性

- **确定性**：选型、横竖、单位落点、null 语义、图例规则都由代码执行，不靠模型记忆；
- **拒绝优于猜测**：长度不齐、重复类目、>50 类目、时间轴 null / 乱序、饼图负值等直接拒绝，
  并给出"上游需要"的具体动作；
- **数字不变**：编译器不做除法、缩放、补 0、四舍五入；测试逐值断言；
- **主题统一**：请求里没有颜色 / 字号 / 背景，所有图表与页面同色系；
- **安全边界不变**：完整 option 仍不经过模型手写。

### 7.3 工程效率

- 模型只写请求（字段少、语义清晰），不再手抄 40–60 行 spec，减少格式错误与重试；
- 一次 `run_skill_script` 完成校验 + 编译，失败时回显可直接照做的修复建议；
- 技能按关键词自动 pin（"图表 / 趋势图 / 做一个图"等），小模型也不会跳过；
- 新增测试把规则钉住，后续改 spec 不会悄悄回归。

### 7.4 成本与体积（实测）

| 项 | 数值 |
|---|---|
| 新增运行时依赖 | 0 |
| Python 编译器 | 单文件、纯 stdlib |
| 新增测试 | 31 个（全量 242 通过） |
| ECharts chunk | 564 KB → 591 KB（+27 KB raw / +8.5 KB gzip） |
| 主包 | 155 KB → 158 KB（+3 KB raw / +1.5 KB gzip） |

### 7.5 可观测指标（建议上线后跟踪）

| 指标 | 定义 | 期望 |
|---|---|---|
| 图表采纳率 | 走技能的图表 / 全部图表 | → 100% |
| 图表拒绝率 | `chart_rejected` / (`chart_built` + `chart_rejected`) | 下降 |
| 平均重试次数 | 每张图 `run_skill_script` 调用次数 | 下降 |
| 图表构建耗时 | 编译 + 校验的墙钟时间 | 毫秒级，无明显变化 |
| 前端图表错误率 | ChartCard `error` 状态 / 图表加载 | 下降 |
| 用户改图率 | 同一会话重复生成同一图 | 下降 |

## 8. 风险与缓解

| 风险 | 说明 | 缓解 |
|---|---|---|
| 上游 drift | 上游改契约 / 模板，宿主不知道 | 把 `examples/` 与测试当契约；升级时先跑 Node 对照，再改 Python |
| 双实现 | JS 与 Python 两套规则可能不一致 | 当前只把 Python 作为生产权威；Node 仅作开发期参考；后续可加 fixture 对照 |
| 主题分叉 | 上游浅色、宿主深色 | 明确"请求不写样式"；主题只在宿主一处维护 |
| 50 类目上限 | 原有 spec 允许 500 点，新技能更严 | 时间轴放宽到 500；普通类目先聚合；错误信息给出替代方案 |
| 图型视觉差异 | 雷达 / 漏斗 / 仪表盘是新渲染路径 | 9 份示例 SSR 渲染通过；上线前建议人工看 3 张实图 |
| 提示词硬编码 | 系统提示写死 `ai-to-echarts` 名称 | 技能目录存在时才拼 `SKILL_RULES`；改名需同步提示词与测试 |
| 跨技能依赖 | `access-latency-report --emit spec` 需要同级 `ai-to-echarts` | 已让 `run_skill_script` 同步全部技能；缺依赖时给出可操作报错；`offline` 模式不受影响 |

## 9. 验收与复现

```bash
# 全量测试
.venv/Scripts/python.exe -m pytest -q

# 编译 9 份示例（宿主机）
.venv/Scripts/python.exe skills/ai-to-echarts/scripts/chart.py \
  --input skills/ai-to-echarts/examples/01-region-bar.request.json \
  --out /tmp --name demo

# 前端类型检查 + 构建（需 Node；本次实测通过）
cd web && npm run build
```

本次验证结果：

- `pytest -q`：242 passed；
- 9 份示例全部通过 `validate_spec` / `build_option`，并用 ECharts 5.6 SSR 渲染出 SVG；
- `vue-tsc --noEmit` + `vite build` 通过；
- 真实 Docker E2E：`test_agent_e2e` 跑通 latency 技能，三张图回传，两张 combo 图为 `bar + line`。

## 10. 结论与后续

**建议保留本次集成。** 它把"图表怎么选、怎么排版、什么时候拒绝"从提示词里的软约束，
变成了可测试的确定性代码；同时没有牺牲宿主的安全边界与暗色主题。

后续优先级：

1. **人工视觉验收**：雷达 / 漏斗 / 仪表盘各看一张真实数据图，确认标签不重叠；
2. **Node 对照 fixture**：在 CI 有 Node 时，用上游 `build.mjs` 对 9 个请求产出 option，
   与 Python 编译器 + 宿主 build_option 的关键结构做对照（开发期，不进生产）；
3. **更多 E2E**：`test_agent_e2e` 已覆盖 latency 技能的 `--emit spec` 链路；可再补一个
   "用户直接要求画图 → 模型写请求 → 调 chart.py" 的真实容器用例；
4. **技能路由**：若后续出现多个图表技能，把"图表任务必须走技能"从提示词提升为工具层路由，
   避免模型绕过。

