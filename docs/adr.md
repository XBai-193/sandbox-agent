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
  与本项目"代码只在容器里跑"的安全模型和 `max_steps=40` 的预算控制直接冲突。
- **把口径硬编码进 `prompts.py`**：每个会话都要背这段 token，改一次要发版，且无法复用。
- **零依赖自建 skill 加载器**：约 170 行可控，但会得到一份不兼容 Agent Skills 规范的私有格式；  
  仅作为 deepagents 出问题时的降级预案（把 `SkillsMiddleware` vendor 进 `src/sandbox_agent/vendor/`）。
