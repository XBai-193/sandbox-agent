# 设计决策记录（ADR）

每条包含：背景 → 决策 → 代价 → 被否决的替代方案。按影响面排序。

---

## ADR-001 用常驻内核会话，而不是每次执行新建容器

**背景**：追问"只看华南"时，如果每轮新建容器，就必须重读 Excel、重算中间结果。

**决策**：`InteractiveSandboxSession`（IPython runner + 文件通道），一会话一容器。

**代价**：容器常驻占内存（默认 2GB 上限）；内核崩溃会牵连后续轮次；启动多 ~1.2s。

**否决**：

- 每次 `SandboxSession.run()`：变量不保留，多轮体验差，且每次都要重新拷贝文件。
- 自己写 Jupyter kernel 客户端：重复造轮子，且要处理 ZMQ、端口、鉴权。

---

## ADR-002 用 LangChain 1.x `create_agent`，不用 AgentExecutor / 手写循环

**背景**：LangChain 1.0 移除了 `AgentExecutor`、`create_tool_calling_agent`；网上大量教程仍是旧 API。

**决策**：`create_agent(model, tools, system_prompt)`，底层是 LangGraph 图，通过 `recursion_limit` 控制步数。

**代价**：API 变动快；调试要靠 `result["messages"]` 自己解析。

**否决**：

- 手写 ReAct 循环：要自己处理 tool_calls 解析、并行调用、错误回填，收益低。
- 旧版 `AgentExecutor`：当前版本已不存在。

---

## ADR-003 工具面保持最小：3 个核心工具 + 2 个技能工具

**背景**：工具越多，模型选择成本越高、误用越多；但工具太少又会逼模型做不该做的事。

**决策**：  
核心三件——`list_data_files`（感知）、`inspect_data_file`（低成本感知）、`run_python`（唯一执行入口）。  
技能机制上线后固定追加两个——`read_file`（只读 `/skills/`）、`run_skill_script`（跑技能自带脚本）。  
两者都只在 `skills/` 非空时注册，且都**不提供写能力**：`read_file` 做前缀与 `resolve()` 双重校验，  
`run_skill_script` 只接受技能名 + `scripts/` 下的文件名，参数逐项 `repr` 转义。

**代价**：技能工具给"执行"开了第二个入口（虽然只是包装好的 `runpy`），需要靠 ADR-015 的信任边界兜住。

**代价**：模型必须自己写 pandas；复杂任务需要多次调用。

**否决**：

- 给 `read_file` / `write_file` / `list_dir` / `shell` 一堆工具：攻击面变大，且大部分能力 `run_python` 已覆盖。
- 只给 `run_python`：模型容易猜错文件名、读错 sheet，多烧 1-2 轮。

---

## ADR-004 静态审查只拒绝"明显危险"，语法错误直接放行

**背景**：正则/关键词审查容易误杀（列名叫 `socket_count`），也挡不住刻意构造。

**决策**：AST 审查；网络模块、子进程、越界删除、敏感路径 → 拒绝；`eval/exec` → 仅告警；`SyntaxError` → 放行，让沙箱回显真实错误。

**代价**：不是安全边界，绕过手段存在；维护规则表有成本。

**否决**：

- 纯黑名单正则：误杀率高，模型被迫写绕弯的代码。
- 完全不做：模型会先撞 90s 超时或拿到晦涩 OSError，浪费轮次。

---

## ADR-005 保留 `DAC_OVERRIDE` capability

**背景**：llm-sandbox 的 Docker 后端硬编码 `user="root"`，而镜像工作目录属于 uid 1000；  
`cap_drop: ALL` 后 root 也无法写入，交互内核起不来（实测报 `Failed to start interactive runtime`）。

**决策**：`cap_drop: ALL` + `cap_add: ["DAC_OVERRIDE"]`，与上游官方示例一致。

**代价**：容器内 root 可无视文件权限位；但无宿主挂载、无网络、无其他 capability，影响被限制在容器内。

**否决**：

- 全丢 cap + 目录 0777：为了绕权限把工作目录变成全局可写，更糟且会掩盖问题。
- 改 llm-sandbox 源码/子类覆盖 `user`：与版本强耦合，升级即坏。

---

## ADR-006 文件结构探察放在宿主，不做成沙箱调用

**背景**：模型第一次接触 Excel 时最常见错误是读错 sheet、把表头当数据。

**决策**：`inspect_data_file` 在宿主用 pandas 读前 200 行，输出工作表、列名、dtype、缺失数、前 5 行。正式计算仍在沙箱。

**代价**：宿主多一个 pandas 依赖；预览与沙箱读取可能因编码/引擎差异不一致（已在工具里注明"总行数请在沙箱统计"）。

**否决**：

- 让模型自己写 `pd.read_excel(sheet_name=None)`：多一次执行往返，且它经常忘记。
- 完全在沙箱做预览：需要把结果再回传解析，链路更长。

---

## ADR-007 历史按"轮"裁剪，不做摘要

**背景**：长对话会撑爆上下文；但直接 `messages[-N:]` 会把 `AIMessage(tool_calls)` 和对应  
`ToolMessage` 拆开，OpenAI 兼容接口直接 400。

**决策**：以 `HumanMessage` 为界切轮，只保留最近 N 轮（默认 8）；不做 LLM 摘要。

**代价**：早期结论会丢；模型若凭记忆复述数字可能出错（提示词已要求"需要旧结论就重算"）。

**否决**：

- 全量保留：上下文线性膨胀，成本和延迟都不可控。
- LLM 摘要：多一次调用、可能篡改数字，且难以验证。

---

## ADR-008 容器异常后自动重建，并显式告知"变量已丢失"

**背景**：容器可能因 OOM、Docker 重启、内核崩溃失联。静默重建会让模型基于不存在的变量继续推理，  
产生"看起来没问题"的错误答案——这是最危险的一类失败。

**决策**：捕获 `SandboxError/ContainerError/DockerException` → 重建容器 → 重放已上传文件 →  
在工具回显里写明"变量已丢失，请重新读文件"。

**代价**：重建耗时 1-2s；模型需要多一轮重读。

**否决**：

- 直接抛错给用户：多轮对话被迫中断。
- 静默重建：模型会引用幽灵变量，错误极难发现。

---

## ADR-009 产物只从 `/sandbox/out` 回传

**背景**：模型可能写任意路径；无差别回传会把容器内临时文件、甚至敏感内容带到宿主。

**决策**：只扫描 `/sandbox/out`，按 `(size, mtime)` 增量回传，落到 `workspace/<sid>/artifacts/`。

**代价**：模型必须知道这个约定（提示词与工具描述里都写了）；写错位置就拿不到产物。

---

## ADR-010 交互图表走「沙箱写 .chart.json + 宿主校验」，不新增工具

**背景**：需要把 matplotlib 静态图换成交互图。候选：(a) 新增 `render_chart` 工具；  
(b) 模型在 `run_python` 里把受限 spec 写成 `/sandbox/out/*.chart.json`；(c) 模型自由写完整 ECharts option。

**决策**：选 (b)。沙箱只写 spec，宿主 `_sync_artifacts` 校验后**覆写为最终 option**，前端只做 `setOption`。  
matplotlib 保留给箱线图、热力图、多子图、3D 等 ECharts 表达力不足的场景。

**依据**：

- 工具参数必须由模型逐字生成：500 个点约 15KB token，且数字要经模型"手抄"一遍——这是静默错图的高发点。  
  写文件则数字全程由 pandas 搬运，不经过上下文。
- 维持 ADR-003（只暴露 3 个工具）与 ADR-009（产物只从 `/sandbox/out` 回传），不引入第二套产物通道。
- 校验集中在宿主一处：字段白名单、限额、危险前缀、主题注入，前端拿到的是已定稿内容。

**代价**：

- 校验发生在产物同步时，反馈随 `run_python` 回显，比工具调用内即时反馈晚一步；
- 模型必须掌握 spec 格式（提示词里给了 12 行模板与限额）；
- 需要维护校验器与类型枚举（每加一类图要同步改校验与前端注册）。

**否决**：

- 自由 option：无法校验，`formatter`/`image://` 打开注入面，服务端也判断不了"这是不是一张图"。
- 新增工具：破坏 ADR-003 的工具预算，且数据要过模型上下文。
- Plotly / pyecharts：容器断网装不了；产出 HTML 还要处理同源脚本执行风险。

---

## ADR-011 ClickHouse 走宿主直连，不接 MCP

> **状态：已被 [ADR-026](#adr-026-clickhouse-改走-mcp-网关db-hub-mcp) 取代（2026-11）。**
> 当时的结论仍然成立——它记录的能力差距（无流式游标、无结构化错误码、每次调用新建会话）
> 正是新方案要付的代价；改道的原因见 ADR-026 的"背景"。

**背景**：需要把 ClickHouse 作为数据分析数据源。候选：  
(a) 接 `mcp-clickhouse`（stdio 子进程或独立 HTTP 服务）；  
(b) 宿主侧直接用 `clickhouse-connect` 写工具。

**决策**：选 (b)。容器保持 `network_mode=none`，ClickHouse 由宿主进程直连，  
小结果以文本表格回给模型，大数据导出 parquet 再经 `runtime.upload()` 进沙箱。

**依据（基于实测，不是推测）**：

- MCP 的 4 个工具本质都是 `system.*` 查询，自己实现约 30 行 SQL；  
  它**没有** driver 的三项关键能力：
  1. `query_limit` 兜底（实测只对无 LIMIT 的查询生效，不能靠它做唯一限额）；
  2. `query_df_stream` 分块读（MCP 只能返回全量 JSON 字符串，几十万行先在 MCP 进程物化）；
  3. `exc.code` 结构化错误码（MCP 只能正则解析返回文本）。
- MCP 的净成本：默认端口 8000 与本项目 Agent 服务**直接冲突**；HTTP transport 强制三选一认证  
  （`AUTH_TOKEN`/`FASTMCP_SERVER_AUTH`/`AUTH_DISABLED`），全缺则启动失败；`ALLOWED_HOSTS`  
  不配就返回 421 且报错看不出原因；多一个进程、多一份日志、限额配置要写两处。
- 实测数据：`clickhouse-connect` 在 240ms 内导出 76,770 行到 parquet（261KB）；  
  `readonly=1` 由服务端强制（写操作返回 code 164）；大整数保精度（无 JS 2^53 问题）。

**代价**：

- 放弃"协议标准"这块招牌；若将来要让 Claude Desktop / Cursor 也访问同一个库，需要另写一个  
  MCP server 把查询能力**暴露出去**（方向相反，约 80 行）。
- 自己维护 SQL 方言知识与错误码表（约 30 行 SQL + 9 类错误映射）。

**何时应该改回 MCP**（触发条件，留档）：

- 公司已有统一 MCP 网关，ClickHouse 要同时服务多个客户端；
- 凭据必须集中托管、不在每个应用里；
- 需要换 LLM 框架但不想改数据接入代码。

---

## ADR-012 大数据导出不复用 ingest.stage_file

**背景**：从 ClickHouse 导出的 parquet 也要进沙箱，看似可以复用用户上传的 `stage_file`。

**决策**：不复用。导出物直接写 `session.directory/exports/`，构造 `StagedFile` 后调  
`runtime.upload()` 并登记 `session.uploads`。

**依据**：`stage_file` 的语义是"用户上传 → 拷贝到共享 `data_dir` → 同名去重"。  
导出物不是上传、不该跨会话共享、也不需要哈希去重。复用会让数据落进错误目录，  
还会让 `inspect_data_file` 对"上传件"的假设失真。

**代价**：多一个 `Session.register_exported()` 方法（约 10 行），但语义清楚。

**否决**：

- 回传整个 `/sandbox`：噪声大，且把输入数据复制一遍。
- 不回传、只给容器内路径：用户拿不到图。

---

## ADR-010 用脚本模型做端到端测试

**背景**：真实 LLM 输出不稳定、要花钱、可能额度不足；用它做 CI 会让测试又慢又飘。

**决策**：`ScriptedChatModel` 按预设返回 `AIMessage`（含 `tool_calls`），配真实容器跑完整链路。

**代价**：测不到"模型会不会正确分析"；只测 harness。

**否决**：

- 真实模型做 e2e：不确定性与成本都不可接受。
- 全部 mock 掉沙箱：测不到文件拷贝、内核状态、产物回传这些最容易坏的环节。

> 模型能力应单独用评估集衡量（`evals/`），两者不要混在一起。

---

## ADR-013 容器池 + 会话租约（12 个容器服务 50 个会话）

**背景**：原实现的容器数 = 会话数。50 个用户意味着 50 个常驻容器、约 8.5GB 常驻内存，  
而开发机的 Docker VM 只有 8.32GB；`max_sessions=3` 又会把第 4 个人挤掉（再提问 404）。  
实测单个容器空转 47MB、import pandas 后 124MB、跑一次小文件分析 170MB，1:1 不可行。

**决策**：容器从池里按租约借，租约与"会话"解耦。

- 建会话只登记目录与历史（毫秒级），首次提问/上传才 `LeasePool.acquire()`；
- 会话粘住容器直到空闲超时（`LEASE_IDLE_TTL_S`）或池压力回收；租约内变量保留；
- 归还时 `CleanKernelSession` 杀 runner、清 `commands/results` 与 `/sandbox/{data,work,out}`，  
  保留 `.sandbox-venv`（清掉就等于放弃预热，断网装不回来）；
- 池满按 `POOL_ACQUIRE_TIMEOUT_S` 排队，SSE 推 `queued` 事件，超时给明确错误；
- 池复用 `llm_sandbox.pool` 的容器创建与预热，但**不覆盖** `_create_session_for_container`  
  （它靠 `session.container=None` 摘钩，交互会话的真容器在 `_backend_session.container`，  
  覆盖会导致池容器被 close 掉）。

**代价（明确承认）**：

- 变量会随租约回收丢失：复用了现有"变量已丢失、文件已重放"的提示链路；
- 池是进程内的：`uvicorn --workers > 1` 会让容量乘上进程数，只支持单进程；
- 依赖上游三个私有成员（`_destroy_container/_lock/_pool`）做脏容器销毁，升级 0.3.x 需重跑集成测试。

**否决**：

- **直接提升 `max_sessions`**：内存与冷启动都不可行，且没有解决"建会话串行 1.8s"。
- **`PooledSandboxSession`**：它产出普通 `SandboxDockerSession`，没有常驻 IPython 内核，  
  多轮变量保留会失效。
- **自建池**：约 300 行并发代码；而"干净内核"的难点（旧 runner 未被杀、commands 被重放、  
  pid 被覆盖）全在 `InteractiveSandboxSession` 里，自建池一行都省不掉。
- **多会话共用一个容器**：`/sandbox/data`、`/sandbox/out`、同一 `mem_limit`、同 uid=root  
  都会被共享，跨用户可互读文件、产物串台、一个 `groupby` 就让全员 OOM。

> 总开关：`POOL_ENABLED=0` 立即回到旧行为，数据格式（`workspace/<sid>`、`trace.jsonl`）无迁移。

---

## ADR-014 容器一次性使用（租约结束即销毁）

**背景**：ADR-013 的池复用同一批容器。实测（两个会话、`pool_size=1`、必然复用）发现：  
租户 A 在 7 个位置写文件，租户 B 能读到其中 5 个——

| 路径                         | 首版清理后  | 原因                             |
| -------------------------- | ------ | ------------------------------ |
| `/tmp`                     | **泄露** | tmpfs 随容器存活，且 policy 把它列为合法工作区 |
| `/sandbox/state`           | **泄露** | 镜像预留目录，未在清理清单里                 |
| `/sandbox/.cache/mpl`      | **泄露** | matplotlib 缓存，未清理              |
| `/sandbox/.sandbox-venv`   | **泄露** | 必须保留（断网装不回来），必然可写              |
| `/home/sandbox`            | **泄露** | 未清理                            |
| `/sandbox/{data,work,out}` | 干净     | 逐次 `find -delete`              |

根因不是"漏了几个目录"：**只要容器可写层被复用，就永远存在下一个没被想到的路径**  
（`site-packages`、`/etc`、`/opt`…）。逐个清理是在和攻击面赛跑。

**决策**：默认 `POOL_REUSE_CONTAINERS=0`，**租约结束即 `docker rm -f`**，  
池只维护"从未被任何人用过"的预热容器。下一个会话拿到的容器从镜像重新长出来，  
可写层不存在任何前人的字节。

- 一次性模式下跳过 `CleanKernelSession` 的重启与清理（新容器没什么可清），  
  每个租约只付内核 bootstrap（~1.3s）；
- 复用模式（`=1`）保留：重启容器 + 清 `data/work/out/state`、`.cache`、`/root`、  
  `/home/sandbox`，并限制 `POOL_REUSE_LIMIT` 次后换新——只适合单人/开发；
- 曾尝试 `read_only=True` + 全量 tmpfs，隔离更强，但 Docker 的 archive API 会拒绝  
  向只读根写（`400 container rootfs is marked read-only`），而 llm-sandbox 用  
  `put_archive` 往 `/sandbox/data` 传文件，即使该路径是 tmpfs 也一样被拒。  
  除非重写 `copy_to_runtime` 走 `exec` stdin，否则不能用。

**代价**：

- 每次租约多一次容器创建/销毁（实测 create+start 0.38–0.52s，批量销毁 0.4s/10 个）；
- 预热容器在空闲时各占 ~47MB（只有容器，没有内核）。

**否决**：

- **只清 venv + 定期换容器**：清不干净 `site-packages` 等可写层路径，只是把窗口缩小。
- **venv 打指纹比对**：能抓住写 venv，抓不住写别处；且可被 `os.utime` 绕过。
- **只读根 + tmpfs**：见上，被 Docker archive API 卡住。

> 门槛很低：`POOL_REUSE_CONTAINERS=1` 可换回复用模式，代价是接受"可写层可能残留"。

---

## ADR-015 技能即数据：复用 deepagents 的 `SkillsMiddleware`，不换 `create_deep_agent`

**背景**：接入时延分析这类问题，口径必须固定（阈值、分档、主因判定规则），不能每轮靠模型临场发挥。  
需要一层"按需加载的方法论"，且这份方法论要能被非开发者（运维/业务）修改，不需要发版。

**决策**：

- 技能放在仓库 `skills/<name>/SKILL.md`（Agent Skills 规范：name 必须等于目录名、description ≤1024），  
  `scripts/`、`references/` 随技能走；运维改文件即生效。
- 只引入 deepagents 的 **`SkillsMiddleware`**：它把 name/description 注入系统提示，  
  模型匹配后用 `read_file` 读全文（渐进披露），并支持 `pinned_skills` 把正文强制塞进对话。
- 仍用 `create_agent` + 自建 Docker 沙箱，**不**改用 `create_deep_agent`。
- 每轮用关键词匹配命中技能时 pin 一次（`session.pinned_skills` 去重），pin 注入的 HumanMessage  
  不写回历史（`lc_source == "pinned_skill"`）。

**代价**：

- 依赖 deepagents 0.x（锁 `<0.8`），并连带 `langchain-anthropic`、`langchain-google-genai` 两个 provider SDK；
- 技能脚本在 `skill_main` 命名空间执行，`if __name__ == "__main__"` 不触发，脚本必须暴露 `main()`；
- `skills/` 从"数据"升级为**受信代码**（脚本不过 `scan_code`），只能靠 code review 把关。

**否决**：

- **整体换 `create_deep_agent`**：会引入 FilesystemMiddleware（按 backend 直接读写宿主文件，  
  官方示例就是 `root_dir="/"`）、SubAgent、Summarization，并把 `recursion_limit` 拉到 9999，  
  与本项目"代码只在容器里跑"的安全模型和 `max_steps`（单轮超级步预算，默认 100）直接冲突。
- **把口径硬编码进 `prompts.py`**：每个会话都要背这段 token，改一次要发版，且无法复用。
- **零依赖自建 skill 加载器**：约 170 行可控，但会得到一份不兼容 Agent Skills 规范的私有格式；  
  仅作为 deepagents 出问题时的降级预案（把 `SkillsMiddleware` vendor 进 `src/sandbox_agent/vendor/`）。

### 追加（2026-10-30）：description 只写"路由信息"，判定细则写正文

`access-latency-report` 的 description 一度写到 338 字，塞进了"触发口令严格限定 + 四条反例清单"。
实测（同一问题、`temperature=0`、`reasoning_effort=medium`）：模型在思考里把同一条口令**重复引用 12 次**，
依次得出"不命中 → 但意图明显符合 → 不命中"，直到把 8000 token 输出预算烧光
（`finish_reason=length`、正文只剩 209 字）。把描述压到 92 字、细则移进正文后，同一问题思考 236-254 字、
一次判定即进入执行（`finish=stop`）。

约定：**description 只回答"这个技能做什么、什么时候用"（≤240 字）；判定细则、反例、口径全部写进
SKILL.md 正文**——正文只在命中后才被读取，不占每轮上下文，也不会诱导模型逐条比对。
`tests/test_skills.py::test_skill_description_stays_routing_sized` 守住这条。

### 追加（2026-11-01）：`create_deep_agent` 复核——论据更新，决策不变

用锁定的 deepagents 0.7.30 源码（`graph.py`、`middleware/subagents.py`）复核上文对 `create_deep_agent`
的否决理由：宿主读写一条已过时、SubAgent 一条可以更硬、9999 一条软化、Summarization 一条仍成立。
**决策不变**——`create_deep_agent` 只是 `create_agent` 外面加一组默认中间件，价值就是这组默认意见，
而本 ADR 恰好逐条否决这些意见；想要的部件（`SkillsMiddleware`）已提取在用，其余部件可单件引入。

**论据更正**：「FilesystemMiddleware 按 backend 直接读写宿主文件」已过时——0.7.30 默认
`backend=StateBackend()`（虚拟态，不落宿主盘）。换成三条仍然成立的硬论据：

- **工具面纯叠加、不可剔除**：`tools=` 只增不减，内置文件六件（`ls`、`read_file`、`write_file`、
  `edit_file`、`glob`、`grep`）加 `execute`、`task` 直接叠在本项目 5-8 个工具上；`FilesystemMiddleware`
  是受保护脚手架（profile 剔除抛 `ValueError`），只能传自定义实例清空工具集——等于与框架对抗。
- **`read_file` 同名冲突**：本项目技能工具 `read_file`（宿主 `/skills/` 白名单）与内置版本同名不同义，
  OpenAI 接口要求函数名唯一；即便网关放行，系统提示教的渐进披露路径也会被内置版本劫持。
- **`execute` = 容器内任意 shell**：sandbox backend 的 ls/grep/read 全由 `execute()` 派生，
  绕过 `policy.py` 只审 `run_python` 的面，违背 ADR-003 的工具面最小化。

**新增最硬论据**：子代理（`task`）的结果只以**最终一条 ToolMessage** 回到父线程，中间工具输出留在
子代理自己的 thread 里——`verify.py` 证据池与 `record_turn` 轨迹对子代理内部全部失明，直接凿穿
「值由代码算出、模型只起名字」这条硬约束。数字溯源与轨迹扩展到嵌套图之前，子代理不可引入。

**论据软化**：`recursion_limit=9999` 可被运行时 config 覆盖（runner 每轮已传 `max_steps`），
降级为"陷阱默认"。**事实更正**：planning/todo 已不在 0.7.30 默认栈里——`TodoListMiddleware`
属 langchain 本身，普通 `create_agent` 一样可单件引入。

**单件引入路径**（真实需求出现时的重评触发条件，都不需要换入口）：

| 需求 | 单件方案 | 前置条件 |
| --- | --- | --- |
| 工具调用参数偶发畸形 | deepagents `PatchToolCallsMiddleware` | 无 |
| PG 长线程 checkpoint 增长 | `DeepAgentState`（DeltaChannel，O(N²)→O(N)） | 存量 thread 回放兼容性 spike |
| 长会话模型失去早期上下文 | langchain `SummarizationMiddleware` | 修订 ADR-007，与按轮裁剪定分工 |
| 重活不污染主上下文 | deepagents `SubAgentMiddleware` | 证据池与轨迹先支持嵌套图 |

---

## ADR-016 轨迹记到「可回放」：代码正文 + stdout 尾部 + 每轮问答

**背景**：原 `exec` 事件只记 `code_sha` / `code_chars` / `stdout_chars`。人能看出"跑过一次、成功、
2104ms"，但看不出"它到底算了什么、结果是什么"；`session.history` 又只在内存，进程一退问答对就没了。
后果不是"少了个功能"，而是**任何事后复核都退化成请当事人回忆，任何评估都没有输入**。

**决策**：

- `exec` 事件在 `TRACE_PAYLOAD=1`（默认）下追加 `code`（截 4000 字符，**留头**）与 `stdout_tail`
  （截 2000 字符，**留尾**——关键数字与 traceback 都在末尾）；截断时另记 `code_truncated` /
  `stdout_truncated` 布尔，不静默丢内容。
- 每轮在 `execute_turn` 收尾落一条 `turn` 事件，**失败与中断分支也落**：
  `turn_id` / `status` / `question` / `answer` / `tool_calls` / `executions` / `duration_ms` / `tokens`。
- `turn_id` 由 `Session.turn_seq` 自增。`exec` 的序号只在本轮内唯一，靠它才能把一轮问答与它产生的
  所有执行对齐。

**依据**：可回放是复核与评估的前提，不是附加功能。哈希只能证明"是同一份代码"，证明不了"算了什么"；
而 `evals/` 要跑起来，第一步就得有"问什么、答什么、跑了什么"这三个字段。

**代价**：

- 轨迹体积约每轮 +20KB（5 次执行计）。
- `stdout_tail` 可能含用户数据，留存策略需与 PII 要求对齐；`TRACE_PAYLOAD=0` 可退回只留骨架
  （sha + 长度），代价是轨迹失去回放能力。
- `tokens` 依赖 provider 返回 `usage_metadata`，不返回时记 `null` 而**不伪造 0**——评估时能区分
  "没用量"与"用量为零"。

**否决**：

- 只加 `turn` 不存代码与 stdout：能复盘"问了什么"，复盘不了"为什么是这个数"。
- 全量存代码与 stdout（不截断）：单轮可达 MB 级，且大部分是无关噪声。
- 换成 SQLite / OTel 再记：单进程阶段先把**字段**补全，换存储解决不了"根本没记内容"。

---

## ADR-017 图表引用由宿主校验，不信任模型写的占位符

**背景**：正文用 `[[chart:文件名]]` 引图，前端按 `artifactKey` 做宽松匹配（去目录、去 `.chart.json`、
去扩展名、转小写）。模型写错一个名字，前端只能显示"缺失"，宿主不拦、不记、也不告诉模型——
一个笔误直接进了用户界面。

**决策**：`execute_turn` 拿到最终回答后，用**本会话 artifacts 全集**比对占位符，未命中的引用删除，
并把被删的引用记进 `turn` 事件的 `dropped_refs`。

- 整行只有失效引用时连行一起删；行内混排只删引用本身，文字保留。
- 归一规则与前端 `artifactKey` **保持一致，不收紧**：模型时常漏扩展名，严格比对会造成误杀。
- 若删完正文为空，保留原文——宁可让前端显示"缺失"，也不发一条空回答。

**依据**：纯确定性校验、零 LLM、可单测，是"提议者—审核者分离"里最便宜的一次落地；
且它复用 `charts/spec.py` 已有的思路：**产出物必须经过一次不信任它的检查**。

**代价**：

- 用会话全集而不是本轮新增：跨轮引用历史图不会被误删，但"同名文件被覆盖"仍算有效。
- 前端与宿主各有一份归一规则，改一处必须同步另一处（已在 `runner.artifact_key` 与
  `ChatMessage.vue` 的注释里互相标注）。

**否决**：

- 让模型自己检查引用：它看不见 artifacts 清单，只能猜。
- 严格比对完整文件名：误杀率高，模型漏扩展名是常态而非错误。
- 交给前端静默丢弃：用户看到的是"图没了"，没人知道为什么，也不会沉淀成回归用例。

---

## ADR-018 数字溯源先做探针，不直接进循环

**背景**：`prompts.py` 要求"每个数字必须能在 stdout 找到出处"，但这是软约束——模型编一个数，
系统照单全收。直觉上的解法是在循环里加校验、不通过就让它重算；但在误杀率未知时，
每一次误杀都等于白花一次模型调用与十几秒延迟，用户体感是"变慢了还答得更差"。

**决策**：先只做**探针**——统计答案里的数字能否在本轮工具输出中找到出处，结果写进 `turn` 事件的
`number_check`，**不改答案、不重试、不抛异常**。统计把数字分成三类：

| 类别 | 判定 | 含义 |
|---|---|---|
| `matched` | 在证据池里直接命中（按答案书写精度定容差，允许四舍五入） | 有出处 |
| `derived` | 不在池里，但可由池中两数经一次加/减/乘/除还原 | 模型自己的心算 |
| `unmatched` | 两者都不成立 | **需要人看的部分** |

`ratio = unmatched / total`，`samples` 给出未命中的原文写法。

**实测（2026-10-28，真实模型 qwen3.8-27b，14 轮 / 3 个会话 / 4 类问法）**：

| 版本 | 口径 | 数字总数 | 未命中 | 占比 |
|---|---|---|---|---|
| v1 | 只比本轮证据、不认量纲 | 237 | 32 | **13.5%** |
| v2 | 认「万/亿/千/秒」、修 LaTeX 千分位、证据含历史 | 260 | 6 | **2.3%** |

- v1 的 32 个未命中里**没有一个是编造**：5 个是跨轮复述（`288`、`26.7%`、`16.1%`），
  8 个是单位换算（`14.47 万元` vs `144673` 元、`35.5 秒` vs `35544` ms），
  4 个是 LaTeX `452{,}493` 被正则切成 `452`+`493` 两块碎片，其余是派生与元信息（`data.total=5070`）。
  按"被标记即误报"算，**误报率 100%**。
- 若按当初设想的 15% 阈值拦截，14 轮里有 2 轮会触发（趋势异常 70%、多轮-3 46%），
  而这两轮的回答经核对全部正确——**用户只会体感到"变慢且答得一样"**。
- v2 残留的 6 个同样不是编造：`108.36万` 是 `1,083,591` 的万元写法但当时的合计没进本轮输出；
  `12.90` / `9584` 是表格列头写了「秒」而单元格里没有单位，探针无从判断量纲。

**这一轮改掉的三个探针缺陷**（都是实测暴露的，不是想出来的）：

1. 量纲词没识别 → 加「万/亿/千/秒/分钟/小时」，并**同时**保留原值与换算值两个候选
   （只保留换算值会漏判"证据里本来就写 14.47 万"的情形）。
2. LaTeX `{,}` 千分位被正则切碎 → 抽取前统一还原成 `,`，一次假警报变回一个数字。
3. 证据只取本轮 → 改为回看最近 24 条工具输出。模型能看到历史，引用上一轮算出的总额是合法行为。

**依据**：先测量再决定阈值，是这个项目一贯的做法（ADR-011 用实测数据否掉 MCP，
ADR-014 用泄露实验否掉容器复用）。校验器一旦进循环就会影响体验，它必须先用数据证明自己值得。

**代价**：

- 每轮多一次全文扫描，池 200 量级时约 10–50 ms（`_is_derived` 对每个未命中数遍历池，
  用二分定位候选，不做 O(n²) 两两组合）。
- 只做两数运算，三项求和、加权平均还原不了（实测 `71.8%` = 两条产品线占比之和 / 总额 就属于这类漏判），
  会落在 `unmatched` 里——这是刻意的漏报：宁可让人多看一眼，也不要把编造错判成心算。
- 单位在列头、数字裸写的表格（`12.90` 而列名是「秒」）无法判断量纲，仍会误报。

**否决**：

- **直接拦截并重试一次**：实测误报率 100%，升级后每一次拦截都是在惩罚正确回答。
- **只做字符串精确匹配**：`99.24` 与 stdout 的 `99.2412` 会被判不一致，误杀率极高。
- **用 LLM-Judge 判断数字有没有出处**：又贵又慢，而且把"能否验证"交给了同一个会犯错的模型。
- **继续加规则把 6 个残留也吃掉**（列头单位、三数派生）：那是在对 14 轮样本过拟合，
  换一份数据就会冒出新的一批。到此为止，剩下的交给人工看样本。

### 漏报实验：13 个受控编造样本

误报率高不代表探针没用，还得测它抓不抓得住真编造。做法：取 6 轮真实回答，对每轮里
**有出处**的数字做受控变异（末位 +1、×0.83），并逐一验证变异后的值确实不在证据池里
（改完仍在池里的算硬负样本，不计入统计），共得到 13 个有效样本。

| 配置 | 检出 | 检出率 |
|---|---|---|
| 开派生解释 | 3/13 | **23%** |
| 关派生解释 | 13/13 | **100%** |

代表性漏检：凭空注入的 `87.3%`、末位篡改的 `99.24→99.25`、`48.1%→39.9%`。
它们都被"池里某两个数做一次四则运算"解释掉了——池有 222 个数时，两两四则组合接近 5 万种，
足以覆盖很大一片取值。

代价是可疑率从 0 回到约 15%（6 轮 150 个数字里 23 个，全部是模型心算：
`2.2 倍`、`61.9%`、`38.1% 环比`、`24.1 万` 换算等）。

### 试过但没走通：把派生限制在"单条工具输出"内

合并池的偶合来自"222 个数两两四则 ≈ 5 万种组合"。看起来合理的修法是缩小作用域：
**命中仍用全池**（引用上一轮的数字是合法的），但**派生只允许在同一份工具输出内部成立**——
模型的心算（`35.2 + 26.7 = 61.9`）本来就发生在同一次计算的输出里。

实测（6 轮 / 145 个数字 / 12 个受控变体）：

| 配置 | 可疑数 | 检出 |
|---|---|---|
| 关派生 | 27（18.6%） | 12/12 = 100% |
| 分段派生 | 8（5.5%） | **0/12 = 0%** |
| 合并派生 | 6（4.1%） | 0/12 = 0% |

可疑率确实降下来了，但检出也归零：单条 `exec` 的输出本身就是上百个数（一张 288 行的表
就有上千个单元格值），两两组合仍有几千种，偶合概率没有实质变化。
**缩小作用域解决不了这个问题**——它不是"池太大"，而是"两数运算的表达力太强"。

这个负结果的价值在于排掉一条看起来最合理的改进路径：再往"按段落切""按句子切"走，
只会把池越切越小、心算识别先失效，而编造照旧被偶合吃掉。

### 结论：不升级为自动拦截

三组配置落在一条无法两全的曲线上：

| 配置 | 可疑率 | 检出 |
|---|---|---|
| 开派生（合并池） | 4.1% | 0% |
| 开派生（分段池） | 5.5% | 0% |
| 关派生 | 18.6% | 100% |

不存在"可疑率低且检出高"的取值。自动拦截要求"误报低到不打扰人"且"漏报低到不放过编造"，
这两条在本方法下不能同时满足——所以 P0-2 的终局不是上线拦截，而是**保持人工线索**。

这也回到验证器的定位问题：把校验放在模型之外是对的（这里做到了），但**机制本身不可靠时，
它只能产出线索，不能产出判决**。拿它当判决用，等于把"模型自审"换成"正则自审"，
风险只是换了个位置。

**默认配置**：`NUMBER_CHECK=1`、`NUMBER_CHECK_DERIVED=0` —— 宁可吵，不可漏。

### 替代路线（已实现）：`emit()` + 格式返工

数字搜索走不通，就换一种不依赖搜索的核对方式：让**值由容器里的代码算出、模型只起名字**。

```python
total = df["销售额"].sum()
emit("total", total)        # 宿主收到 @@EMIT@@ total<TAB>2815766
```

回答里写 `[[total]]`，宿主用登记值回填，并核对紧邻的字面值是否自相矛盾。
判定是**精确值比对**，不受池大小影响，也不存在 precision/recall 的取舍。

实测（qwen3.8-27b，sales_2024，4 轮）：

| 现象 | 数据 |
|---|---|
| 弱提示（只在工具描述里写） | 模型 4 次执行 **0 次使用** |
| 强提示（写进 SYSTEM_PROMPT） | 全部 emit，但**只有 2/4 轮在正文里引用占位符** |
| 加"格式返工"（未引用则要求重写一次） | 覆盖率 → **4/4**，代价是多一次模型调用（22s → 34s） |

三个实测坑（都已修，并留了回归用例）：

1. `np.int64(42)` 的 repr 无法 `literal_eval`，而 pandas 结果几乎全是 numpy 标量 → emit 内部先 `value.item()`。
2. 回填用登记值的全精度会**改坏表格**（`35.2%` → `35.244832%`）→ 整数加千分位、浮点两位小数。
3. "紧邻字面值"若放宽到"前面最近的数字"，会抓到别的指标（「2024 年」「排名列的 1」），
   单轮误报 5 条 → 收紧为**只认紧邻**（占位符前 12 字符内、以数字+单位+括号结尾）。

**定位变化**：这条路线让 Verify 从"事后猜"变成"事前约定 + 事后精确核对"，
但**代价是把模型的配合写进了硬约束**——不配合就多一轮，这本身就是成本。
它适合"报告要交付给客户/管理层"的场景（错一个数字代价高），不适合探索性分析。

**什么情况下才值得重新考虑拦截**：方法本身换代，而不是调阈值或切作用域。例如

1. 把"派生"换成显式来源标注——要求模型在答案里写成 `[[来自 #3]]`，由宿主校验 exec id 是否存在；
2. 确定性命中 + LLM 复核两级（前者保召回、后者压误报，且后者只做二分类不做生成）；
3. 换一种不依赖数值关系的手段，例如要求每个关键结论附上"产生它的那次执行"的编号。

这三条都没验证过，不做承诺。第 1 条相对最可行：它把"猜数字从哪来"变成"核对编号对不对"，
判定是确定性的，且不依赖数值巧合。

---

## ADR-019 输出被截断时自动补发「继续」，不把半截旁白当最终回答

**背景**：2026-10-29 实测（会话 `20261029-155514-0c11`）。用户问"主因各阶段出现次数和占比"，
模型跑完 3 次执行后，第 5 次调用流式跑了 64 秒、本轮 `output_tokens=12451`（可见正文+代码仅约 1.5k，
其余全是思考链），末条消息只剩 372 字旁白、**没有 tool_calls**。框架按"无工具调用 = 最终回答"正常收轮：
`status=ok`、日志一行错误都没有，用户看到的是"任务做到一半停了"。

**根因**：思考型模型（`qwen3.8-27b-nvfp4`）的 reasoning token 也计入 `max_tokens`。生成在
"正文写完、工具调用将出未出"的边界触顶时，vLLM 会把**不完整的工具调用整个丢弃**。用同款请求卡边界复现：
`finish_reason=length`、`content` 保留、`tool_calls` 为空——与线上形态逐字一致。

**决策**：

- `runner.continue_if_truncated`：末条 AI 消息 `finish_reason == "length"`（网关不返回该字段时用
  `output_tokens` 顶格兜底）→ 自动补发一条「截断续写」HumanMessage 带完整历史继续跑。
- 默认最多续 2 次（`MAX_CONTINUES`），可用 `CONTINUE_ON_TRUNCATION=0` 关闭；续写本身报错时沿用已有结果，
  不让整轮失败。
- 续写用尽仍截断 → 正文末尾附提示（"可回复「继续」接着做"）。不静默交付半截答案。
- 轨迹 `turn` 事件新增 `llm_calls`（逐次 `finish_reason` + 用量）与 `truncation`（续写次数 / resolved）。
  "总量看不出是哪一次调用被截断"是这次排查绕的最大弯路。
- `.env` 默认 `MAX_TOKENS` 8192 → 16384（模型 `max_model_len=262144`，装得下）。

**代价**：

- 续写是一次完整上下文调用，贵；但只在截断时触发，正常轮次零额外调用（有回归用例守住）。
- 「截断续写」提示会作为 HumanMessage 留在历史里；它让 ai→human→ai 的结构合法，也自带说明。
- 这不是"修好模型"：`max_tokens` 再大也可能被更长的思考链吃满。守卫只是把"静默半途而废"
  变成"自动续上，续不上就明确告知"。

**否决**：

- 只在 UI 提示"回复继续"：把成本转给用户，长任务上还会反复发生。
- 关闭思考模式：思考链对分析质量有实际贡献（该轮 12k output token 里大部分是思考）。
- 重试整个轮次：会重复已完成的执行，还可能丢掉内核里算好的变量。
- 在 `policy.py` / `verify.py` 里拦：截断发生在模型网关侧，那两层拿不到 `finish_reason`。

### 追加（2026-10-29 晚）：根因是 `reasoning_effort=xhigh`，不是"续写没关思考"

上线 16384 与「自动继续」后，同一用户换个问法（`maxLatency` 编码与阶段词对不上）又触发截断，
形态更糟：同一轮 3 次调用各生成满 16384 token（合计 57,162 output token）、每次约 2 分钟、
正文只有约 100 字且三次几乎逐字相同，442 秒后只得到 187 字残句。

**先怀疑续写，再做最小复现——结论反过来：不用续写、不用上下文，只要问同一句就会触发。**

| 请求（只问"maxLatency 编码与 reason 对不上，分析原因并给验证方案"） | 耗时 | completion | reasoning | 正文 | 工具调用 |
|---|---|---|---|---|---|
| 基线（两次） | 42.7s | 4,096（顶格） | **4,096** | **0 字** | 无 |
| `chat_template_kwargs.thinking_budget=256/512` | 42.7s | 4,096 | 4,096 | 0 字 | 无（模板忽略该变量） |
| 用户消息追加 `/no_think` | 30.1s | 4,096 | 4,096 | 0 字（更糟） | 无 |
| `reasoning_effort=low`（两次） | 17.5s | 1,797 | 593 | 2,237 字 | 正常 |
| `reasoning_effort=medium` | 21.7s | 2,097 | 609 | 2,645 字 | 正常 |
| `reasoning_effort=minimal` | — | — | — | — | 网关 400：只支持 xhigh/medium/low |

**根因**：该网关的 `reasoning_effort` 默认是 **xhigh**（最大思考档）。思考型模型的 reasoning token
计入 `max_tokens`，遇到语义矛盾的问题（字段编码与文本对不上）就会在思考链里反复验证，
把整个输出预算耗光；正文与工具调用都无处安放，网关再把不完整的 tool_call 整个丢弃 →
框架看到"没有工具调用"就收轮 → 日志无错误、任务半途而废。**这不是续写引入的，续写只是把它放大了 3 倍。**

**决策（覆盖上一条"续写关思考"）**：

- `.env` 设 `SANDBOX_AGENT_REASONING_EFFORT=medium`（`config.reasoning_effort` 默认空 = 不传，
  保持对其它网关的中立）。实测常规问题 reasoning 都是 33、耗时 1.5s vs 1.7s，**medium 不掉速不掉质量**；
  难题从"4096 全思考、0 字、无工具调用"变成"reasoning 462、正文 463 字、工具调用正常"。
- **思考保持开启**：medium 仍是思考模式，只是不再无限膨胀；关思考反而更差（见上表）。
- 撤掉"续写专用不思考智能体"（`build_continue_agent` / `Session.continue_agent` /
  `CONTINUE_WITHOUT_THINKING`）：根因修好后它失去意义，续写沿用主智能体、同样带思考。
- 「自动继续」降级为**罕见兜底**（`CONTINUE_ON_TRUNCATION`，默认最多 2 次，最后一次改「收尾」提示）；
  正常路径不应再触发它。
- `thinking_budget` 在本网关无效，留作记录，不要写进配置。

---

## ADR-020 思考内容只做前端展示：接非标准字段，但不进历史与轨迹

**背景**：本机网关（vLLM 的 OpenAI 兼容端点）把思考链放在**非标准**的 `delta.reasoning`（不是
`reasoning_content`）；langchain-openai 明确不提取第三方扩展字段，思考在进入框架前就被丢掉，
只剩 usage 里的 `reasoning_tokens` 计数。用户侧表现是"模型思考的两分钟里页面一片空白"，
分不清是在想、在等上游，还是已经卡死。

**决策**：

- `agent.ReasoningChatModel(ChatOpenAI)`：只重写 `_convert_chunk_to_generation_chunk`，
  把 `delta.reasoning`（兼容标准的 `reasoning_content`）提升到 `additional_kwargs`；
  工具调用分片、`stream_options`、`reasoning_effort` 全部继承父类。
  `build_chat_model` 对 `openai:` 提供方直接构造该子类——`init_chat_model` 没法指定子类。
- `server.TokenStream` 把思考发成独立的 SSE `reasoning` 事件，与正文 `token` 分离。
- 前端折叠面板：默认收起，只显示"思考过程 · N 字 + 思考中…"；展开后只读。
  展示上限 8000 字（超出只计数、不再追加正文），避免 xhigh 死循环把 DOM 撑爆。
- 思考块**按 SSE 到达位置分段**：工具调用前的思考挂在该步骤顶部，最后一段落在最终正文之前；
  每块独立折叠、默认全部收起，不再把整轮思考拼成一段堆在顶部。
- **不写 `session.history`、不写 trace**：思考是草稿纸不是交付物，也避免把中间推理和
  用户数据混进评估资产。

**代价**：多一条 SSE 事件流（每轮数 KB，极端情况可达 60KB 量级，前端限长兜住）；
字段名依赖网关实现，但两个常见名字都认，换网关不用改代码。

**否决**：

- 换 `langchain-qwq`（社区 beta，确实处理了 `delta.reasoning`）：为一个字段引入第三方包
  和一套新的工具调用流式实现，风险远大于 30 行子类（见 ADR-019 追加的对比）。
- 用 `ChatTongyi`（DashScope 原生协议）：不认内网 vLLM 的 OpenAI 兼容端点。
- 把思考写进正文或轨迹：污染交付内容与评估数据。

---

## ADR-021 移除已上传文件只解除登记，不删宿主副本

**背景**：文件清单搬进输入框后，chip 上有了「×」。用户的心智是"这个文件不再参与本次会话"，
但 `data/` 是**跨会话共享的去重存储**：`ingest.stage_file` 按「文件名 + 内容哈希」复用同一份
文件，别的标签页、CLI 甚至另一个用户可能正引用它。

**决策**：

- `DELETE /api/sessions/{id}/files/{name}` → `Session.drop_upload()`：从 `session.uploads`
  里摘掉、并在容器里 `rm -f /sandbox/data/<name>`；**宿主 `data/` 的副本保留**。
- 容器不可用时不算失败（只记 warning）：下次重租按 `uploads` 重放，文件本来就不会再出现。
- 与提问共用同一把会话锁（非阻塞，占用中直接 409），避免一轮执行中途数据集被抽走。
- `attachment_note()` 由 `uploads` 派生，所以下一轮的提示词里自然不再列出该文件。

**代价**：磁盘不会即时回收，长期使用需要手工清理 `data/`；模型历史里仍可能留着上一轮对该
文件的描述（只影响"下一轮起可见的清单"，不回写历史）。

**否决**：

- 连宿主文件一起删：会静默破坏引用同一份数据的其他会话/CLI，而且 `stage_file` 的同名同哈希
  复用让"谁的文件"根本无从判定。
- 只在前端隐藏、不通知后端：模型下一轮仍会读到文件，出现"界面没有、它却算得出来"的错位。

---

## ADR-022 会话历史落盘成 state.json，左侧栏按目录列出

**背景**：界面只有"一个当前会话"，`新建会话` 会顺手删掉旧的，刷新页面又是新的一个。
用户看到的结果是"左边的会话全都不见了"——因为**从来没存过**。会话目录里只有 `trace.jsonl`，
历史（发给模型的消息列表）只活在进程内存里，重启即失。

**决策**：

- `workspace/<session_id>/state.json` 存一份快照：`title / turns / turn_seq / files / messages`
  （`messages` 用 langchain 的 `messages_to_dict`，就是发给模型的那份历史）。
  每轮结束、每次上传/移除文件时整份覆写（临时文件 + 原子改名）。
- 列表走 `GET /api/sessions`：扫 `workspace/*/` 里 ID 形状的目录，`turns > 0` 才进列表
  （前端会把"当前这条还没提问的空会话"自己补上，避免每点一次新建就多一条空记录）。
- 打开走 `POST /api/sessions/{id}/open`：内存里有就直接用；没有就按目录重建 Session
  （轮次接着旧编号、上传清单按 `state.json` 还原），历史从 `state.json` 读回，**能接着追问**。
- 回看走 `GET /api/sessions/{id}/transcript`：把历史折叠成"问 → 答 + 工具步骤"，
  剥掉 `【可用数据文件】` 这类内部注记；产物按正文里的 `[[chart:名字]]` 挂回对应消息。
- 老会话（只有 trace）在首次被列出时**迁移**：按 `turn` 事件还原问答、按 `file_staged` 还原文件清单，
  写出 `state.json`。迁移出的历史没有工具消息，但"聊过什么"保住了，模型能接着答。
- 关闭标签页不再发 DELETE（只断 SSE），容器租约交给池的空闲回收；`DELETE /api/sessions/{id}`
  才是真删——先归还容器再 `rmtree` 目录，前端用行内二次确认（不用 `window.confirm`）。

**代价**：`state.json` 会随对话增长，超过 4 MB 时按轮裁剪（60/30/15/5 逐级试），
被裁掉的轮次不再进模型上下文与回看视图；标题单独存，不受裁剪影响。
列表接口会顺带完成老会话的迁移写盘（GET 里发生写操作，一次性）。

**否决**：

- 把历史写进 `trace.jsonl` 复用：trace 是评估资产，字段口径固定且**按轮裁剪正文**
  （`trace_text_chars`），拿来当模型上下文会丢字。
- 用 SQLite 存会话元数据：目前只有"列目录 + 读一个小 JSON"两个操作，多一个库就多一份迁移与
  并发问题；真需要检索再换（`store.py` 是唯一入口，换实现不碰上层）。
- 依赖前端 localStorage 记列表：换浏览器/清缓存就丢，和后端目录对不上。


---

## ADR-023 上下文交给 checkpointer，全量历史另存 PostgreSQL

**背景**：会话历史原先躺在内存（`WebSession.history`）里，每轮结束整份覆写
`state.json`，每轮开头发给模型的是"手工 trim 到最近 8 轮"的那份列表。两个后果：

- 进程重启后只能从头**重建**上下文，且没有任何"轮内崩溃可恢复"的能力；
- 存在两套口径（磁盘全量、模型窗口），全靠 `runner` 里一句
  `new_messages = messages[len(trimmed):]` 维系，任何一处裁剪顺序变化都会静默错位。

**决策**：

1. **模型上下文由 `checkpointer` 持有**。Web 端用 `PostgresSaver`、CLI 与单测用
   `InMemorySaver`，`create_agent(checkpointer=...)` 一个参数切过去（已确认 1.4.6 支持）。
   每轮只发**增量**（本轮提问 / 续写提示 / 返工提示），上下文由 thread state 提供。
2. **全量历史另存 `session_messages`**。回看要全量、模型要窗口，两者生命周期不同：
   合并会让回看变短或上下文变长（几十轮工具输出直接爆 token），所以分账。
3. **裁剪发生在下一轮开头**，用 `RemoveMessage` 按 id 删，不用 `update_state`。
4. **`durability="exit"`**：一轮只写一次 checkpoint，语义与旧的"轮末落盘"一致，
   checkpoint 表不会按 super-step 爆炸。
5. **老会话懒播种**：thread 为空时把最近 N 轮塞进第一次 invoke 的 input。
6. **必须同步版 `PostgresSaver`**：一轮跑在 `threading.Thread` 里，Async 版拿不到 event loop。
7. `trace_backend` 是唯一允许 `both`（双写）的开关，只用于迁移期对账。

**三条源码级实测**（决定了实现细节，别凭直觉写）：

| 实测 | 结果 | 影响 |
|---|---|---|
| `RemoveMessage(id=不存在)` | **抛 `ValueError`**，不是静默忽略 | 待删 id 必须先与当前 state 求交，否则第二轮必崩 |
| 无 id 消息追加两次 | `add_messages` 各自补 uuid → **静默复制两份** | 自造消息必须显式给 `id` |
| `update_state(as_node=None)` | 多节点图上抛 `InvalidUpdateError` | 老会话不能批量灌 thread，只能懒播种 |

**代价**：

- 每轮多一次 `get_state`（窗口 8 轮时 1~3 ms）；
- `history_turns` 的语义从"裁剪后发送"变成"裁剪 thread"：保留轮数要 `-1`
  （本轮提问还没进 state），写错就静默多给一轮上下文；
- 删会话要额外 `delete_thread()`——checkpointer 的 4 张表没有外键，级联管不到；
- 技能正文（`pinned_skill`）在 thread 里本轮可见、下一轮开头删掉，否则每轮一份常驻；
- CI 没有 PostgreSQL：新逻辑拆成"纯函数 + `InMemorySaver` 端到端（CI 跑）"与
  "真库 SQL（`-m pg`）"两层，后者不设 `SANDBOX_AGENT_TEST_PG_DSN` 时自动 skip。

**否决**：

- 继续手工拼 messages、只把 `state.json` 换成 PG：拿不到轮内恢复，也没解决下标切片；
- 全量进 thread、放弃 `history_turns`：token 成本线性失控，这正是窗口存在的原因；
- 双 thread（归档 + 上下文）：双写 + 双裁剪 + 双删除，分叉风险大于收益；
- 用 `langchain-postgres` 的 `PostgresChatMessageHistory` 自己拼历史：退回手工路径，
  等于放弃 checkpointer 的全部好处。

---

## ADR-024 Web 登录：自研 HMAC 令牌 + 会话归属，默认关闭

**背景**：`/api/sessions/{id}/...` 之前只校验 id 是否存在，session_id 是时间戳 + 4 位随机，
可枚举；`GET /api/sessions` 会把全部会话列给任何调用者。README §12 一直把"无鉴权"列为已知
限制。现在 Web 端要能给小团队用：每人登录、只看自己的会话与文件。

**决策**：

1. **多用户账号 + 会话归属**：`sessions` 加 `owner`（`state.json` 与 PG 同名字段）。
   归属只在创建时写一次（`append_state` 每次整份重建 payload，必须把 `previous.owner`
   带回，否则首次 persist 就静默抹成无主）。`GET /api/sessions` 按归属过滤；
   `/api/sessions/{id}/...` 在 `ensure_owner()` 里校验，别人的会话返回 **404 而不是 403**
   （不泄露存在性）。
2. **无主老会话（owner=NULL）对所有登录用户可见**：启用登录之前的数据不迁移、不认领，
   保持"原来谁都能看"的语义。
3. **默认关闭**（`SANDBOX_AGENT_AUTH_ENABLED=1` 开启），与 `pg_enabled` 同一套约定：
   现有单机用法与 CI 零变化。`tests/conftest.py` 显式钉住 `auth_enabled=False`，
   防止仓库 `.env` 打开后整个接口测试集集体 401（与 `pg_enabled` 是同一类坑）。
4. **认证在 HTTP middleware 层**（`create_app` 内 `@app.middleware("http")`，仅启用时注册）：
   `/api/*` 非白名单路径没有有效 cookie 一律 401；白名单 = `/api/health` + `/api/auth/*`；
   非 `/api/*`（SPA 外壳、静态资源）必须公开，否则未登录用户连登录页都加载不出来。
   `/api/docs`、`/api/openapi.json` 不在白名单，登录后才可见。
5. **密码**：stdlib `hashlib.pbkdf2_hmac("sha256", …, 200_000)`，存储格式自描述迭代次数
   （`pbkdf2_sha256$迭代$盐$哈希`），以后提高次数不作废旧账号；`hmac.compare_digest` 比较。
   登录时用户名不存在也跑一次等价哈希（`dummy_hash()`），避免用响应耗时探测账号存在性。
6. **令牌**：无状态 HMAC-SHA256 签名（载荷只有用户名 + 绝对过期时间），HttpOnly cookie
   `sbx_agent_auth`，`SameSite=Lax`，默认 7 天（`auth_token_ttl_hours`）。同源 SPA + Lax
   意味着跨站 POST 不带 cookie，等价于免费的 CSRF 防护；`auth_cookie_secure=1` 供 HTTPS
   反代使用。secret 优先取 `SANDBOX_AGENT_AUTH_SECRET`，否则生成并固化到
   `workspace/.auth_secret`（不落盘的话每次重启都踢所有人下线）。
7. **账号存储跟随后端**：`pg_enabled` 时存 `users` 表（与历史共用连接池），否则存
   `workspace/.users.json`（点文件不匹配会话目录正则；注册读改写加 `threading.Lock`，
   临时文件 + 原子改名）。`auth_allow_registration=0` 可关闭自助注册。
8. **自助注册**：登录页带注册表单，注册成功直接登录。前端没有路由库，登录页用
   `App.vue` 顶层 `v-if` 切换，`api.ts` 的 `ApiError.status === 401` 触发切回登录页。

**代价与风险（明确承认）**：

- 无状态令牌**无法单独吊销**某次登录：只能等过期（默认 7 天）或换 secret 全员下线；
  内部工具可接受，面向公网应改成服务端会话表 + 吊销接口。
- **无登录限速**：暴力破解只能靠公网侧的 WAF/反代限流。
- `/api/health` 公开：暴露模型名与容器池规模（不含数据与密钥），监控需要它。
- 开放注册 + 会执行模型代码 = **向任何人开放算力**：公网部署需 `auth_allow_registration=0`
  或网络层白名单。
- 会话归属只隔离 API 与存储行；宿主 `data/` 暂存目录仍是共享磁盘层（README §12 不变）。
- PG 老库升级依赖 `ALTER TABLE sessions ADD COLUMN IF NOT EXISTS owner`——`CREATE TABLE
  IF NOT EXISTS` 不会给已存在的表加列；`pg_setup_on_start=0` 的部署要由 DBA 一并预建
  `users` 表。

**否决**：

- 引入 `passlib` / `pyjwt`：依赖表刻意冻结（供应链风险，README §6），pbkdf2 + hmac 都是
  stdlib，够用且没有升级面。
- 服务端会话表（token → 内存/PG）：能吊销，但多一份状态与清理逻辑；默认路径不值得。
- 403 + 友好提示：会泄露"这个 id 存在但属于别人"，枚举成本更低。
- 让老会话认领给第一个用户：语义不确定（谁算"原来那个用户"），不如统一无主共享。
- 把登录做成 CLI 的一部分：CLI 本来就在本机、持有同样的文件权限，加登录只增加摩擦。

**验证**：`tests/test_auth.py`（哈希/令牌/文件账号）、`tests/test_server_auth.py`
（TestClient：门禁、注册/登录/登出、双客户端会话隔离、middleware 下的 SSE）、
`tests/test_pg_auth.py`（`-m pg`：users 表、owner 往返与列表过滤、含 ALTER 的 schema 幂等）。

---

## ADR-025 容器租约失效自愈：attached 看租约，文件可用性看宿主副本

**背景**：切回旧会话后，容器可能已被租约 watchdog 回收（默认 600s 无心跳）或外部
`docker rm` 删除，但 `SandboxRuntime._session` 仍指着旧容器。旧实现用
`_session is not None` 判断"已附着"，于是：
`ensure_runtime()` 提前返回 → 模型调 `list_data_files` → `execute_command` 打到死容器
→ `docker.errors.NotFound` 从 ToolNode 逃出 → 整轮 `agent.invoke` 中断。
更糟的是 runner 的兜底 `explain_model_error` 用子串匹配 `"404"`，把容器 404
误报成"模型名或网关地址不对"，把排查方向带偏。

**决策**：

1. **attached 以租约为准**：池模式下 `attached = _session 非空 and pool.is_live(lease)`；
   watchdog 先 `lease.dead=True` 再从 `_live` 摘除，运行时无需被回调也能发现失效。
2. **失效即清指针再重租**：`ensure_attached()` / `_require_session()` 检测到 stale 时先
   `_detach_unlocked(discard=True)`，再走正常的租借路径；`_attach_unlocked()` 把
   `open_clean_session → _ensure_dirs → _replay_uploads` 包进同一个 try，任一步失败都
   丢弃租约，绝不留下"已附着但目录没建/文件没重放"的半状态。
3. **所有容器操作都刷新心跳**：不再只有 `execute` 调 `pool.touch`；`list_files`、
   `sync_uploads`、`upload`、`remove_upload` 都算"还在用"，避免只做 Q&A 的会话被
   watchdog 误杀。
4. **list_files 自愈一次**：遇到 `SandboxUnavailable` / Docker 异常时 `_recover()` 后
   重试一次；仍失败就抛 `SandboxUnavailable`，由工具层转成模型可读文本。
5. **工具不把异常抛给模型**：`list_data_files` 捕获 `SandboxUnavailable` 并返回说明；
   同时把 `session.uploads` 里宿主副本已丢的条目列给模型，让它明确告诉用户重新上传。
6. **文件可用性以宿主副本为准**：`StagedFile.available = host_path.is_file()`。
   `restore_uploads` 对缺失副本保留登记（标记不可用），`attachment_note` 与容器重放
   跳过它们；`/files` 返回 `available`，前端据此显示"已丢失，请重新上传"。
7. **错误分类先认容器**：`explain_model_error` 在匹配 `"404"` 之前先识别
   `docker.*` 异常 / `http+docker://` / `No such container`，返回容器侧提示；
   真正的模型 404 分支不变。

**代价**：

- 每次容器操作多一次 `is_live` 检查（持池锁的 O(1) 查询）。
- 重新租容器会丢失 Python 变量（既有语义，首次执行会显式提示模型）。
- 宿主副本真的丢失时无法自动恢复，只能提示用户重新上传；这是磁盘层的既有边界
  （ADR-021 / README §12：`data/` 不按租户隔离）。

**否决**：

- 切会话就预租容器：违背"建会话/切会话不碰 Docker"的懒租设计，池容量会被标签页耗尽。
- 把上传字节写进 `state.json`：文件本来就在宿主 `data/`，复制一份只会让历史膨胀。
- watchdog 回调运行时：池不应该认识会话对象；用 `lease.dead` + `is_live` 更简单。
- 继续把 Docker 404 当模型错误：排查方向完全错误，且会把用户引向无关的配置项。

**验证**：`tests/test_pool_unit.py`（`is_live` / `reap_stale`）、
`tests/test_runtime_lease.py`（死租约重租、`list_files` 自愈、attach 失败丢弃）、
`tests/test_session_lazy.py`（缺失宿主副本不阻塞、重传替换）、
`tests/test_file_tools.py`（工具容错与失效提示）、`tests/test_config_errors.py`
（容器 404 不再误判）、`tests/test_server_api.py`（`/files` 的 `available`）。

---

## ADR-026 ClickHouse 改走 MCP 网关（db-hub-mcp）

**背景**：ADR-011 留了三项"何时应该改回 MCP"的触发条件，其中两项已经成立：公司有了统一 MCP
网关 `db-hub-mcp`（Streamable HTTP，`http://localhost:8080/mcp`，本机实测 v2.1.0），
ClickHouse 要同时服务多个客户端；用户也明确要求"接 MCP，并且走 LangChain 的 MCP 协议"。
同时新增需求：查询结果仍要落进 `/sandbox/data`，供容器里的 `run_python` 分析与出图。

**决策**：

1. **传输层用 `langchain-mcp-adapters`**（`MultiServerMCPClient`），不手写 JSON-RPC；
   网关地址、传输方式、请求头、工具名全部走 `Settings`，默认值就是 db-hub-mcp 的形态。
2. **工具面不变**：`ch_list_tables` / `ch_query` / `ch_export_query` 三个名字、参数名、成功文案
   全部保留，只在内部换成"经网关取数"。事件流（`server/app.py`）、轨迹（`server/store.py`）、
   前端标签（`ChatMessage.vue`）、提示词里的工具名因此都不用改。
3. **外面包一层同步门面**：适配器产出的 `StructuredTool` 只有 `coroutine`（没有 `func`），
   而 `langchain_core` 在 `func` 为空时 `_run()` 直接抛 `NotImplementedError`；本项目轮次执行
   是同步的（`runner.py` 的 `agent.invoke`，Web 下在后台线程里，ADR-023）。门面里的 `run_sync`
   负责桥接：调用线程没有事件循环时用 `asyncio.run`，已有循环就换线程跑。
4. **只读边界从服务端移到宿主**：db-hub 的 `execute_sql` 标注 `destructiveHint=true`，
   没有 `readonly=1` 可依赖。`guard.py` 因此升级为唯一只读边界：`SELECT`/`WITH`/`DESCRIBE`/
   `EXPLAIN`/`SHOW`/`EXISTS` 白名单、**单语句校验**（网关支持 `;` 分隔多语句）、禁
   `SETTINGS`/`INTO OUTFILE`/`FORMAT`/外部表函数（`file()`/`url()`/`remote()` 等），
   匹配前先对字符串字面量与注释做掩码。
5. **大数据导出改分页**：MCP 没有流式游标，只返回 JSON 文本。导出流程改为
   `EXPLAIN ESTIMATE`（元数据预估，先拒绝超大查询）→ `count()`（精确计数）→
   `DESCRIBE (<sql>)`（取列类型）→ `LIMIT/OFFSET` 逐页取（`CH_EXPORT_PAGE_ROWS`，默认 5 万）
   → 按 ClickHouse 类型还原 dtype → `parquet(zstd)`。类型还原是必须的：JSON 把 `Decimal`
   写成字符串（实测 `"sales_amount": "812.71"`），不还原的话导出的 parquet 数值列全是字符串；
   反过来 `String` 类型的编号列（如 `device_id`）必须保持字符串，不能被 `to_numeric` 吞掉。
6. **绕过系统代理的正规入口**：`StreamableHttpConnection` 支持 `httpx_client_factory`，
   工厂里返回 `httpx.AsyncClient(trust_env=False)`，避免本机/内网网关被 `HTTP_PROXY` 劫持；
   需要走代理时打开 `SANDBOX_AGENT_CH_MCP_TRUST_ENV`。

**依据（实测，不是推测）**：

- 网关 v2.1.0 暴露 2 个工具：`execute_sql(sql)` 与 `search_objects(object_type, pattern,
  schema, table, detail_level, limit)`；`DESCRIBE (...)` 与 `EXPLAIN ESTIMATE ...` 都能通过
  `execute_sql` 执行，所以类型还原与"拉数前预估"仍然做得到。
- 适配器版本 0.3.2 的 `get_tools()` 是 keyword-only（`get_tools(server_name=...)`），
  写成位置参数会在真实调用时报 `TypeError`；`transport` 三种写法
  （`streamable-http` / `streamable_http` / `http`）都被接受。
- `MultiServerMCPClient` 每次工具调用都会新建一个 MCP session（源码注释
  "A new session will be created for each tool call"）：一次 100 行导出共 6 次调用
  （estimate + count + describe + 3 页）耗时 8.3 s，≈1.4 s/次。
- 导出链路实测：100 行 → parquet 5,110 字节；`order_month`→`datetime64[ns]`、
  `order_cnt`→`Int64`、`sales_amount`/`profit`→`float64`、`region` 保持字符串。
- 写/多语句在宿主就被拒，网关根本没收到调用（`tests/test_clickhouse_tools.py`）。

**代价**：

- 每次 `ch_*` 调用多一次会话握手（≈1.4 s），`ch_query` 从"直连几十毫秒"变成秒级；
- 只读不再由数据库服务端强制，必须靠宿主校验 + **网关侧只读账号**两层兜底；
- 大导出没有流式游标，只能分页，总耗时受往返次数限制；页大小成为新的可调项；
- 多一个进程与端口（8080）、多一层错误间接（ClickHouse `Code:` 文本 + 网关 `code`）；
- 依赖 +2（`langchain-mcp-adapters` / `mcp`），`clickhouse-connect` 与其附带依赖移除。

**否决**：

- 手写 httpx + JSON-RPC 客户端：用户明确要求走 LangChain 的 MCP 协议；SSE 解析、重连、
  会话生命周期都要自己维护。
- 把适配器原生工具直接挂给模型：同步 `agent.invoke` 必崩（见决策 3）。
- 继续一次性全量查询再导 parquet：几十万行会先在网关进程里物化成 JSON 字符串。
- 保留直连作为并行取数路径：两套配置、两套限额、两套错误翻译，维护成本翻倍，
  也违背 ADR-003 的工具预算。

**何时应该回退**（留档）：

- 网关成为延迟瓶颈，且没有连接复用方案（例如需要每轮几十次查询）；
- 有"只读必须由数据库服务端强制"的合规要求，而网关侧无法提供只读账号；
- 需要流式/列式大结果——MCP 协议本身不支持，那时应回到 driver 直连。

**验证**：`tests/test_mcp_gateway.py`（`run_sync` 两分支、工具发现缓存、错误归类、连接参数与
代理开关）、`tests/test_mcp_export.py`（分页 + dtype 还原 + 三种限额拒绝 + 半成品清理）、
`tests/test_clickhouse_guard.py`（单语句、`SETTINGS`、外部表函数、字面量掩码）、
`tests/test_clickhouse_tools.py`（三工具契约、类型还原、导出登记、写拒绝）、
`tests/test_mcp_live.py`（`-m mcp`，真实网关端到端）。

---

## ADR-027 容器以非 root 用户运行：覆盖 llm-sandbox 的 user，移除 DAC_OVERRIDE

**背景**：镜像 `docker/Dockerfile` 里已经 `useradd` 了 uid 1000 的 `sandbox` 并 `USER sandbox`，
但容器的实际执行用户一直是 root：llm-sandbox 的 Docker 后端建容器时硬编码
`{"user": "root"}`，紧接着 `container_config.update(self.config.runtime_configs)`
（`.venv/.../llm_sandbox/docker.py:383-384`）。我们此前没传 `user`，镜像里的 `USER` 就被覆盖了。
于是 ADR-005 只能加回 `DAC_OVERRIDE`——cap 已丢光，root 要写属主 uid 1000 的 `/sandbox/*`
只能靠这一项。README 安全表写的"非 root"实际没落地
（详见 `docs/sandbox-gap-analysis.md` P0-1）。

**决策**：

1. `sandbox/pool.py::runtime_configs()` 显式返回 `"user": "sandbox"`。上游是先写 root
   再 `update(runtime_configs)`，所以不用改源码、不用子类化，池容器与 CLI 自建容器
   共用同一份配置。
2. 删掉 `cap_add: ["DAC_OVERRIDE"]`，`cap_drop: ["ALL"]` 保持不变。
3. 两处配套改动（缺一个交互内核就起不来）：
   - **上传件权限**：`put_archive` 落盘的属主是 root，权限位取自 tar 成员；宿主侧 0600 的
     暂存件在容器里 uid 1000 读不到。`sandbox/runtime.py::_copy_to_runtime()` 统一在
     上传前 `chmod 0644`，覆盖上传、技能同步、租约重放四个调用点。
   - **runner 脚本**：上游 `interactive._upload_runner_script()` 用 `NamedTemporaryFile`（0600）
     + `put_archive`，落盘 root:0600。`sandbox/kernel.py::CleanKernelSession._upload_runner_script()`
     覆写为"由容器用户执行 python 自己写文件 + chmod 0644"，不再走 `put_archive`；
     脚本正文用 base64 传递，避免引号/换行被 shell 二次解释。

**代价**：

- 依赖上游两个内部事实：`container_config.update(runtime_configs)` 的覆盖顺序、模块常量
  `_INTERACTIVE_RUNNER_SCRIPT`。升级 llm-sandbox（现钉 `0.3.46`）时必须重看这两处。
- 容器内不再有任何 capability：所有"写 root 属主路径"的操作都会失败，
  `_RESET_SCRIPT` 里的 `rm -rf /root/*` 变成 no-op（无害，容器本就是一次性的）。
- 上游 `docker.py::_ensure_ownership()`（按 `user` 做 `chown -R`）在 cap 全丢后会失败，
  但它不检查退出码、也不参与功能路径，实测不影响。
- 上传件放宽到 0644：同容器内其他进程可读（一次性容器、单租户，可接受）。

**否决**：

- 继续 root + `DAC_OVERRIDE`：违背最小权限，与 README 安全表的声明不符。
- 改 llm-sandbox 源码或打 patch：池化已经依赖它的私有成员，再改源码会把升级成本推得更高。
- 子类覆盖 `DockerSandbox.create_container`：比覆盖一个 upload 钩子面大得多，且要跟进上游
  `container_config` 的演进。
- 把 `/sandbox/*` 改成 0777 或 chown 到 root：只是换一种写法承认"容器内仍是 root"。

**验证**：`tests/test_pool_unit.py::test_runtime_configs_runs_as_non_root`（配置快照，防止
`user` 被删或 `DAC_OVERRIDE` 被加回）、`tests/test_kernel_reset.py::
test_runner_script_is_written_by_container_user` 与 `..._write_failure_raises`、
`tests/test_runtime_lease.py::test_upload_relaxes_host_permissions_for_container_user`（POSIX）。

**容器级验收（2026-11-29 完成）**：`pytest -q -m sandbox` = 12 passed / 2 skipped（跳过的是缺
`data/ntn1.json` 与未开 MCP live），`-m "not pg"` = 486 passed / 12 skipped。真实容器上复核：
`Config.User=sandbox`、`CapAdd` 为空、`CapDrop=["ALL"]`、`id -u`=1000、`/proc/1/status` Uid=1000、
`CapEff=0`、`/sandbox/.interactive/runner.py` 为 `sandbox:sandbox 644`、宿主 0600 的上传件容器内
pandas 可读、技能脚本经 `runpy` 可执行、多轮会话变量连续、产物正常回写、会话关闭后容器被销毁。
本次未改 `Dockerfile`，未重建镜像即通过；Linux 宿主在严格 umask 下的 tar 成员权限由
`_relax_permissions()` 兜底（Windows 宿主实测落成 0666）。

## ADR-028 资源五维落地：CPU、swap、磁盘配额与 tmpfs 中转

**背景**：规范要求容器在内存、CPU、PID、磁盘、时长五个维度都有上限（MUST）。现状只有内存
与 PID：`runtime_configs()` 没传 `nano_cpus`，容器能跑满宿主所有核；没传 `memswap_limit`，
`mem_limit=2g` + 宿主 swap 会把 OOM 判定推迟到换页抖动之后；`/sandbox/{data,work,out}`
落在容器可写层，写入完全没有配额——一段循环写 10GB 就能把宿主磁盘写满，波及同机所有租户
（差距分析 P0-2）。

**决策**：

1. `Settings` 新增 `cpu_limit`（默认 2.0，`gt=0, le=32`）→ `nano_cpus=int(cpu_limit*1e9)`；
   不用 `cpu_shares`（相对权重，不封顶）。
2. `memswap_limit = mem_limit`：swap 与内存同额即实际禁用 swap，容量判断只设一个数。
3. `/sandbox/{data,work,out}` 改挂 tmpfs，容量由 `Settings` 派生：`data = max(tmpfs_data_mb,
   2×max_upload_mb)`（跟上传配额联动）、`work = tmpfs_work_mb`、`out = tmpfs_out_mb`；
   选项带 `nosuid,nodev,mode=1777`——挂载点会盖掉镜像里的属主/权限，不给 `1777` 就 uid 1000
   写不进。写超在容器内表现为 `ENOSPC`。
4. `ulimits`：`fsize=fsize_limit_mb`（防单个文件写爆配额，实测先于 tmpfs 容量触发，报
   `EFBIG`）、`nofile=nofile_limit`（防句柄泄漏）。
5. `mem_limit` 默认从 `2g` 抬到 `3g`：tmpfs 页计入 cgroup 内存，不抬会把"能写多少磁盘"
   与"能用多少内存"挤在一起。
6. 不用 `storage_opt`（overlay2 只在 xfs+pquota / devicemapper 上生效，跨平台不可移植，
   配了不生效比不配更危险）。

**代价**：

- **归档 API 看不见 tmpfs**：`put_archive`/`get_archive` 只作用于容器可写层，写进 tmpfs
  挂载点会被盖住。因此 `runtime._copy_to_runtime()` 先把宿主文件 `put_archive` 到
  `/sandbox/state/.transfer`，再用容器用户 `mv` 进 tmpfs；产物回传反过来 `cp` 到该目录
  再 `get_archive`（原文件留在 `/sandbox/out`，同一会话后续代码仍可读）。每次文件搬运多一次
  exec（单文件约几十 ms）。中转目录在租借重置时被 `_RESET_SCRIPT` 一并清掉。
- tmpfs 内容随容器 restart 清空——与"每次租借重置"一致，但复用模式下的"中间产物跨轮保留"
  依赖 tmpfs，restart 后即失；这是有意的取舍。
- OOM（内存超限）会杀掉容器内内核：当前一轮表现为 `exit_code=124` 超时 + "内核可能处于未知
  状态"提示，变量丢失、需要重跑；实测另一会话不受影响（隔离生效）。
- `fsize` 是单文件兜底而非总量控制：写很多小文件仍会先撞 tmpfs 容量，报 `ENOSPC`。

**否决**：

- 只给 `/sandbox/work` 挂 tmpfs、data/out 保持可写层：上传（put_archive 直写 data）与产物
  回传（get_archive 直读 out）不需要额外改动，但"输入/交付目录无配额"这一半风险仍在。
- 用 exec + stdin 传大文件替代 put_archive：`docker-py` 的 `exec_run` 不支持 stdin，
  自定义 `APIClient` exec socket 改动面大；而 argv 传 base64 受 Linux `MAX_ARG_STRLEN`
  128KB 限制，50MB 上传要几百次 exec。中转目录方案改动最小。
- 挂宿主目录做配额卷：违反 P2/MUST NOT bind-mount，且宿主侧配额同样不可移植。

**验证**：`tests/test_pool_unit.py::test_runtime_configs_limits_cpu_swap_and_disk`、
`..._data_tmpfs_follows_upload_quota`（配置快照）；`tests/test_pool_integration.py::
test_container_has_cpu_swap_and_tmpfs_limits`（真实容器 inspect `HostConfig` 的
`NanoCpus/MemorySwap/Ulimits/Tmpfs`，容器内 `statvfs` 核对容量，写 200MB 进 128MB
`/sandbox/work` 断言 `ENOSPC`）。手工复核：`df` 显示 data/work/out = 512/512/256MB、`/tmp`
128MB；`fsize`=(256MB,256MB)、`nofile`=(1024,1024)；600MB 单文件写 work 报 `EFBIG`；
512m 容器里分配 1GB 的内核被 OOM 杀掉、另一会话正常执行。整套 `-m "not pg"` = 489 passed /
12 skipped；`-m sandbox` 全绿。

---

## ADR-029 运维边界收口：health 分层、实例心跳对账、每用户配额与登录退避

**背景**：P0 里剩下的三条都是"服务能跑但运维面/多用户面不可信"（差距分析 §3.3/§3.4/§3.5）：

- `/api/health` 免登录且返回模型名、上游 base_url、`has_key`、会话数与池状态——任何能访问端口
  的人都能读到部署细节；而它本来只是给探针用的。
- `sandbox-agent-web --cleanup` 对**全机**所有带 `sandbox-agent=runtime` 标签的容器执行
  `remove(force=True)`：同机开第二个实例（或另一个端口）时，它会删掉别人正在服务的池容器。
  启动时发现残留也只打一行 warning，没有对账闭环——进程被 `kill -9` 后容器永远留在那里。
- 登录模式只按"全局会话数"限流：一个账号开满 100 个会话就能占满池；同一账号并发刷轮次可以
  同时吃掉多个容器；登录失败没有退避，在线字典攻击零成本。

**决策**：

1. `/api/health` 只回 `{"status": "ok"}`；完整状态挪到 `/api/health/detail`（不在
   `PUBLIC_PATHS` 里，登录开启时 middleware 会要求 cookie；登录关闭时与原来一样公开）。
2. 新增 `server/instances.py`：`InstanceRegistry` 在 `workspace/.instances/<id>.json` 写心跳
   （30s 一次，含 pid/port/started_at/updated_at），`live_ids()` 把"心跳超过 90s"或
   "POSIX 上 pid 已不存在"的实例判死；`reconcile_containers()` 按容器标签
   `sandbox-agent.instance` 分档：活实例保留、死实例回收、无标签且创建超过 1h 才回收。
3. `--cleanup` 默认**预演**（只打印会删什么），加 `--yes` 才真正删；服务正常启动时先
   对账一次，之后每 5 分钟对账一次，退出时删心跳文件。
4. 登录退避：`LoginThrottle` 按 `用户名|客户端IP` 记滑动窗口失败，达到
   `login_max_failures`（默认 5）后返回 429 + `Retry-After`，成功登录清零。只认 TCP 对端
   地址，不信 `X-Forwarded-For`（否则伪造头就绕过）；反代的全局限速交给网关。
5. 每用户配额：`max_sessions_per_user`（默认 8）在 `SessionManager.create()` 的锁内校验；
   `max_turns_per_user`（默认 2）由 `try_begin_turn()`/`end_turn()` 计数，`POST .../messages`
   拿不到配额直接 429。`owner is None`（登录关闭的单用户模式）两条配额都不生效。
6. `finally` 里把 `end_turn` 与放锁放进内层 `finally`：历史落盘（`persist`）抛异常也必须
   释放配额与会话锁，否则该会话从此 409。

**代价**：

- 配额是**进程内计数**：多副本部署时每个副本各限各的，真正的全局配额要放网关或共享存储；
  本项目的既定部署形态是单进程（README §12），可以接受。
- 心跳文件写在 `workspace/.instances/`：workspace 目录成为"实例发现"的一部分，容器/进程
  迁移时需要一起带走；读心跳失败（权限/磁盘）时对账保守跳过，不误删。
- Windows 上无法用 `os.kill(pid, 0)` 探活（会真的终止进程），死实例判定完全依赖心跳时效：
  进程崩溃后最多 90s 才被认为已死——对账本来就允许这个滞后。
- `--cleanup` 语义变了（默认 dry-run）：老脚本里 `sandbox-agent-web --cleanup` 现在只打印；
  需要真删的调用方要加 `--yes`。这是有意的破坏性变更，避免误删别人的容器。
- health/detail 未登录不可见：把 `/api/health/detail` 接进监控时，探针需要带上登录 cookie
  或改看 `/api/health`（单机部署可保持登录关闭，则 detail 公开）。
- **升级顺序有要求**：旧版本实例没有心跳文件，新版本进程启动时的首次对账会把旧实例
  的池容器判成"死实例残留"删掉（旧实例会在下一次请求时自愈重建，但正在跑的那一轮会失败）。
  升级时先停旧进程再起新进程；同机多实例应同时升级，别新旧混跑。

**否决**：

- health 直接删掉而不是分层：前端/排障/`errors.py` 的提示都引用它，删掉后现场信息不足；
  分层保留信息又守住公开面。
- 用 `docker ps --filter name=` 前缀对账（规范附录 A 的写法）：本项目容器用 label 而非
  名字前缀，按 label + 实例心跳更精确，且能区分"同机另一个实例还在用的容器"。
- 全局限速改用内存 token bucket 放在 middleware：会把健康检查/静态资源也算进去，
  且与"登录失败"语义无关；按登录失败计退避更精准。
- 每用户配额放到会话存储（PG 计数）：单机文件模式没有 PG，两套实现成本高；配额本是
  内存态，重启清零可接受。

**验证**：`tests/test_instances.py`（心跳写入/刷新/删除、过期与死 pid 过滤、对账分档、
dry-run、NotFound 视为成功、Docker 失败不抛）；`tests/test_sessions_quota.py`（每用户会话
上限、全局上限优先、轮次配额与 owner=None、close_all 清计数）；`tests/test_server_api.py::
test_health_is_minimal`/`test_health_detail_reports_runtime`；`tests/test_server_pool.py`
（health/detail 的池指标）；`tests/test_server_auth.py::test_health_detail_requires_login`、
`test_login_backoff_after_repeated_failures`。手工验收（2026-11-29，真实 Docker）：写 `workspace/.instances/*.json` 心跳 + 给容器挂
`sandbox-agent.instance` 标签，`--cleanup` 预演报"保留活实例 21、删 0"且容器数不变；
`--cleanup --yes` 只删 32 个死实例残留（含历史 ghost），活实例容器与 8000 端口 dev server
的池容器均保留。第 6 次登录失败 429 + `Retry-After` 由单测覆盖。

---

## ADR-030 可观测性与销毁失败：手写 Prometheus 指标、失败进重试队列

**背景**：P1 里两条与"出问题看不见"有关（差距分析 §3.6/§3.10）：

- 池的状态只有 `/api/health` 一个出口，且它是探针端点；没有队列等待数、回收数、取用次数
  这类累计量，池"为什么慢/为什么满"只能靠翻日志。规范 §6.6/§9 要求暴露
  `containers_running/active_sessions/sessions_reaped_idle` 并接 Prometheus。
- 销毁失败是静默的：`_destroy()` 里 `remove(force=True)` 再失败只打一条 warning，容器继续
  留在宿主上——这正是"幽灵容器"的源头，也是 §4.6/§11 点名的反模式。

**决策**：

1. 不引 `prometheus_client`，在 `server/metrics.py` 手写 Prometheus 文本格式：本进程只有
   十来个 gauge/counter，手写的依赖/注册表成本更低。指标名一次定稿、只增不改；label 值
   转义 `\`、`"`、换行（抓取器对裸换行直接报解析错误）。
2. 指标面：`sandbox_up`、`sandbox_sessions_active/max`、`sandbox_sessions_per_user_max`、
   `sandbox_turns_running`、`sandbox_pool_enabled`、`sandbox_pool_containers{state=...}`、
   `sandbox_pool_waiting/leases/max`、`sandbox_pool_acquire_total`、
   `sandbox_pool_acquire_timeout_total`、`sandbox_pool_release_total`、
   `sandbox_pool_reaped_total`、`sandbox_pool_destroy_failed_total`、
   `sandbox_pool_destroy_retry_pending`，以及最近一次销毁错误的 `_info` 指标。
3. 新路由 `/api/metrics`（`text/plain; version=0.0.4`）。它不在 `PUBLIC_PATHS` 里：登录
   开启时需要 cookie，与 `/api/health/detail` 的可见性一致；登录关闭时公开。
4. `LeasePool` 加累计计数器与销毁重试队列：销毁失败时 `destroy_failed_total += 1`、
   记录 `last_destroy_error`、容器进 `_destroy_retry`；看门狗每 15s、`reap_stale()` 之后与
   `close()` 时各重试一轮（每轮最多 8 个），成功后出队。失败仍然不抛异常——它发生在归还
   路径上，抛出去会把正常轮次结束变成 500。
5. `health/detail` 增加 `pool_counters`（与 `/api/metrics` 同源），现场排障不必记两个端点。

**代价**：

- 计数是**进程内**的，重启清零；没有直方图/分位数（按需要再加 `_sum/_count` 或改成
  histogram）。这对"单进程 + 自建脚本"的部署足够，企业级接入要换成带后端的方案。
- `/api/metrics` 与 `/api/health/detail` 同级暴露：反代若把整个 `/api` 暴露到公网，仍需在
  网关层做访问控制（README §13 已有说明）。
- `_info` 指标把异常摘要放进 label，理论上每次错误都产生新序列；对本项目"错误罕见且需要
  人看"的规模可接受，指标名稳定、label 值变化不影响 Grafana 面板。

**否决**：

- 直接引入 `prometheus_client`：只为十来个指标增加依赖与全局注册表，还会让测试互相污染；
  手写文本更符合本项目"单进程、无外部依赖"的取向。
- 把指标塞进 `/api/health` 的返回体（旧做法）：免登录端点暴露部署细节的问题刚在 ADR-029
  修掉，不能又加回去。
- 销毁失败改为抛异常 / 阻塞重试：归还路径上的异常会放大成会话失败；阻塞重试会把一次
  Docker 抖动变成请求超时。异步队列 + 计数上报是更稳的折中。
- 用 `docker ps` 定期全量对账代替进程内重试：对账是"实例级"的（ADR-029），单个容器销毁
  失败先在本进程内重试，跨进程残留仍由对账兜底，两者互补。

**验证**：`tests/test_server_metrics.py`（文本格式逐行匹配抓取器语法、关键指标族在场、租约
与计数联动、无池时 `pool_enabled 0`）；`tests/test_server_auth.py::test_metrics_requires_login`
（未登录 401、登录后 200）；`tests/test_pool_unit.py::test_metrics_counters_track_lease_lifecycle`
（acquire/超时/归还/看门狗回收四类计数）与 `test_destroy_failure_enters_retry_queue`
（销毁与兜底删除都失败 → 计数 1、错误摘要入指标、重试成功后出队）。

---

## ADR-031 超时三段式与对账审计：让 SIGINT 真正生效、进程树必收、对账可观测

**背景**：

- 规范 §4.3 要求"执行有 wall-clock 超时并收割进程树"。现状是 `_handle_timeout()` 只调
  `_interrupt_runner()`，而这条链路有两个叠加的失效点，都是 2026-11-29 实测确认的：
  1. **SIGINT 被忽略**：`llm_sandbox` 用 `nohup python runner.py &` 从非交互 shell 启动 runner，
     POSIX 规定异步命令的子进程把 SIGINT/SIGQUIT 置为 `SIG_IGN`（容器内 `/proc/<pid>/status`
     的 `SigIgn` 命中 bit0/1/2），所以 `kill -SIGINT` 送进去也被忽略。
  2. **信号名写错且错误被吞**：上游发 `kill -SIGINT`，但镜像 `/bin/sh` 是 dash，内建 kill 只认
     `-INT`/`-TERM` 这类短名，实测报 `kill: Illegal option -S`；上游把 stderr 丢进 `/dev/null`
     并用 `suppress` 包住，于是"中断"永远静默失败——超时后用户 cell 仍在跑。
- 后果（改造前实测）：`sleep(300)` 超时后 `command-*.json` 仍在、`results/` 为空、runner 卡在
  `State: S`；宿主只能靠"探活失败 → 重建"收场，等于每个超时都可能退化为一次容器重建（丢变量）。
- 另一条线索：M3 的幽灵对账已闭环，但只有日志没有计数，`kill -9` 之后"回收了几个"无法量化，
  不满足规范 §9 的指标要求。
- 镜像里没有 `/bin/kill`、`pkill`、`ps`，信号只能通过 `/bin/sh -c` 的内建 kill 发；/proc 是
  唯一可用的进程信息来源。

**决策**：

1. **runner 正文加前导恢复 SIGINT**。runner 脚本正文由本项目写入容器（ADR-027 已改为容器用户
   自己写的通道），因此在 `_upload_runner_script` 里把上游常量换成
   `runner_script_source() = _RUNNER_PREAMBLE + _INTERACTIVE_RUNNER_SCRIPT`，前导只有两句：
   `import signal as _signal`、`_signal.signal(_signal.SIGINT, _signal.default_int_handler)`。
   这样上游的 SIGINT 会变成 `KeyboardInterrupt`，IPython 内核按正常中断处理、变量保留。
2. **超时不依赖上游的中断实现**。`CleanKernelSession` 覆写 `_interrupt_runner()`：先
   `_send_sigint()`（`/bin/sh -c 'kill -INT $(cat runner.pid)'`，dash 兼容），再
   `_reap_process_tree()`（扫 `/proc/*/stat` 的 PPid 递归找 runner 后代，TERM → 等 0.3s → KILL）。
3. **硬复位只留给"解释器被占住"这一种情况**。超时分支在中断后 `run("pass", timeout=3)` 探活：
   能跑就照常返回超时（变量保留）；跑不动才 `reset_kernel()`（kill -9 runner + 清命令/结果通道
   + 重新拉起 runner），`kernel_resets` 计入 `stats`，stderr 明确写"已强制重启内核：之前的
   Python 变量全部丢失，文件与产物仍在"。容器本身不 restart（2s+ 且 tmpfs 会被清）。
4. **对账结果变成指标 + 审计**：新增 `server/instances.py::ReconcileState`（线程安全累加
   `rounds_total`/`ghosts_reclaimed_dead`/`ghosts_reclaimed_unlabeled`/`failed_total`/
   `last_removed`），`main()` 的启动对账与周期对账都先 `record(report)` 再写一条
   「启动/周期对账审计：…（累计回收 死实例 N / 无标签 N，失败 N）」日志；`/api/metrics` 新增
   `sandbox_reconcile_rounds_total`、`sandbox_ghosts_reclaimed_total{kind}`、
   `sandbox_reconcile_failed_total`、`sandbox_reconcile_last_removed`，`/api/health/detail`
   带 `reconcile` 快照。

**代价**：

- **依赖上游 runner 正文形态**：前导拼接假设 `_INTERACTIVE_RUNNER_SCRIPT` 是可独立执行的完整
  脚本（当前成立），升级 `llm-sandbox` 必须重跑 `-m sandbox` 的超时用例。
- **硬复位仍会丢变量**：C 层长计算（或灾难性回溯）不让出解释器时 SIGINT 送不进去，只能复位；
  这是"宁可丢变量也不让死代码继续跑"的取舍，回显里已写明。
- **对账计数是进程内累计**，重启清零；跨进程历史要靠日志聚合。
- 进程树收割扫 `/proc` 依赖 Linux 容器环境（本项目容器固定 Linux，Windows 只在宿主侧跑，不受影响）。

**否决**：

- 改 `llm_sandbox` 源码（发 `kill -INT`）：与 ADR-005/ADR-027 一致的取向——不 fork 上游，只在
  自己的子类里覆写；上游若改好，删掉覆写即可。
- 超时立刻 `container.restart()`：ADR-014 已记录 restart 会清空 tmpfs 且耗时 2s+，把"一次慢
  查询"放大成"整个租约不可用"，比丢变量的硬复位代价更高。
- 用 `pkill`/`ps` 收集进程树：镜像里都没有；`/proc` 遍历是唯一零依赖做法。
- 用 SIGKILL 取代"TERM → KILL"两段：子进程可能正在 flush 产物文件，直接 KILL 会让
  `/sandbox/out` 留下半截文件；两段式的 0.3s 窗口成本可接受。

**验证**：

- `tests/test_kernel_reset.py`（16 passed）：`runner_script_source()` 前导在场且以原子脚本结尾；
  `_send_sigint` 用 `/bin/sh -c` + `kill -INT`（不含 `-SIGINT`）；`_interrupt_runner` 的
  `["sigint", "reap"]` 顺序；`reset_kernel()` 只重启 runner、失败上报。
- `tests/test_pool_integration.py`：`test_timeout_reaps_child_processes`（`os.posix_spawn` 出
  `sleep 300` 后宿主 `sleep(300)` → 超时退出码 124、容器内无残留、`kernel_resets == 0`、
  下一轮 `x + 1` 仍得 42）、`test_timeout_resets_unresponsive_kernel`（`os._exit(7)` 杀掉
  runner → `kernel_resets == 1`、stderr 含"重启内核"、下一轮正常）。
- 真机探针（2026-11-29）：SIGINT 前导生效后 `SigCgt` bit1 置位；`kill -INT` 可让 `sleep`/
  pbkdf2/hashlib 都正常抛 `KeyboardInterrupt`；`os._exit` 场景走硬复位且后续可执行。
- 对账：`tests/test_instances.py::test_reconcile_state_*`（累加与并发）、
  `tests/test_server_metrics.py::test_metrics_include_reconcile_counters`；真机停掉测试实例
  8011 后，其残留池容器在后续对账中回收，审计日志的累计计数与回收数一致。

---

## ADR-032 宿主目录按用户分桶：`workspace/<owner_key>/<sid>` 与 `data/<owner_key>/<file>`

### 背景

规范 §7.1 把"宿主目录键 MUST 含 `user_id`"列进四层身份叠加，本仓此前只做了三层：
鉴权中间件、会话归属 404、容器内 uid 1000，而宿主侧目录键仍是 `session_id`：

- 会话目录 `workspace/<sid>`（`session.py:71`）；
- 上传副本 `data/<name>`（`session.py:148`，ADR-021 的"共享去重"设计）。

登录一开，两个用户的目录在同一层，任何一处路径拼接疏漏都可能越界；`data/` 共享
还会通过"同名同内容不重复落盘"泄漏一比特信息（对方已经传过这个文件），
一份副本也能挤占其他租户的磁盘。这是 gap-analysis 里最后一条命中的反模式（#36）。

### 决策

1. 新增 `src/sandbox_agent/paths.py` 作为宿主路径的唯一算法来源：
   `owner_key(owner)` = 清洗后的用户名（非法字符替换、截 40 字符）+ 用户名 sha256 前 8 位；
   `None`/空串统一 `local`。桶名可读、可复现、不会因清洗撞名。
2. 新会话目录建到 `workspace/<owner_key>/<sid>/`；新上传落 `data/<owner_key>/`；
   登录开启时按 `WebSession.owner` 取桶，关闭时 `local/`。
3. **旧平铺布局仍可读**：`find_session_dir()` 先找桶内、再退回 `workspace/<sid>`；
   `Session.restore_uploads()` 在桶内找不到时兜底读旧 `data/<name>`。因此升级不强制迁移，
   老会话点开即用。
4. `--migrate-owners`（默认预演、`--yes` 真搬）：按 `state.json.owner` 把旧平铺会话目录
   搬进对应用户桶，目标已存在则跳过（幂等）；启动时发现旧平铺目录打 warning 提示。
5. 失败/并发路径同步：`store.list_records` 用双布局迭代器；`FileHistoryStore` 的
   `_dir()` 改成"找到即用"、`create_session` 建到桶内；`app.delete_session` 清掉平铺与
   桶内同名目录；上传接口的临时目录进用户桶（避免两个用户同名临时目录互见）；
   `scripts/gc_data.py` 用 `iter_data_files` 双布局遍历。
6. `Session` 新增 `owner` 字段，`Session.create(..., owner=...)`；`SessionManager` 把
   owner 传给 `Session` 与 tracer 工厂（PG/双写后端的 trace 路径也按桶解析）。
7. ADR-005 的前提在 ADR-027 之后已失效；本 ADR 不涉及容器配置。

### 代价

- 目录多一层，排障时 `ls workspace/` 要先看 owner 桶；`--migrate-owners` 与 ADR-029 的
  升级顺序一样，要求"先停旧进程再迁移"（多进程同时迁移不安全）。
- **`data/` 旧副本故意不搬**：一份副本可能被多个用户的会话按内容哈希共享，搬进任何一个
  人的桶都会让其他人读不到；保留旧平铺读取兜底更安全，只有新上传才进桶。
- Windows 与 POSIX 的路径语义不同，桶名统一 ASCII + 哈希，避免大小写/权限差异。
- 旧会话的 `state.json` 里记录的文件名不变，URL 里的 sid 不变，前端无需改动。

### 否决

- **强制迁移 + 备份**：升级即搬目录，失败要回滚，代价大于收益；旧布局读取兜底已经够用。
- **按 `session_id` 哈希分桶**：与用户无关，解决不了多租户可见性问题。
- **`data/` 也按 owner 复制一份**：同一文件多份副本，去重失效、磁盘翻倍。
- **把 owner 编进 session_id**：sid 出现在 URL 与日志里，改名即 404，且泄漏用户名结构。

### 验证

- `tests/test_owner_paths.py`：owner_key 路径安全（无 `/`、无 `..`）、两用户同名上传
  互不可见、旧平铺上传恢复可读、新会话落桶并可找回、迭代器覆盖双布局、迁移预演/真搬/幂等。
- 既有接口用例同步：`test_server_api.py`（artifacts/缺失副本）、`test_server_auth.py`
  （owner 落盘位置）、`test_session_lazy.py`（恢复与重传）。
- 全量：`-m "not pg"` 535 passed / 13 skipped；`-m sandbox` 15 passed / 2 skipped；ruff 全绿。

---

## ADR-033 read_only 根文件系统与 exec 流式传输：把"能写哪里"收敛成 tmpfs 白名单

### 背景

ADR-014 记录了"容器一次性"的结论，其中 read_only 之所以没落地，是因为 llm-sandbox 的
文件搬运依赖 Docker 归档 API（`put_archive`/`get_archive`），而 `put_archive` 会向容器可写层
写文件，容器 `read_only=True` 时直接 400。本轮（P2-1(b)）重新检查后确认两点：

1. **归档 API 看不见 tmpfs**：ADR-028 之后 `/sandbox/{data,work,out}` 都是 tmpfs，此前靠
   `/sandbox/state/.transfer` 中转目录绕开，但那只是"中转"，归档 API 仍在参与、仍需要可写层
   （`/sandbox/state` 当时落在可写层）。
2. **归档 API 在只读根下必失败**：一旦 `read_only=True`，`_upload_runner_script` 与内核命令
   通道（`_write_remote_command`/`_read_remote_result`）全部走 `put_archive`/`get_archive`，
   分别报 `400 ... "container rootfs is marked read-only"`。

真容器 spike（`spike_readonly.py`）验证了替代方案可行：`exec_start(socket=True)` 打开 exec 的
stdin 流、分块写 `cat > path` 可以 0.27s 写 5MB；`exec_start` 非 socket 模式直接返回 stdout
字节（docker-py 已去掉 8 字节帧头），5MB 读回 sha256 一致。同时确认 /sandbox/data 等 tmpfs
可写，而容器根层写入报 `Read-only file system`。

### 决策

1. `runtime_configs()` 增加 `"read_only": settings.read_only_rootfs`（默认 `True`），并删掉
   ADR-014 里"不用 read_only"的旧注释；逃生开关允许调试时退回可写层。
2. 所有运行时要写的位置都挂 tmpfs：原有 `/tmp`、`/sandbox/{data,work,out}` 之外，新增
   `/sandbox/state`、`/sandbox/skills`、`/sandbox/.interactive`、`/sandbox/.cache`、
   `/sandbox/.sandbox-pip-cache`（32m）、`/home/sandbox`，统一 `rw,nosuid,nodev,mode=1777`、
   容量取 `SANDBOX_AGENT_TMPFS_AUX_MB`（默认 128m）。这样容器内"能写哪里"就是一份白名单。
3. 新增 `src/sandbox_agent/sandbox/transfer.py`：文件进出容器不再用归档 API。
   - `write_file(session, remote, source)`：`exec_create(["/bin/sh","-c", "mkdir -p <parent> && cat > <remote>"], stdin=True)`，
     `exec_start(socket=True)` 拿到原始 socket，分块 `send`（NpipeSocket 的 `sendall` 只调一次
     `WriteFile` 不保证写完，必须按返回值循环），finally `close()` 让容器侧 `cat` 收到 EOF，
     再轮询 `exec_inspect` 的 `ExitCode`。
   - `read_file(session, remote)`：`exec_create(["cat", remote])`，`exec_start` 直接返回 bytes，
     `exec_inspect` 校验退出码。
   - 远端路径统一按 POSIX 校验与拼接：`validate_remote_path` 用 `PurePosixPath` 拒绝 `..`，
     `posixpath.dirname` 取父目录（`Path("/sandbox/data/x").parent` 在 Windows 上会变成
     `\sandbox\data`，导致 `mkdir -p` 失败）。
4. 内核命令通道覆写为 exec 流式：`CleanKernelSession._write_remote_command` 用
   `json.dumps({"id","code"})` 走 `write_file`，`_read_remote_result` 走 `read_file` + `json.loads`；
   `_ensure_runtime_dependencies` 覆写为只 `mkdir -p <commands> <results>`，跳过上游
   `pip install ipython`（只读根下 pip cache 目录不可写；镜像已预装 ipython）。
5. 非池路径的会话类统一为 `CleanKernelSession`（`_reset_on_open = False`）：上游
   `InteractiveSandboxSession._upload_runner_script` 走归档 API，只读根下必失败。
6. 产物落盘顺带改为原子写：`_read_container_file` 先写 `<name>.part` 再 `os.replace`，
   半截文件不会出现在 artifacts 目录里。

### 代价

- 每次文件搬运多一次 `docker exec`（毫秒~百毫秒级）；单文件整体走内存（样例/产物常见
  几 MB 级，可接受；`max_upload_mb` 仍是硬上限）。
- 内核命令通道不再落可写层，事后无法从容器里翻出已执行的代码/结果文件；轨迹以宿主
  `trace.jsonl` 为准。
- 主容器与 exec 多一层 shell/`cat` 进程，`pids_limit` 需留出余量（默认 256 足够）。
- 只读根 + tmpfs 白名单要求"镜像里任何运行时写路径"必须显式列出；新增写路径时要同时改
  `_memory_tmpfs()`，否则模型会看到 `EROFS`。
- Windows 上 `NpipeSocket.shutdown()` 等价于 close，不能半关闭；实现依赖"关闭连接=EOF"
  的语义，若上游 docker-py 改行为需同步调整。

### 否决

- **继续可写层**：ADR-014 的复用泄漏风险与"容器内可篡改镜像"问题仍在，且归档 API 依赖
  可写层这个耦合会一直存在。
- **只对池容器 read_only、非池保持可写**：两套文件搬运路径、两套测试，复杂度翻倍。
- **用 bind mount / volume 把宿主目录挂进容器**：违反 P2"不 bind mount 宿主目录"的规范；
  且多租户下容易挂错目录。
- **把代码/文件写进命令字符串**：大文件会撞 `ARG_MAX` 与 `exec` 长度限制，也更难脱敏。

### 验证

- `tests/test_pool_unit.py::test_runtime_configs_makes_rootfs_read_only`：`read_only is True`、
  六个辅助 tmpfs 键存在且容量正确、`read_only_rootfs=False` 时可关闭。
- `tests/test_pool_integration.py::test_read_only_rootfs_with_exec_transfer`：真实容器
  `HostConfig["ReadonlyRootfs"] is True`；容器根写 `/opt` 报 `EROFS(30)`；`session.upload()`
  落 `/sandbox/data` 后 pandas 可读；写 `/sandbox/out/summary.csv` 后产物回传到宿主。
- `tests/test_runtime_lease.py`、`tests/test_runtime_skills.py`、`tests/fakes.py` 同步改为
  `write_file`/`read_file` 语义；`test_upload_does_not_touch_host_permissions` 固化"不再 chmod
  宿主文件"。
- 全量：`-m "not pg"` 538 passed / 12 skipped；`-m sandbox` 16 passed / 2 skipped；ruff 全绿。

---

## ADR-034 单一执行结果结构与审计事件：让状态与动作可以机器检索

### 背景

规范 §8 要求运行时只返回一种结果结构（`status/exit_code/stdout/stderr/duration_s/outputs/error`），
§9 要求审计事件按类别可检索。改造前：`ExecResult` 只有 `ok` 属性；"成功/超时/被拦"的映射只在
`render_result` 生成的中文文本里（模型与人都读文本，但评估脚本与看板没法定量）；trace 的 `exec`
事件有 `exit_code` 与 `duration_ms`，却没有统一枚举，也没有产物摘要。审计方面，创建/销毁/文件
读取都散落在 trace 事件里，运维要在每个会话目录里翻 `trace.jsonl` 才能回答"昨天谁读了哪些上传
文件"，而会话目录会被清理。

### 决策

1. `ExecResult` 增加 `status` 属性，四值：`success` / `error` / `timeout` / `resource_limit`。
   优先级：`timed_out` → timeout；`exit_code == 0` → success；`exit_code == 137` 或 stderr 命中
   资源类标记（`MemoryError`、`Killed`、`Out of memory`、`No space left on device`、
   `File too large`、`Read-only file system`、`Too many open files`）→ resource_limit；其余 error。
2. 增加 `duration_s`、`outputs`（`name` + `size` + sha256 前 16 位）与 `as_record()`；
   `stdout/stderr` 正文默认不进结构记录（模型面由工具文本协议承载、复现面由 trace payload
   承载），需要全量的调用方显式 `include_output=True`。
3. trace 的 `exec` 事件与 `exec_timeout`/`exec_error` 事件补 `status`/`duration_s`/`outputs`/
   `error`；工具回显头统一为 `[执行 #id] {中文状态} · {duration_s}s · exit=N · status={枚举}`。
4. 新增 `src/sandbox_agent/audit.py`：`audit_event(action, **fields)` 把 JSON 行写到独立
   logger `sandbox_agent.audit`，`ts` 用 UTC；action 白名单固定六类
   `session.created|session.opened|session.destroyed|executed|file_read|reconciled`，拼错直接
   `ValueError`（下游按 action 统计，改名等于丢历史）。
5. 调用点：`Session.create`/`close`、`SessionManager.open_existing`、`SandboxRuntime` 的所有
   执行返回路径（成功/超时/沙箱异常/被静态审查拦截/沙箱不可用）、`inspect_data_file`
   （`file_read`，带文件名/字节数/预览类型）、`app.py` 的启动与周期对账（`reconciled`）。
6. 审计与 trace 分工：trace 面向"复现这一轮到底跑了什么"（含代码与 stdout 片段，存会话目录）；
   审计面向"谁在什么时候做了什么、量是多少"（存服务日志，随日志轮转）。两侧都不复制正文。

### 代价

- `status` 是启发式的：`resource_limit` 依赖错误文案标记，未来 Python/pandas 改文案时要补标记；
  "未知异常"一律 `error`，不会为了更细而发明第五个状态（规范只定义四值）。
- 审计与业务日志同文件，靠 `"audit":` 字段区分；需要独立落盘（合规场景）时外部加 handler，
  不改代码。审计失败只告警、不阻断主流程（审计日志写不了不能拖垮用户这一轮）。
- `_audit_exec` 在每次执行多一次 JSON 序列化与日志写入，量级微秒，可忽略。
- 会话销毁的审计在 `tracer.close()` 之后发，原因：审计走 logger，不依赖 trace 目录仍存在。

### 否决

- **把审计写进 trace 而不新开 logger**：trace 按会话目录存、会被清理，回答不了跨会话的
  "谁读了什么"；而且审计要在会话结束之后仍然可见。
- **新增 REST 审计查询接口**：规范明确"不新增 REST 面"，现阶段的消费者是日志与 `/api/metrics`；
  真要做查询应连同持久化一起设计（PG 后端已有地方放）。
- **把 stdout/stderr 全量塞进 `as_record()`**：trace 已存过长片段，审计再存一份会让日志体积
  翻倍且带敏感数据；结构化记录只保留状态与计量。
- **给 `status` 加更多值（如 `blocked`）**：规范四值足矣；被静态审查拦截属于 `error`，
  `blocked` 标记仍保留在 `ExecResult` 上供工具文本与测试使用。

### 验证

- `tests/test_exec_result_status.py`（12 例）：四态映射（含 137、MemoryError、ENOSPC、普通异常、
  blocked）、`duration_s`、产物 digest（存在/缺失）、`as_record` 默认不带正文、回显头带
  `status=`。
- `tests/test_audit_events.py`（6 例）：JSON 单行形状、未知 action 抛错、六类白名单、会话
  创建/销毁、`inspect_data_file` 的 `file_read`、`_audit_exec` 的 `executed` 字段。
- 真机探针（`probe_p23.py`）：一次真实执行 → `status=success`、`duration_s=0.289`、
  `outputs=[{name:report.csv,size:8,digest:492d5ea496056f1a}]`；同一轮日志出现
  `session.created` / `executed` / `reconciled` / `session.destroyed` 四条审计 JSON。
- 全量：`ruff check --no-cache src tests` 全绿；`-m "not pg"` 556 passed / 12 skipped
  （较上轮 +18）；`-m sandbox` 16 passed / 2 skipped。

---

## ADR-035 多 worker 部署：池容量按进程均分、实例心跳逐进程登记

**背景**

容器池是进程内对象：`LeasePool` 自己持有一个 llm-sandbox pool manager。`uvicorn
--workers N` 会 fork/ spawn 出 N 个独立进程，于是每个进程都按 `POOL_SIZE` 建池，
实际容量变成 N×POOL_SIZE；更糟的是各 worker 的 `--cleanup`/对账只看得见自己的容器，
互相把对方的活容器当"死实例残留"删掉。

**决策**

1. `Settings.workers` + CLI `--workers`：`>1` 时由 `main()` 用 uvicorn 的 factory
   （`sandbox_agent.server.app:build_app`）拉起多进程，并把 `SANDBOX_AGENT_WORKERS`
   写回 env —— worker 进程重新构造 `Settings` 时必须读到同一个数字，否则池容量
   仍按 1 算（冒烟时踩过：日志 `workers=1，本进程 max=12`，总容量 24）。
2. 每进程池容量 = `ceil(POOL_SIZE / workers)`（`_max_per_worker()`），prewarm 取
   `min(prewarm, 每进程上限)`；`stats()` 里的 `max`/`prewarm` 是每进程值，另给
   `workers` 与 `configured_max`，`/api/health/detail`、`/api/metrics`
   （`sandbox_workers`、`sandbox_pool_max`）都能核对部署形态。
3. 实例心跳与对账保持"每进程一份"：每个 worker 用同一个 `workspace/` 目录登记
   `<instance_id>.json`，启动时各做一次对账，之后由各自的心跳线程每 5 分钟对账；
   `live_ids()` 会把别的 worker 的心跳算进来，所以不会互删活容器。
4. 回收幂等：多 worker 同时删同一个幽灵容器时 Docker 返回 409 Conflict
   （"removal … is already in progress"），`reconcile_containers` 把它与 404 一样
   视为回收成功，不记 `failed`（冒烟时两 worker 各记 1 个失败，就是这里）。
5. 关停钩子：`create_app(shutdown_hooks=...)` 在 lifespan 退出时执行
   `InstanceRegistry.unregister()`，正常 SIGTERM/CTRL_BREAK 下不留幽灵心跳。

**代价**

- 每进程一份池：预热容器总数 = `workers × prewarm`，内存换算要按进程数算。
- 跨进程仍是进程内状态：登录退避、每用户会话/轮次配额都在各自进程里计数；
  公网部署需要网关限速与会话粘性（或把计数搬 Redis，目前不做）。
- `uvicorn --reload` 与多 worker 不兼容（uvicorn 自己的限制）。
- Windows 上硬杀进程不会走 lifespan，心跳文件会残留；靠其他实例的 90s 过期判定
  回收（`STALE_AFTER_S`），`--cleanup` 也能清。

**否决**

- 继续只在文档里锁死单进程：容量上限永远卡在 12 个并发轮次，且 `--workers`
  是 uvicorn 的常规用法，靠"不要用"约束不可靠。
- 跨进程共享一个池（Redis 编排容器）：改造面远超本次范围，且单机部署没有收益。
- 外部 Redis 闸门做全局限速：登录/配额仍是进程内，加闸门不解决一致性问题。

**验证**

- `tests/test_server_workers.py`：容量均分（12/3 → max 4）、metrics gauge、关停钩子
  真删心跳文件；`tests/test_pool_unit.py` 两条拆分用例。
- 真机冒烟（port 8014，`--workers 2`，auth 关闭）：`/api/health/detail` 回
  `workers=2`、`pool.max=6`、`configured_max=12`；`/api/metrics` 含
  `sandbox_workers 2`、`sandbox_pool_max 6`；两个 worker 各自登记心跳，池里
  各 2 个 idle 容器（合计 4 = 2×prewarm）。

---

## ADR-036 seccomp / AppArmor：沿用 Docker 默认 profile，AppArmor 在 Docker Desktop 不适用

### 背景

规范 §5.4 把 seccomp / AppArmor 列为 SHOULD。评审时（`docs/sandbox-gap-analysis.md`
§3.13）的现状是"依赖 Docker 默认 seccomp 与 `docker-default` AppArmor profile，没有显式
收紧"，判定为缺失。P2-2 的任务是把它要么落地、要么明确记录为不适用，并留下可复查的
证据。

### 决策

1. **不自研 seccomp profile，沿用 Docker 默认 `profile=builtin`。** 默认 profile 覆盖约
   300 个 syscall，容器内实测 `Seccomp: 2`（filter 模式）、`Seccomp_filters: 3`。自研的
   风险是 pandas/numpy 的 `mmap/io_uring/memfd_create/clone3`、matplotlib 字体渲染等被
   误拦，以"偶发段错误"形式炸且难归因；收益却主要是关掉几个提权相关 syscall，而我们
   已 `cap_drop ALL` + 非 root + 只读根。
2. **不显式传 `security_opt: ["seccomp=..."]`。** 自定义 profile 文件必须在 Docker daemon
   所在主机（Docker Desktop 是 VM 内部），从 Windows 宿主路径无法被 daemon 读取；放进镜像
   也没有用（daemon 只读宿主文件）。默认 profile 本来就会自动应用，显式声明只会引入一条
   不可移植的配置。
3. **AppArmor 在当前部署形态不适用。** 实测 Docker Desktop 的 LinuxKit VM：
   `/sys/module/apparmor/parameters/enabled` = `N`，容器内 `/proc/self/attr/current` =
   `kernel`，`docker info` 的 SecurityOptions 只有 `seccomp` 与 `cgroupns`。没有该模块
   就无法挂 profile（`apparmor=...` 会直接失败）。将来上 k8s 或原生 Linux 时，用
   `RuntimeDefault` / 自定义 profile，写进部署清单而不是本项目代码。
4. **把加固姿态固化成回归断言。** 新增
   `tests/test_pool_integration.py::test_container_security_posture`（`-m sandbox`）：
   断言 `CapDrop == ["ALL"]`、无 `CapAdd`、`ReadonlyRootfs is True`、`SecurityOpt` 含
   `no-new-privileges:true`、`MaskedPaths` 含 `/proc/kcore`、`ReadonlyPaths` 含
   `/proc/sys`，容器内 `Seccomp: 2` / `NoNewPrivs: 1` / `CapEff: 0`。

### 代价

- 默认 profile 会允许一部分本可更严格限制的 syscall；在 `cap_drop ALL` + 非 root + 只读根
  下可利用面很小，但不是零。
- Windows / Docker Desktop 上无法验证 AppArmor，只能记录"不适用"；高合规部署需在目标
  平台（k8s / 原生 Linux）再验一遍。
- 保护水平跟随 Docker Engine 的默认 profile；升级 Engine 需要重跑这条 sandbox 用例
  （已在测试里覆盖关键位）。

### 否决

- **自研 seccomp profile**：误拦的代价是随机崩溃与难归因，收益低于现有的加固叠加。
- **`seccomp=unconfined`**：更弱，与目标相反。
- **把 profile 文件放进镜像**：daemon 不读镜像内文件，不可行。
- **在本项目里声明 AppArmor**：当前宿主没有 AppArmor，声明即失败。

### 验证

- 真机探针（2026-11-30）：`HostConfig.SecurityOpt` = `["no-new-privileges:true"]`、
  `CapDrop` = `["ALL"]`、`CapAdd` = None、`ReadonlyRootfs` = True、12 条 `MaskedPaths`、
  5 条 `ReadonlyPaths`；容器内 `Seccomp: 2`、`Seccomp_filters: 3`、`NoNewPrivs: 1`、
  `CapEff: 0000000000000000`；`unshare -U` 被拒（`Operation not permitted`），`mount`
  被拒（`must be superuser`）。
- `tests/test_pool_integration.py::test_container_security_posture` 通过（`-m sandbox`，
  该文件 9 passed）。

---

## ADR-037 回看用"展示版正文"：占位符回填结果另存元信息，正文保持原文

### 背景

2026-11-30 实测事故（会话 `20261130-224421-75e4`）：回答里写着「总额 [[total]] 元」，
实时 SSE 发出去的是回填过的「2,815,766 元」，但刷新后满屏 `[[total]]`。原因是回填只发生在
`runner.execute_turn` 的内存里，落盘的是模型原始消息；而 `session.runtime.emits` 每轮清空，
刷新时**没有任何地方**能再解析这些名字，只能原样显示。

### 决策

1. **展示版正文挂在消息元信息上**：`store.with_display(messages, text)` 把回填后的文本写进
   本轮最后一条有正文的 AI 消息的 `additional_kwargs["display_content"]`，`content` 不动。
   随 `messages_to_dict`/`messages_from_dict` 一起落盘，file/PG 两种后端都天然支持。
2. **回看优先、上下文不回退**：`store.transcript` 渲染时优先取 `display_content`，模型重读
   历史仍看到 `[[名字]]`（占位符只在产生它的那一轮有意义）。
3. **由 app 层传值**：`manager.persist(..., display=outcome.answer)`，`app.post_message`
   在 `execute_turn` 之后取 `outcome.answer`（含返工/续写/截断提示后的最终正文）。

### 代价

- 历史里多存一份回答正文（约占回答长度）；同文本时不写，避免无意义重复。
- **修复前的旧会话没有这份元信息**，刷新仍是占位符，只能重跑该轮或人工修数据（未做自动回填，
  见否决）。新增落盘之后才有展示版。
- 依赖 `additional_kwargs` 在序列化后保留；`langchain_openai` 不会把未知键发给模型（已验证）。

### 否决

- **直接把 `content` 改写成数字**：模型下一轮重读历史会以为这些数是自己写的，接管后继续手写
  数字，ADR-018 的"值由代码算出、模型只起名字"就断了；改历史等于篡改上下文。
- **读取时按 trace 的 answer 反查回填**：trace 可能不落本地（`trace_backend=pg`），且两轮结构
  相同的回答（只有数字不同）骨架一样、无法唯一对应，误配会把别的轮的数字贴上来。
- **存成 state 顶层字段**：file 后端每次 `append_state` 会整份重写并重新 `dump_history`，
  顶层字段保不住；挂在消息上才能跟着消息一起走。

