# sandbox-agent

**在可丢弃的 Docker 沙箱里跑模型写的代码，用它完成 Excel/JSON 数据分析，并支持连续追问。**

核心理由只有一句：模型写的代码是不可信输入（可能算错、可能被数据里的内容注入），  
所以**执行必须在容器里，且容器默认断网、丢弃能力、限制资源**；而分析质量靠的是  
"文件清单 + 结构探察 + 必须打印 + 结论可追溯"这套上下文与工具设计，不是靠换更大的模型。

| 能力                                 | 实现                                                               |
| ---------------------------------- | ---------------------------------------------------------------- |
| 上传并分析 Excel / CSV / JSON / Parquet | 宿主校验后拷入 `/sandbox/data`，容器内 pandas 读取                            |
| 多轮追问、复用上轮变量                        | `InteractiveSandboxSession` 常驻 IPython 内核；会话向容器池租容器，租约内变量保留      |
| 安全隔离                               | 断网、`cap_drop: ALL`、`no-new-privileges`、内存/PID 上限、容器内非 root 用户（uid 1000）、根文件系统只读、无宿主挂载 |
| 异常处理                               | 超时/容器失联/内核崩溃分别映射退出码，自动重建并**明确告知状态丢失**                            |
| 结果回显                               | 结构化文本协议（状态/耗时/stdout/stderr/产物/下一步）                              |
| 图表与导出                              | 写 `/sandbox/out`，执行后自动回传到 `workspace/<用户>/<会话>/artifacts/`     |
| Web 界面                             | Vue 3 + TypeScript + SSE：**答案逐字流式**、**代码边生成边显示**、**可交互图表**、上传与多轮 |
| 可观测                                | 每次执行落 JSONL（代码正文 + stdout 尾部 + 耗时/退出码/产物），每轮问答单独落 `turn` 事件                    |

---

## 1. 架构

```
┌──────────────┐
│  用户 (CLI)  │  /upload  /files  /restart  /trace
└──────┬───────┘
       │ 自然语言 + 附件清单
┌──────▼──────────────────────────────────────────────┐
│ 编排层  LangChain 1.x  create_agent (LangGraph)      │
│  · 系统提示词：环境事实 + 工作循环 + 输出规范        │
│  · 历史按"轮"裁剪，不拆散 tool_calls / ToolMessage   │
└──────┬──────────────────────────────────────────────┘
       │ 工具调用（3 个）
┌──────▼───────────┬──────────────────┬───────────────┐
│ list_data_files  │ inspect_data_file│ run_python    │
│ 容器文件清单     │ 宿主 pandas 预览 │ 沙箱执行      │
└──────┬───────────┴────────┬─────────┴───────┬───────┘
       │                    │                 │
       │              data/ 暂存副本     ┌────▼─────────────────────┐
       │                                │ 沙箱层 SandboxRuntime    │
       │                                │ llm-sandbox 0.3.46       │
       │                                │ Docker API（非 CLI）     │
       │                                └────┬─────────────────────┘
       │                                     │ 每会话租一个容器（池容量 12）
       │                          ┌──────────▼──────────────────────┐
       │                          │ /sandbox/data  输入（只读使用） │
       │                          │ /sandbox/work  中间文件         │
       │                          │ /sandbox/out   交付产物         │
       │                          └──────────┬──────────────────────┘
       │                                     │ 执行后扫描并回传
┌──────▼─────────────────────────────────────▼──────────────────────┐
│观测层  workspace/<session>/trace.jsonl + artifacts/              │
└──────────────────────────────────────────────────────────────────┘
```

分层职责：

| 层  | 文件                        | 职责             | 不做什么       |
| -- | ------------------------- | -------------- | ---------- |
| 交互 | `cli.py`                  | REPL、命令、工具调用回显 | 不拼提示词、不碰容器 |
| 编排 | `agent.py` / `prompts.py` | 模型装配、历史裁剪、规范约束 | 不执行代码      |
| 工具 | `tools/*.py`              | ACI 设计、结果渲染    | 不做安全判定     |
| 沙箱 | `sandbox/runtime.py`      | 容器生命周期、文件搬运、自愈 | 不理解业务      |
| 策略 | `sandbox/policy.py`       | 执行前静态拒绝        | **不是安全边界** |
| 观测 | `trace.py`                | JSONL 轨迹       | 不影响主流程     |

---

## 2. 快速开始

前置：Python 3.13、[uv](https://docs.astral.sh/uv/)、Docker（本机 Docker Desktop 即可）。

```bash
cd sandbox-agent

# 1) 配置模型（OpenAI 兼容接口）
cp .env.example .env
#   编辑 .env：SANDBOX_AGENT_MODEL / SANDBOX_AGENT_MODEL_BASE_URL / SANDBOX_AGENT_MODEL_API_KEY
#
#   本机已按自建 vLLM 配好（OpenAI 兼容）：
#   SANDBOX_AGENT_MODEL=openai:qwen3.8-27b-nvfp4
#   SANDBOX_AGENT_MODEL_BASE_URL=http://172.16.23.100:8000/v1
#   SANDBOX_AGENT_MODEL_API_KEY=<vLLM 服务的 key>
#   要求：服务需启用 tool calling（vLLM 启动参数 --enable-auto-tool-choice
#   与 --tool-call-parser hermes），否则智能体无法调用工具。

# 2) 安装依赖（生成/复用 uv.lock）
uv sync

# 3) 构建沙箱镜像（约 716MB，含 pandas/matplotlib/pyarrow；国内默认走清华源）
#    Windows 用 PowerShell（不要用 bash —— 会落到 WSL，那里没有 docker）
powershell -ExecutionPolicy Bypass -File .\scripts\build_image.ps1
#    macOS / Linux / Git Bash：
#    bash scripts/build_image.sh

# 4) 自检：Docker 端点、镜像、密钥、目录权限
uv run sandbox-agent --doctor

# 5) 跑起来
uv run sandbox-agent -f data/samples/sales_2024.xlsx

# 6) Web 界面（可选）
cd web && npm install && npm run build && cd ..
uv run sandbox-agent-web            # http://127.0.0.1:8000
uv run sandbox-agent-web --workers 2  # 多进程：每进程池 = ceil(POOL_SIZE/WORKERS)（ADR-035）
.\scripts\start_agent.ps1           # 同上，带启动信息与日志文件（日常推荐）
# 开发模式（热更新）：cd web && npm run dev → http://127.0.0.1:5173
```

进入交互后：

```
你 › 这份数据里各区域销售额排名如何？6 月有没有异常？
你 › 只看华南，把月度趋势画成图
你 › /files
你 › /exit
```

一次性提问：

```bash
uv run sandbox-agent -f data/samples/sales_2024.xlsx \
  "按区域汇总销售额并说明口径，不要画图"
```

> **Windows 且项目在 D 盘：先跑一次 `scripts/setup_env.ps1`**
>
> ```powershell
> powershell -ExecutionPolicy Bypass -File .\scripts\setup_env.ps1
> ```
>
> 它会在 C 盘建 venv，并把项目里的 `.venv` 做成指向它的**目录联接（junction）**，  
> 之后 `uv sync` / `uv run` 照常使用，不会再有 `VIRTUAL_ENV ... does not match .venv` 警告。
>
> 原因：本机的安全客户端只允许 **C 盘**上的可执行文件访问 Docker 命名管道；  
> 解释器若真在 D 盘，`docker.from_env()` 会报 `(5, 'CreateFile', '拒绝访问')`，  
> 而 `uv run` 默认会在项目目录建 `.venv`（就在 D 盘）。
>
> 备选（每次会话都要设）：`$env:UV_PROJECT_ENVIRONMENT="$env:USERPROFILE\.venvs\sandbox-agent"`，  
> 或直接 `uv run --active ...` 使用已激活的环境。

> **Windows 上不要用 `bash` 跑脚本**：PowerShell 里的 `bash` 指向 `C:\Windows\System32\bash.exe`（WSL），  
> 而 Docker Desktop 的 Hyper-V 后端不会把 docker CLI 注入 WSL 发行版（WSL1 更不支持），  
> 于是会报 `The command 'docker' could not be found in this WSL 2 distro`。  
> 用上面的 `.ps1`，或显式调 Git Bash：  
> `"C:\Program Files\Git\bin\bash.exe" scripts/build_image.sh`。

> 样例数据由 `uv run python scripts/make_sample_data.py` 生成，  
> 刻意包含两个工作表、缺失渠道、退货负数与 6 月促销异常，用来验证"先看结构再算"。

---

## 3. 项目结构

```
sandbox-agent/
├── pyproject.toml            # 依赖与工具配置（uv 管理）
├── uv.lock                   # 锁定版本，保证可复现
├── .python-version           # 3.13.13
├── .env.example              # 全部可调项
├── docker/
│   ├── Dockerfile            # 沙箱运行时镜像（依赖冻结 + 离线）
│   └── compose.yaml          # build / debug 两个 profile
├── scripts/
│   ├── setup_env.ps1         # Windows 一键初始化（C 盘 venv + .venv 联接）
│   ├── build_image.sh        # 构建 + 自检（macOS/Linux/Git Bash）
│   ├── build_image.ps1       # 构建 + 自检（Windows 原生，绕开 WSL）
│   ├── sandbox_shell.sh      # 同规格调试容器
│   ├── sandbox_shell.ps1     # 同上（Windows）
│   └── make_sample_data.py   # 生成演示数据
├── skills/                   # 技能：按需加载的方法论（SKILL.md + scripts/ + references/）
│   └── access-latency-report # 接入时延分析报告（3 图 + 正文，口径写死）
├── src/sandbox_agent/
│   ├── cli.py                # REPL / 一次性提问 / doctor
│   ├── agent.py              # create_agent 装配、历史裁剪
│   ├── runner.py             # 单轮执行（CLI 与 Web 共用）
│   ├── errors.py             # 模型异常 → 可执行建议
│   ├── prompts.py            # 系统提示词（环境事实 + 输出规范）
│   ├── session.py            # 会话 = 配置 + 容器 + 上传 + 轨迹
│   ├── ingest.py             # 上传校验（类型/大小/文件名/哈希）
│   ├── config.py             # pydantic-settings 配置
│   ├── text.py               # 去 ANSI、按需截断
│   ├── trace.py              # JSONL 轨迹
│   ├── server/               # FastAPI + SSE（Web 层）
│   │   ├── app.py            # 路由、SSE、静态资源
│   │   └── manager.py        # 会话池与 LRU 淘汰
│   ├── sandbox/
│   │   ├── runtime.py        # 容器生命周期、执行、产物、自愈
│   │   ├── policy.py         # AST 静态审查（advisory）
│   │   └── docker_env.py     # Docker 端点探测（Windows 适配）
│   └── tools/
│       ├── execute.py        # run_python + 结果渲染
│       └── files.py          # 文件清单 + 结构探察
├── web/                      # Vue 3 + TypeScript 前端
│   ├── src/App.vue           # 布局、状态、SSE 事件归并
│   ├── src/api.ts            # 类型化客户端 + SSE 解析
│   ├── src/components/       # Sidebar / ChatMessage / ArtifactCard
│   └── vite.config.ts        # 开发代理 /api → 8000
├── tests/                    # 43 项：单测 + CLI e2e + HTTP/SSE
├── evals/                    # 预留：真实模型评估用例
├── data/                     # 上传文件宿主暂存（含 samples/；运行时按 data/<owner_key>/ 分桶）
└── workspace/                # 会话目录：workspace/<owner_key>/<sid>/{state.json,trace.jsonl,artifacts}
```

---

## 4. 依赖说明

**宿主侧（`pyproject.toml`）**

| 依赖                               | 版本           | 作用                        | 说明                                        |
| -------------------------------- | ------------ | ------------------------- | ----------------------------------------- |
| `llm-sandbox[docker]`            | ≥0.3.46,<0.4 | 沙箱抽象 + Docker 客户端         | 只用到 `InteractiveSandboxSession` 与文件拷贝 API |
| `langchain`                      | ≥1.0,<2.0    | `create_agent`（LangGraph） | 1.x 已移除 `AgentExecutor`，必须用新入口            |
| `langchain-openai`               | ≥1.0,<2.0    | OpenAI 兼容模型               | 换网关只需改 `base_url`                         |
| `pandas` / `openpyxl`            | 2.2+/3.1+    | 宿主侧文件结构预览                 | 不参与正式计算，只做 `inspect_data_file`            |
| `pydantic` / `pydantic-settings` | 2.11+        | 配置校验                      | 配置错误在启动时暴露                                |
| `rich`                           | ≥13.9        | 终端渲染                      | 表格、Markdown、状态动画                          |
| `pytest` / `ruff`                | dev          | 测试与静态检查                   | `uv run pytest`、`uv run ruff check`       |

**沙箱镜像内（`docker/Dockerfile`）**

| 依赖                       | 作用                         |
| ------------------------ | -------------------------- |
| pandas / numpy / pyarrow | 表格与列式数据                    |
| openpyxl / xlsxwriter    | 读写 Excel（`.xlsx`），支持多工作表   |
| matplotlib               | 出图（Agg 后端 + 文泉驿中文字体）       |
| scipy                    | 统计检验、插值                    |
| tabulate                 | `df.to_markdown()`         |
| ipython                  | 交互内核（llm-sandbox 的会话状态依赖它） |

镜像里**不装** jupyter、不装 notebook、不装网络库；`PIP_NO_INDEX=1` 让运行期无法从公网装包。

---

## 5. 容器化：配置与启动方式

### 5.1 生命周期（和常见"compose 常驻"不同）

容器**不是**常驻服务，而是由容器池按租约提供（`LeasePool` + `CleanKernelSession`）：

| 时机             | 动作                                                           |
| -------------- | ------------------------------------------------------------ |
| 服务启动           | 建池；`POOL_PREWARM` 个容器在后台预热（只建容器，不启内核）                        |
| 新建会话           | 只登记目录与历史，**不占容器**（毫秒级）                                       |
| 首次提问/上传        | 从池里租一个容器 → 清空上一个租户的内核与目录 → 拉起 IPython runner（约 1.5s），重放已上传文件 |
| 后续提问           | 粘着同一容器，**变量保留**                                              |
| 执行后            | 扫描 `/sandbox/out`，把新文件回传到本机                                  |
| 空闲 10 分钟 / 池满  | 归还容器（变量丢失，下次执行重建并重放文件）                                       |
| `/restart` 或异常 | 丢弃当前容器（不回池），另租一个并重放文件                                        |
| 退出             | 停流量后销毁池内全部容器，镜像保留（`keep_template=True`）                      |

> 池满时请求排队最多 `POOL_ACQUIRE_TIMEOUT_S`（默认 60s），SSE 会先推 `queued` 事件；  
> 超时返回明确错误，而不是像旧实现那样把别人的会话踢掉。

### 5.2 运行时硬约束

```python
runtime_configs = {
    "user": "sandbox",                          # 容器内非 root（覆盖上游硬编码的 root），见下
    "network_mode": "none",                     # 完全断网：注入的代码无法外传数据
    "mem_limit": "3g",                          # 内存上限（tmpfs 占用也计入）
    "memswap_limit": "3g",                      # swap 与内存同额＝实际禁用 swap
    "nano_cpus": 2_000_000_000,                 # CPU 配额（2 核），防单容器吃满宿主
    "pids_limit": 256,                          # 限制 fork 炸弹
    "ulimits": [fsize=256MB, nofile=1024],      # 单文件 / 打开文件数兜底
    "cap_drop": ["ALL"],                        # 丢弃 CHOWN/NET_RAW/SYS_ADMIN...
    "security_opt": ["no-new-privileges:true"],  # 阻断 setuid 提权
    "read_only": True,                          # 根文件系统只读：可写处只剩下面的 tmpfs
    "tmpfs": {                                  # 磁盘配额：写超在容器内就是 ENOSPC
        "/tmp": "rw,nosuid,size=128m",
        "/sandbox/data": "rw,nosuid,nodev,mode=1777,size=512m",
        "/sandbox/work": "rw,nosuid,nodev,mode=1777,size=512m",
        "/sandbox/out": "rw,nosuid,nodev,mode=1777,size=256m",
        # 只读根下，运行时要写的每个位置都得是 tmpfs（ADR-033）
        "/sandbox/state": "rw,nosuid,nodev,mode=1777,size=128m",
        "/sandbox/skills": "rw,nosuid,nodev,mode=1777,size=128m",
        "/sandbox/.interactive": "rw,nosuid,nodev,mode=1777,size=128m",
        "/sandbox/.cache": "rw,nosuid,nodev,mode=1777,size=128m",
        "/sandbox/.sandbox-pip-cache": "rw,nosuid,nodev,mode=1777,size=32m",
        "/home/sandbox": "rw,nosuid,nodev,mode=1777,size=128m",
    },
    "init": True,                               # tini 回收僵尸进程
    "labels": {"sandbox-agent": "runtime", "sandbox-agent.pool": "1"},
}
```

> 池容器与 CLI 自建容器共用同一份 `runtime_configs()`（`sandbox/pool.py`），  
> 只有池容器多一个 `sandbox-agent.pool=1` 标签，方便运维区分。

资源参数全部来自 `Settings`，一处定义、两处共用（ADR-028）：

| 环境变量                          | 默认  | 含义                                                    |
| ----------------------------- | --- | ----------------------------------------------------- |
| `SANDBOX_AGENT_MEM_LIMIT`     | 3g  | 每容器内存上限（tmpfs 占用也计入），swap 与它同额                       |
| `SANDBOX_AGENT_CPU_LIMIT`     | 2.0 | 每容器 CPU 核数，换算成 Docker 的 `nano_cpus`                   |
| `SANDBOX_AGENT_PIDS_LIMIT`    | 256 | 每容器进程数上限，防 fork 炸弹                                     |
| `SANDBOX_AGENT_TMPFS_DATA_MB` | 512 | `/sandbox/data` 容量下限；实际取 `max(本值, 2×MAX_UPLOAD_MB)`   |
| `SANDBOX_AGENT_TMPFS_WORK_MB` | 512 | `/sandbox/work` 容量                                    |
| `SANDBOX_AGENT_TMPFS_OUT_MB`  | 256 | `/sandbox/out` 容量                                     |
| `SANDBOX_AGENT_FSIZE_LIMIT_MB` | 256 | 单文件大小上限（`ulimit fsize`），防一次 `df.to_csv` 写爆             |
| `SANDBOX_AGENT_NOFILE_LIMIT`  | 1024 | 打开文件数上限（`ulimit nofile`）                              |
| `SANDBOX_AGENT_TMPFS_AUX_MB`  | 128 | 辅助 tmpfs（state/skills/通道/缓存/home）的单挂载上限            |
| `SANDBOX_AGENT_READ_ONLY_ROOTFS` | 1 | 根文件系统只读；调试可设 0 退回可写层（上传/回传不依赖它）             |

**为什么 `/sandbox/{data,work,out}` 是 tmpfs（磁盘配额）**：容器可写层本身没有配额，  
一段循环写 10GB 就能把宿主磁盘写满，而磁盘耗尽会波及同机所有租户。改成 tmpfs 后超限  
直接变成容器内的 `ENOSPC`（个别超大单文件会先撞 `fsize`，报 `EFBIG`），模型能看懂并改写。  
两个代价：① tmpfs 页计入 cgroup 内存，所以 `MEM_LIMIT` 默认抬到 3g，否则"能写多少文件"  
和"能用多少内存"互相挤占；② 容器 restart 会清空 tmpfs——这与"每次租借都重置"的语义一致。  
文件进出容器不经过可写层：上传与产物回传都走 exec 流式（`sandbox/transfer.py`），  
`docker cp` 那套归档 API 既看不见 tmpfs、在只读根下还会直接 400，已完全不参与（ADR-033）。

**为什么根文件系统也设成只读**：一次性容器虽然随用随弃，但可写层是 ADR-014 记录的复用风险  
源头；只读根把"能写哪里"收敛成一份 tmpfs 白名单，镜像本身也不可被容器内代码篡改。代价是  
每次搬运多一次 `docker exec`（毫秒~百毫秒级）、单文件走内存——样例与产物常见在几 MB 级，  
可接受；需要排查时可设 `SANDBOX_AGENT_READ_ONLY_ROOTFS=0` 退回可写层。

### 5.2.1 池配置

| 环境变量                                   | 默认  | 含义                            |
| -------------------------------------- | --- | ----------------------------- |
| `SANDBOX_AGENT_POOL_ENABLED`           | 1   | 0 = 回到"一会话一容器"的旧行为            |
| `SANDBOX_AGENT_POOL_SIZE`              | 12  | 总容器数上限，约等于同时可执行的轮次数           |
| `SANDBOX_AGENT_WORKERS`                | 1   | Web 进程数；>1 时每进程池 = `ceil(POOL_SIZE / WORKERS)`，总容量不放大（ADR-035） |
| `SANDBOX_AGENT_POOL_PREWARM`           | 2   | 启动预热几个容器（只建容器，内核在首次使用时起）      |
| `SANDBOX_AGENT_POOL_ACQUIRE_TIMEOUT_S` | 60  | 池满排队上限                        |
| `SANDBOX_AGENT_LEASE_IDLE_TTL_S`       | 600 | 空闲多久归还容器（变量丢失，文件重放）           |
| `SANDBOX_AGENT_POOL_REUSE_CONTAINERS`  | 0   | 0 = 归还即销毁（最强隔离）；1 = 复用但每次重启清理 |
| `SANDBOX_AGENT_POOL_REUSE_LIMIT`       | 50  | 仅复用模式：同一容器用多少次后换新             |

> `MEM_LIMIT` 是**每容器**上限：`POOL_SIZE × MEM_LIMIT` 只是理论上限，  
> 不是实际占用；`MEM_LIMIT` 默认 3g 是因为 tmpfs 页也算进这个额度。开发机可以把  
> `MEM_LIMIT` 降到 1g 并把 `POOL_SIZE` 调小（如 4），或用 `TMPFS_WORK_MB` 等单独收紧。
> 开 `--workers N` 时容器池按进程各建一份，**每进程**容量是 `ceil(POOL_SIZE / WORKERS)`，
> 预热容器总数是 `N × PREWARM`，内存预算要按进程数算（ADR-035）。

**为什么容器内是非 root 用户**：llm-sandbox 的 Docker 后端建容器时把用户硬编码为 `root`  
（`docker.py` 里 `"user": "root"`），但它随后 `container_config.update(runtime_configs)`，  
所以我们显式传 `"user": "sandbox"`（镜像里 `useradd` 的 uid 1000）就能覆盖，不必改上游源码。  
切到非 root 后 `cap_drop: ALL` 已经足够，不再需要 `DAC_OVERRIDE`（ADR-027）。两处配套改动缺一不可：  
上传文件的宿主暂存件统一放宽到 0644（[`_relax_permissions`](src/sandbox_agent/sandbox/runtime.py)），  
交互内核的 runner 脚本改由容器用户自己写（`CleanKernelSession._upload_runner_script`）——  
上游用宿主 0600 临时文件 + `put_archive`，非 root 读不到，会以 `Failed to start interactive runtime` 失败。


### 5.3 三种启动方式

```bash
# A. 智能体内部自动创建（推荐，日常就用这个）
uv run sandbox-agent

# B. compose：只构建镜像 / 起一个同规格调试容器
docker compose -f docker/compose.yaml --profile build run --rm runtime
docker compose -f docker/compose.yaml --profile debug run --rm shell

# C. 手工启动（排查隔离效果）
powershell -ExecutionPolicy Bypass -File .\scripts\sandbox_shell.ps1   # Windows
bash scripts/sandbox_shell.sh                                          # macOS / Linux / Git Bash
```

镜像内目录约定：

| 路径                      | 用途                   | 谁写           |
| ----------------------- | -------------------- | ------------ |
| `/sandbox/data`         | 用户上传的原始数据            | 系统拷贝，模型按只读使用 |
| `/sandbox/work`         | 中间文件、缓存              | 模型           |
| `/sandbox/out`          | 交付产物（图、导出表）          | 模型，系统回传      |
| `/sandbox/.interactive` | llm-sandbox 的命令/结果通道 | 运行时          |

### 5.4 与上游 `examples/agent_sdks/langchain_tool.py` 的对应关系

| 上游做法                                                                     | 本项目                                | 原因                                 |
| ------------------------------------------------------------------------ | ---------------------------------- | ---------------------------------- |
| `SandboxSession(lang="python", keep_template=True, runtime_configs=...)` | `InteractiveSandboxSession`，其余参数一致 | 多轮需要常驻内核；`keep_template` 同样避免重复拉镜像 |
| `@tool` + `create_agent` + `SandboxError` 捕获                             | 相同                                 | 版本一致（langchain 1.x）                |
| 每次工具调用新建容器                                                               | 会话级容器 + 自动重建                       | 上游是单次计算，本项目是连续分析                   |
| 异常只记宿主日志，返回 `sandbox error: environment unavailable`                     | 同样脱敏，但保留退出码与恢复提示                   | 用户需要知道"是超时还是容器挂了"                  |
| 未预置镜像依赖                                                                  | 自建镜像 + 预创建 `.sandbox-venv`         | 断网环境下 `pip install ipython` 必然失败   |
| `cap_drop: ALL` + `cap_add: DAC_OVERRIDE`                                | 只留 `cap_drop: ALL`，不再补 DAC_OVERRIDE（ADR-027） | 上游硬编码 root 才需要补权；我们覆盖 `user` 后不需要 |

### 5.5 会话历史库：PostgreSQL（可选，ADR-023）

默认仍是文件后端（`workspace/<id>/state.json` + `trace.jsonl`），CI 与无库环境都走它。
要换 PostgreSQL：

```bash
docker compose -f docker/compose.yaml --profile db up -d --wait
# 宿主机 5432 常被本机原生 PostgreSQL 占用，容器固定映射到 5433
echo 'SANDBOX_AGENT_PG_ENABLED=1' >> .env
echo 'SANDBOX_AGENT_PG_DSN=postgresql://sandbox:sandbox@127.0.0.1:5433/sandbox_agent' >> .env
sandbox-agent-web --port 8000      # 启动时自动建表（pg_setup_on_start）
```

| 存哪 | 存什么 | 谁写 |
| --- | --- | --- |
| `checkpoints` / `checkpoint_*` | 模型上下文（thread state） | `PostgresSaver.setup()` 建表，LangGraph 读 |
| `sessions` | 会话元信息（标题、轮次） | `manager.persist()` |
| `session_messages` | **全量**消息（回看用，不参与上下文） | 同上 |
| `uploads` | 上传登记（name/size/sha256） | 同上 |
| `trace_events` | 轨迹事件（`trace_backend=pg\|both` 时） | `PgTracer` |

要点：

- **上下文与全量历史分账**：模型只看到最近 `HISTORY_TURNS` 轮（thread 里被 `RemoveMessage` 裁掉），
  回看永远读全量。合并任何一侧都会出问题（回看变短 / token 爆掉）。
- **回看用展示版正文**：回答落盘时另存一份回填过 `[[名字]]` 的文本
  （`additional_kwargs.display_content`），实时与刷新看到的都是它；模型上下文里仍是原文（ADR-037）。
- **老会话首次提问才播种**：`workspace/` 的历史在第一次对话时灌进 thread，不做批量迁移。
- **删会话**会同时清 `sessions`（级联子表）与 checkpointer 的 thread；产物目录随后删。
- 一次性回填：

  ```bash
  python -m sandbox_agent.server.history.backfill --workspace workspace --dry-run
  python -m sandbox_agent.server.history.backfill --workspace workspace --apply
  ```

  `--dry-run` 只打印条数；`--apply` 幂等（已存在的会话跳过）；`--force` 先删后导。
  **不删 `state.json`**，留一版回滚介质。老会话的 `sha256` 只有 16 位前缀，
  判重/回收一律用 `left(sha256, 16)`。

- 跑 `-m pg` 用例时**库名必须含 `test`**（fixture 会 `DELETE FROM sessions`）：

  ```bash
  docker exec docker-db-1 psql -U sandbox -d postgres -c "CREATE DATABASE sandbox_agent_test;"
  SANDBOX_AGENT_TEST_PG_DSN=postgresql://sandbox:sandbox@127.0.0.1:5433/sandbox_agent_test \
    uv run pytest -q -m pg
  ```

- 日常维护脚本（默认都是干跑，加 `--delete` 才动手）：

  ```bash
  python scripts/gc_data.py --days 7            # data/<owner_key>/ 里 7 天无人引用的副本（兼容旧平铺）
  python scripts/prune_orphan_checkpoints.py    # sessions 里已没有的 checkpoint thread
  uv run sandbox-agent-web --migrate-owners     # 预演把旧 workspace/<sid> 搬进用户桶（--yes 真搬）
  ```

---

## 6. 安全模型：四层防线

| 层     | 机制                                                        | 挡住什么                      | 局限                             |
| ----- | --------------------------------------------------------- | ------------------------- | ------------------------------ |
| 1 意图  | `policy.py` AST 审查                                        | 联网导入、子进程、越界删除、敏感路径、动态执行告警 | **advisory**：只拒绝明显危险，不防精心构造的绕过 |
| 2 运行时 | 断网 + 丢 cap + 容器内非 root 用户（uid 1000）+ 只读根 + 资源上限 + 无宿主挂载 + no-new-privileges + Docker 默认 seccomp profile 与 masked/readonly paths（ADR-036） | 数据外传、提权、宿主机文件访问、资源耗尽      | 容器逃逸类 0day 无法防                 |
| 3 供应链 | 镜像构建期冻结依赖 + 运行期 `PIP_NO_INDEX=1` + 无网络                    | 运行时装包、拉二阶段载荷              | 镜像本身需可信构建                      |
| 4 人工  | 产物落盘路径 + JSONL 轨迹（含代码正文与 stdout 尾部，可回放整轮）+ 敏感操作拒绝说明          | 事后追责、复现、回归                | 需要人看                           |

**残余风险（明确承认）**：

| 风险                     | 现状                     | 缓解建议                                                               |
| ---------------------- | ---------------------- | ------------------------------------------------------------------ |
| 容器内多租户共享 uid 1000 与可写层 | 一次性容器 + 每次租借重启清目录；非 root 已落地 | 复用模式（`POOL_REUSE_CONTAINERS=1`）下无法证明残留干净；高合规场景换 rootless Podman 或 k8s + `runAsNonRoot` |
| seccomp/AppArmor 未显式收紧 | 沿用 Docker 默认 seccomp（`profile=builtin`，容器内 `Seccomp: 2`）+ 默认 masked/readonly paths（ADR-036） | AppArmor 在 Docker Desktop 的 VM 未启用，k8s/原生 Linux 用 `RuntimeDefault`；默认 profile 仍开放部分 syscall，靠 cap 全丢 + 非 root + 只读根叠加 |
| 数据内容注入（表格里藏指令）         | 无法根除                   | 断网 + 产物需人工确认；敏感数据先脱敏再上传                                            |
| 产物携带敏感信息               | 自动回传不过滤                | 回传目录与告警接入 DLP；必要时关闭自动回传                                            |
| 内核/运行时 0day            | 无法防                    | 及时升级 Docker Engine；高风险场景加 gVisor/Kata                              |
| 模型编造数字                 | 提示词要求"每个数字必须来自 stdout"；`verify.py` 探针把答案数字与工具输出（含历史）比对，标出找不到出处的 | **只产出线索，不产出判决**：13 个人工编造样本 100% 检出，但真实回答里约 15% 的心算也会被标（`2.2 倍`、`61.9%` 这类）；因此不拦截、不重试，见 ADR-018 |

**多租户数据隔离**：默认 `POOL_REUSE_CONTAINERS=0`，**租约结束即销毁容器**，  
下一个会话从镜像重新起容器，可写层的任何位置（`/tmp`、`site-packages`、venv、  
`/etc`…）都不可能把上一个用户的数据带过去。若为了省 0.5s 开启复用模式，  
运行时会重启容器并清空 `/sandbox/{data,work,out,state}`、`.cache`、`/root`、  
`/home/sandbox`，但**可写层深处的残留无法逐次证明清白**，多用户场景不要开。

宿主机侧：上传件落在 `data/<owner_key>/`（按文件名 + 哈希去重，owner_key 由用户名
加哈希派生），会话目录在 `workspace/<owner_key>/<sid>/`，因此登录开启时两个用户的
宿主文件、目录名互不可见（§7.1 / ADR-032）。登录关闭时统一落在 `local/`。
API 不提供任何"读原件"入口，能读到的只有本会话 `artifacts/` 下的产物。

旧版本留下的平铺目录（`workspace/<sid>`、`data/<name>`）**仍然可读**：查会话目录时会
先找用户桶再退回平铺，恢复上传清单时也会兜底读旧的 `data/<name>`。要彻底切到新布局，
跑 `sandbox-agent-web --migrate-owners`（默认预演，`--yes` 真搬；`data/` 里可能被多人
共享的旧副本不搬，见 §12）。

**HTTP 层可选登录**（`SANDBOX_AGENT_AUTH_ENABLED=1`，§13.5 / ADR-024）：`/api/*` 全部要求  
有效 cookie，会话按 `owner` 过滤，访问别人的会话返回 404；关闭时行为与加登录之前一致。

---

## 7. 异常处理与结果回显

| 退出码   | 场景                  | 自动动作             | 回显给模型的内容                            |
| ----- | ------------------- | ---------------- | ----------------------------------- |
| `0`   | 成功                  | 同步产物             | stdout / stderr / 产物路径              |
| `1`   | 代码异常（traceback）     | 无（保留内核状态）        | stderr 尾部 + "读 traceback 再改，不要原样重试" |
| `124` | 超过 `cell_timeout_s` | 中断（`kill -INT`）+ 收割 runner 后代进程；探活 3s 仍无响应才硬复位内核 | 超时提示（区分"已收割残留子进程"与"已强制重启内核"）+ 采样/聚合建议 |
| `125` | 容器失联 / Docker 异常    | 自动重建 + 重放上传文件    | "变量已丢失，请重新读文件"                      |
| `126` | 被静态策略拦截             | 不执行              | 命中规则 + 改写建议                         |

超时走三段式（ADR-031）：先给 runner 发 `kill -INT`（并已在上传的 runner 正文里恢复 SIGINT 默认处理，否则后台作业继承 `SIG_IGN` 会吞掉信号），再扫 `/proc` 收割它派生的子进程；只有解释器被 C 层代码长时间占住、3 秒探活仍无响应时，才 `reset_kernel()` 硬复位内核——这也是唯一会丢变量的超时路径，文件与产物不受影响。

回显格式（真实输出）：

```
[执行 #3] 成功 · 412 ms · exit=0
── stdout ──
区域
华东    1289340.0
华南     903210.0
...
── 产物（已回传到本机）──
- monthly_revenue.png · 38.4 KB → D:\MySpace\sandbox-agent\workspace\20261021-101500-a1b2\artifacts\monthly_revenue.png
```

设计要点：

- **去 ANSI**：IPython 的彩色 traceback 会污染上下文，进入模型前统一清洗。
- **截断策略分方向**：stdout 留头部（结果表格），stderr 留尾部（异常类型和最后一行）。
- **空输出有提示**：成功但没 print 时，明确告诉模型"不打印就等于没算"。
- **产物逐条列出**：给出本机绝对路径，方便用户直接打开。
- **模型输出被截断也算异常**：思考型模型的 reasoning token 计入 `max_tokens`。**根因是思考档位**：
  网关默认 `reasoning_effort=xhigh`，遇到"字段编码与文本对不上"这类语义矛盾会在思考链里反复验证，
  把整个预算耗光（实测 4096/4096 全是 reasoning、正文 0 字），网关再把未写完的工具调用整个丢弃，
  框架就按"没有工具调用"正常收轮。**修法是把档位降到 `medium`**（`REASONING_EFFORT`，思考仍然开），
  常规问题无差别；`continue_if_truncated` 只作罕见兜底（`finish_reason=length` → 续写，
  最后一次改「收尾」提示）。轨迹 `turn.llm_calls` 逐次记录 `finish_reason` 与用量（ADR-019）。

---

## 8. 多轮交互

| 机制      | 做法                           | 为什么                                                     |
| ------- | ---------------------------- | ------------------------------------------------------- |
| 变量保留    | 会话粘住一个容器（租约内），IPython 内核常驻   | 追问"只看华南"时不必重读文件；租约被回收后自动重放文件并提示变量已丢                     |
| 历史裁剪    | 按"轮"裁剪（`history_turns`，默认 8） | 直接截断消息会拆散 `tool_calls` 与 `ToolMessage`，OpenAI 兼容接口会 400 |
| 状态丢失显式化 | 租约换代后提示"变量已丢失、文件已重放"         | 最隐蔽的错误是模型基于不存在的变量继续推理                                   |
| 附件清单    | 每轮用户消息前附"已上传文件"              | 模型不必猜文件名，少一次往返                                          |

CLI 命令：`/upload` `/files` `/stats` `/trace` `/clear` `/restart` `/help` `/exit`。

---

## 9. 验证

```bash
uv run pytest -q -m "not sandbox"   # 152 个单测，约 6s
uv run pytest -q -m sandbox         # 10 个真实容器 e2e，约 33s
uv run ruff check src tests scripts
```

e2e 用**脚本模型**（`tests/scripted_model.py`）替代真实 LLM，确定性验证：

1. 上传 → 校验字节数 → 容器内可见；
2. `list_data_files` / `inspect_data_file` 能读出工作表与列；
3. 第一次执行算出区域排名；
4. 第二次执行**不重读文件**，直接用上一轮的 `df` 画图（验证内核状态）；
5. 图表回传到 `workspace/<sid>/artifacts/`；
6. 最终回答被正确提取，轨迹里留下 `exec` 与产物记录。

> 为什么用脚本模型：真实模型输出不稳定、要花钱、可能额度不足。脚本模型把"模型能力"和  
> "harness 正确性"分开测——前者靠评估集，后者必须确定性。

**真实模型实测**（本机 vLLM + `qwen3.8-27b-nvfp4`，OpenAI 兼容接口）：

| 场景                 | 结果                                           |
| ------------------ | -------------------------------------------- |
| 单轮：区域排名 + 柱状图 + 口径 | 3 次执行、16.3s；数字与源数据逐项一致（`销售额` 与 `销量×单价` 差异 0） |
| 多轮：先算全年，再"只看华南画图"  | 第二轮 1 次执行，直接复用上轮 `df`，没有重读文件                 |
| 产物回显               | 图表 30.8 KB，回显本机绝对路径                          |
| 数据质量               | 模型主动核对 `销售额 = 销量×单价`，并报告「渠道」缺失 6 条且说明不影响结论   |

---

## 10. 故障排查

| 症状                                                                                | 原因                                                                                            | 处理                                                                                                                                                 |
| --------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `The command 'docker' could not be found in this WSL 2 distro`                    | PowerShell 里的 `bash` 指向 WSL，而 Docker Desktop 的 Hyper-V 后端不会把 docker CLI 注入 WSL 发行版（WSL1 更不支持） | 改用 `powershell -ExecutionPolicy Bypass -File .\scripts\build_image.ps1`；或显式用 Git Bash：`"C:\Program Files\Git\bin\bash.exe" scripts/build_image.sh` |
| `wsl: 不支持镜像网络模式…正在回退到 NAT`                                                        | WSL 自身提示：`.wslconfig` 里配了 `networkingMode=mirrored`，Windows 10 19045 不支持                      | 与本项目无关，可忽略；想消除就删掉 `.wslconfig` 里该项                                                                                                                 |
| `Error while fetching server API version: (5, 'CreateFile', '拒绝访问')`              | docker-py 不读 CLI context，默认管道不存在                                                              | 代码已自动探测 `dockerDesktopLinuxEngine`；仍失败见下一行                                                                                                         |
| 同一错误，且 Python 装在 D 盘                                                              | 安全客户端限制 D 盘可执行文件访问 Docker 命名管道                                                                | 跑 `scripts/setup_env.ps1`（C 盘建 venv + `.venv` 目录联接）；或 `uv run --active`                                                                            |
| `warning: VIRTUAL_ENV ... does not match the project environment path .venv`      | `uv run` 没被授权使用当前激活的 C 盘环境，会改用 D 盘 `.venv`                                                    | 同上；或加 `--active`；或设 `UV_PROJECT_ENVIRONMENT`                                                                                                       |
| `docker build` 拉不到 `python:3.13-slim`                                             | Docker Hub 不可达                                                                                | 先从镜像站拉取再打标签，或配 registry mirror                                                                                                                     |
| `Failed to install interactive dependencies`                                      | 镜像里没有 llm-sandbox 期望的 `.sandbox-venv`                                                         | 用本项目 Dockerfile 重建（已预创建 `--system-site-packages` 的 venv）                                                                                           |
| `Failed to start interactive runtime`                                             | 容器用户写不进 `/sandbox/.interactive`（M1 之后容器内是非 root）                                       | 确认 `runtime_configs` 仍是 `user: sandbox`、镜像里 `/sandbox` 归 uid 1000；见 ADR-027 |
| `uv sync` 报 `failed to remove ... sandbox-agent.exe`（os error 32）                 | 另一个终端里的 `sandbox-agent` 正在运行，占用入口脚本                                                           | 关闭那个会话后重试；急着跑可加 `uv run --no-sync ...`                                                                                                             |
| 容器数量莫名变多                                                                          | 服务被强杀，没走优雅关闭                                                                                  | 先 `sandbox-agent-web --cleanup`（预演，只列不删），确认后加 `--yes`；只回收死实例的容器（ADR-029） |
| 执行报"内核在中断后仍无响应，已强制重启内核" | 代码在 C 层长时间不让出解释器（如灾难性回溯），SIGINT 送不进去 | 变量已丢，让模型改写后重跑（避免指数回溯/超长 C 调用）；文件与产物不受影响（ADR-031） |
| `pip install` 失败 / 想加库                                                            | 镜像设置了 `PIP_NO_INDEX=1`                                                                        | 改 Dockerfile 重建；不要在运行期装包                                                                                                                           |
| `402 insufficient balance`                                                        | 模型账户余额不足                                                                                      | 换 key 或换网关                                                                                                                                         |
| 图表被拒：`series[0].data：单系列最多 500 点`                                                 | spec 超限                                                                                       | 按 `run_python` 回显里的建议先聚合，或改用 matplotlib 出 PNG                                                                                                      |
| 前端图表空白 / 一直"加载图表…"                                                                | `.chart.json` 拉取或解析失败                                                                         | 打开浏览器 Network 看该 URL 是否 200；点卡片右下"JSON"下载核对                                                                                                        |
| `npm run build` 报 esbuild `Access is denied`                                      | 安全客户端占用系统临时目录                                                                                 | `TEMP=<项目>/web/.build-tmp TMP=<同上> npm run build`                                                                                                  |
| 开 `CH_ENABLED=1` 后模型说"没有 ch_ 工具"                                                  | 配置未生效                                                                                         | 确认 `.env` 里没有把该行注释掉；重启服务                                                                                                                           |
| 查库报 `code 62` 语法错                                                                 | 常见于中文别名没加反引号                                                                                  | 提示模型用 ``AS `销售额` `` 或改成英文别名                                                                                                                        |
| 导出报"预估 N 行超上限"                                                                    | 结果太大                                                                                          | 加 WHERE 收窄时间范围，或先 GROUP BY 聚合                                                                                                                      |
| `400 ... maximum context length is 262144 ... you requested 262144 output tokens` | 把 `SANDBOX_AGENT_MAX_TOKENS` 当成了上下文长度，输出预算占满上下文，输入预算变 0                                       | 调回 `4096`（单次回复上限，不是上下文长度）；启动时已对 >32768 的值直接拒绝                                                                                                      |
| 容器启动慢于 30s                                                                        | 首次拉镜像                                                                                         | `keep_template=True` 已避免；确认镜像已本地构建                                                                                                                 |

---

## 11. 扩展点

| 想做的事                | 改哪里                                      | 备注                                           |
| ------------------- | ---------------------------------------- | -------------------------------------------- |
| 换 Podman / k8s      | `runtime._start_unlocked` 的 `backend=`   | k8s 需要 `pod_manifest`，且不支持 `runtime_configs` |
| 加工具（SQL、受限 HTTP 查询） | `tools/` 新建 `@tool`，在 `build_tools` 注册   | 工具描述按"何时用/何时不用/环境事实/约定"写                     |
| 加技能（固定口径的方法论）       | `skills/<name>/SKILL.md`（可带 `scripts/`）  | 放进目录即生效，不用改代码；见 §11.1                        |
| 服务化                 | 复用 `Session` + `run_turn`，一对话一 `Session` | 需加容器池（llm-sandbox 有 `PoolConfig`）            |
| 换模型                 | `.env` 的 `SANDBOX_AGENT_MODEL`           | 任何 OpenAI 兼容网关均可                             |
| 出图交互                | `matplotlib` 已装，写 `/sandbox/out` 即回传     | 不要在容器里起 GUI                                  |

### 11.1 新增一个技能

技能是**数据**：目录里放好就生效，不用改 Python。落在 `skills/<name>/`，目录名必须等于
`SKILL.md` 里的 `name`：

```
skills/access-latency-report/
├── SKILL.md          # frontmatter: name / description（必填） / metadata.keywords（用于关键词命中）
├── references/       # 可选：口径、字段表、图例说明，模型按需 read_file
└── scripts/          # 可选：容器内执行的脚本，必须在文件末尾暴露 main()

skills/ai-to-echarts/
├── SKILL.md          # 图表契约、选型规则、宿主差异
├── references/       # 数据契约、排版、模板、自检、反模式
├── examples/         # 可直接复制的请求 JSON
└── scripts/chart.py  # 确定性编译器：请求 → .chart.json（纯 stdlib）
```

运行时有四条约定：

1. 系统提示只注入 `name + description`；模型匹配后才用 `read_file('/skills/<name>/SKILL.md', limit=1000)`
   读全文（`SkillsMiddleware` 的渐进披露，来自 deepagents）。
   **描述只写"做什么 + 什么时候用"（≤240 字）**：判定细则、反例清单、口径都写正文——
   描述是每轮都进系统提示的路由信息，写长了会诱导模型逐条比对（实测 338 字的严格触发规则让模型
   在思考里把同一口令重复引用 12 次，直到烧光输出预算）。
2. 用户问题命中 `metadata.keywords` 时会**强制 pin** 一次正文（`runner.skills_to_pin`），
   保证小模型也不会跳过；pin 注入的消息不写回历史，每个技能每会话只 pin 一次。
   **关键词要写"口令级"的完整短语**（`access-latency-report` 只登记「接入时延分析」）：
   宽词（如「接入时延」「时延分析」）会让技能在无关提问上被误 pin，
   `tests/test_skills.py::test_latency_skill_needs_trigger_phrase` 守着这条。
3. `scripts/` 与 `references/` 在 attach 时拷到容器 `/sandbox/skills/<name>/`，换租会重放；
   被改过则按 `(size, mtime)` 覆盖回宿主版本。**`SKILL.md` 不进容器**。
   执行任一技能脚本前会同步**全部**技能，因此技能之间可以互相调用
   （`access-latency-report --emit spec` → `ai-to-echarts/scripts/chart.py`）。
4. 脚本用 `runpy.run_path(..., run_name='skill_main')` 执行并显式调用 `main()`，
   所以 `if __name__ == "__main__":` 不会触发——入口必须是可调用的函数。

加了技能后跑一次 `/api/health/detail` 之外的自检：`uv run pytest tests/test_skills.py -q`
（会校验 name 与目录名一致、description 非空）。改完技能要重启会话才能刷新系统提示里的索引。

### 11.2 把技能挂给 WorkBuddy（本机开发用）

`skills/` 是**产品运行时**的技能目录；`.workbuddy/skills/` 是 **WorkBuddy 这个 IDE Agent** 的技能目录。
同一份内容要出现在两处，用同步脚本保持一致：

```bash
python scripts/sync_workbuddy_skill.py            # 同步全部技能
python scripts/sync_workbuddy_skill.py --check    # 只报告差异（返回码 1 = 有差异）
```

挂好之后**重启会话**，技能列表里会出现 `access-latency-report` 与 `ai-to-echarts`。

> **为什么不用目录联接（junction / symlink）**：实测 Node 的
> `fs.readdirSync(dir, {withFileTypes: true})` 对 junction 返回
> `isSymbolicLink: true, isDirectory: false`。如果扫描器按 `isDirectory()` 过滤，
> 联接会被静默跳过——技能看起来"装了但不生效"。所以必须是真实目录，配一个同步闸门。

`.workbuddy/` 已在 `.gitignore` 里，副本不进版本库；团队克隆仓库后各自跑一次同步即可。
改了 `skills/` 里的东西，记得重跑同步（`--check` 可以放进提交前检查）。

两个环境跑法不同，`SKILL.md` 里已经写成 A/B 两路：

| 环境 | 执行方式 | 依赖 |
| --- | --- | --- |
| sandbox-agent 产品 | `run_skill_script`（容器内，`/sandbox/*`） | 镜像已内置 pandas |
| WorkBuddy / 其他 Agent | shell 跑 `latency_report.py` | 用项目 `.venv`；JSON 输入连 pandas 都不需要 |

验证：在 WorkBuddy 里让它跑一次

```bash
.venv/Scripts/python.exe .workbuddy/skills/access-latency-report/scripts/latency_report.py \
  --input data/ntn1.json --emit offline --out latency_report.html
```

输出 `SUMMARY {"attempt": 200, ...}` 即说明链路通。

---

## 12. 已知限制

- **多 worker 部署**：`--workers N`（或 `SANDBOX_AGENT_WORKERS`）时每进程按 `ceil(POOL_SIZE / WORKERS)` 建池，总容量不随进程数放大；每个 worker 各自登记实例心跳、各自对账，`--cleanup` 能识别同机所有 worker 的活实例（ADR-035）。仍是进程内状态的部分：登录退避与每用户会话/轮次配额各限各的，横向扩展需要网关限速与会话粘性；`uvicorn --reload` 与多 worker 不兼容，Windows 硬杀进程会留下心跳文件（90s 后按过期回收）。
- **登录默认关闭**：`SANDBOX_AGENT_AUTH_ENABLED=1` 才有账号体系与会话隔离（ADR-024）；关闭时 `/api/sessions/{id}/...` 只校验 id 是否存在，session_id 可枚举，上线前必须加登录与归属校验。开启后有按“用户名 + 客户端 IP”的失败退避与每账号会话/轮次配额，但都是**进程内**计数：多副本各限各的，公网部署仍建议在反代层做全局限速；令牌不支持单次吊销（ADR-024/ADR-029）。
- **宿主目录按用户分桶（ADR-032）**：新上传进 `data/<owner_key>/`、新会话进 `workspace/<owner_key>/<sid>/`；旧平铺目录仍可读，用 `sandbox-agent-web --migrate-owners` 迁移（`data/` 里可能被多个用户共享的旧副本故意不搬，避免搬到某个人的桶里让别人读不到）。同机其他进程仍可读宿主磁盘，高合规场景应上对象存储 + 签名 URL。
- **容器副本是临时的**：租约到期、watchdog 回收或外部删除后，容器里的文件会消失；下次使用会自动重租并从宿主 `data/` 重放已上传文件。若宿主副本也被清理，输入框会标记"已丢失"并提示重新上传（ADR-025）。
- **容器可写层**：默认一次性容器规避了这一点；若开启 `POOL_REUSE_CONTAINERS=1`，`/tmp` 与 venv 等位置只能靠重启 + 清理，无法证明绝对干净。
- **历史裁剪不摘要**：超长对话直接丢早期轮次，不做 LLM 摘要（沙箱状态还在，可重算）。
- **静态审查是 advisory**：只做"明显危险"的早期拒绝，安全边界仍在容器。
- **未做 PII 脱敏**：只靠提示词约束"不输出明细"，没有强制过滤。
- **Windows 路径限制**：见 §10，本机需要把 venv 放在 C 盘。
- **不承诺 100% 正确**：分析结论的可靠性取决于数据质量与模型能力，请用轨迹复核关键数字。

---

## 13. Web 界面（Vue 3 + TypeScript）

```bash
uv run sandbox-agent-web            # 生产：FastAPI 同时托管 API 与 web/dist
cd web && npm run dev               # 开发：Vite 5173，/api 代理到 8000

# 进程被强杀（而非 Ctrl+C）时，沙箱容器会残留；先预演再删
uv run sandbox-agent-web --cleanup        # 只打印会删哪些（按实例心跳判定，不动别的实例）
uv run sandbox-agent-web --cleanup --yes  # 真正回收死实例残留
uv run sandbox-agent-web --workers 2      # 多进程（每进程池容量均分，ADR-035）
```

### 13.1 功能与实现

| 功能    | 实现                                                                                  |
| ----- | ----------------------------------------------------------------------------------- |
| 会话    | `POST /api/sessions` 只登记（不建容器）；首次提问/上传时向池租容器。池满排队 60s，超时给明确错误                       |
| 会话列表  | 每次提问后把标题、轮次、文件清单与历史写进 `workspace/<id>/state.json`；左侧栏按时间倒序列出，打开页面默认回到最近一次（ADR-022） |
| 上传    | 入口在输入框内（回形针 / 拖拽）：multipart 流式落盘 + 50 MB 上限 + 扩展名白名单，再拷进 `/sandbox/data` 并校验字节数；文件以 chip 展示，可单个移除 |
| 多轮对话  | `POST /messages` 返回 SSE：`token`/`reasoning` 逐字流 → `tool_start` → `tool_end` → `artifact` → `message` → `done` |
| 思考过程  | 网关的 `delta.reasoning`（非标准字段）由模型子类提到 `additional_kwargs`，SSE 单发 `reasoning` 事件；前端按到达位置分段，思考块跟着对应执行步骤走，每块默认收起（ADR-020） |
| 执行轨迹  | 工具调用实时推给前端；`run_python` 连同**将要执行的代码**一起下发，等宽字体 + 轻量语法高亮，超过 12 行可展开                  |
| 流式输出  | `streaming=True`：答案逐 token 追加；工具参数以"生成代码"块边生成边显示（实测首个代码片段比首个答案 token 早 2.7s）        |
| 产物    | `GET /artifacts/{name}` 直接服务本机文件，前端内联预览图片 + 下载                                      |
| 关闭标签页 | 只断开 SSE：会话与历史留在磁盘上，容器租约交给池的空闲回收                                          |
| 登录    | 可选（`AUTH_ENABLED=1`）：pbkdf2 加盐密码 + HMAC 签名 cookie，自助注册；会话按 `owner` 隔离，访问别人的会话 404（ADR-024）；每账号会话/同时轮次有配额（默认 8 / 2），登录失败 5 次后 429 + `Retry-After`（ADR-029） |

接口一览：

| 方法     | 路径                                    | 说明              |
| ------ | ------------------------------------- | --------------- |
| GET    | `/api/health`                         | 存活探针：只回 `{"status":"ok"}`（免登录） |
| GET    | `/api/health/detail`                  | 模型、密钥、会话/池/轮次指标 + 累计计数器（登录开启时需 cookie） |
| GET    | `/api/metrics`                        | Prometheus 文本格式指标（登录开启时需 cookie，ADR-030） |
| POST   | `/api/auth/register`                  | 注册（`auth_allow_registration=1` 时开放） |
| POST   | `/api/auth/login`                     | 登录：`Set-Cookie`（HttpOnly + SameSite=Lax） |
| POST   | `/api/auth/logout`                    | 登出（幂等）             |
| GET    | `/api/auth/me`                        | 登录状态：前端据此渲染登录页或主界面 |
| POST   | `/api/sessions`                       | 新建会话（启动容器，约 2s） |
| GET    | `/api/sessions`                       | 会话列表（落盘 + 内存，按最近活动倒序） |
| POST   | `/api/sessions/{id}/open`             | 打开历史会话：恢复上下文与文件清单 |
| GET    | `/api/sessions/{id}/transcript`       | 落盘历史的回看视图（问答 + 工具步骤） |
| DELETE | `/api/sessions/{id}`                  | 删除会话：归还容器并删目录     |
| GET    | `/api/sessions/{id}/files`            | 已上传文件 + 产物清单    |
| POST   | `/api/sessions/{id}/files`            | 上传文件            |
| DELETE | `/api/sessions/{id}/files/{name}`     | 从会话移除文件（不删宿主副本，ADR-021） |
| POST   | `/api/sessions/{id}/messages`         | 提问（SSE 流）       |
| GET    | `/api/sessions/{id}/artifacts/{name}` | 下载/预览产物         |

可观测性：`/api/metrics` 输出 Prometheus 文本格式（手写，不引第三方库，ADR-030/ADR-031）。池的累计量
包括 `sandbox_pool_acquire_total`、`sandbox_pool_acquire_timeout_total`、
`sandbox_pool_reaped_total`、`sandbox_pool_destroy_failed_total`；销毁失败还会进进程内重试队列
（看门狗/对账周期重试，`sandbox_pool_destroy_retry_pending` 可观测）。幽灵容器对账有
`sandbox_reconcile_rounds_total`、`sandbox_ghosts_reclaimed_total{kind="dead_instance"|"unlabeled"}`、
`sandbox_reconcile_failed_total`、`sandbox_reconcile_last_removed`，每轮对账同时写一条
「启动/周期对账审计：…（累计回收 死实例 N / 无标签 N，失败 N）」日志。计数是进程内的，重启清零；
`/api/metrics` 与 `/api/health/detail` 同级暴露，**公网部署要由反代限制访问**。

审计事件（ADR-034）：除会话目录里的 `trace.jsonl` 外，服务日志还有一行一条的 JSON 审计记录，
`audit` 字段取 `session.created|session.opened|session.destroyed|executed|file_read|reconciled`，
带 `session_id`/`owner`/执行状态/耗时/产物名/回收计数。它走独立 logger `sandbox_agent.audit`，
`grep '"audit":' <logfile>` 就能抽出来；审计只记动作与计量，代码正文与 stdout 仍在 trace 里，
两套日志不重复放大。执行结果在工具回显头与 trace `exec` 事件里统一带
`status`（`success|error|timeout|resource_limit`）与 `duration_s`，产物带 `size` 与
`sha256` 前 16 位摘要，评估脚本不必再解析中文状态词。

### 13.2 为什么这样设计

- **SSE 而不是 WebSocket**：这里只有服务端单向推送，SSE 走普通 HTTP、穿透代理、断线可重连，运维成本最低。
- **代码随 `tool_start` 一起下发**：模型写的代码是审计对象，用户要能看见"到底跑了什么"。LangChain 在执行前  
  就已拿到完整参数，所以不存在"边生成边执行"，前端拿到即渲染，用"运行中/成功/失败"三态标注。
- **事件带 `run_id`**：模型会并行发起多个工具调用（如同时列文件与看结构），按 `run_id` 匹配才不会串位。
- **流式用"整段前缀"而不是增量**：工具参数在生成时是不完整 JSON（`{"code": "import pandas`），  
  服务端每次把 `code` 字段解码出的**当前完整内容**发下去，前端幂等覆盖。增量拼接一旦丢包或乱序就永久错位，  
  而这种"前缀重发"最多浪费几 KB 流量。
- **最终消息兜底**：流式内容可能与权威结果有细微差异（旁白、截断），`message` 事件到达时整体覆盖；  
  工具调用开始时会清空正文，避免"我先看看数据"这类过程旁白在收尾时突然消失。
- **POST + fetch 流而不是 EventSource**：提问要带 JSON body，EventSource 只支持 GET；前端用 `ReadableStream` 手写 30 行解析。
- **15 秒心跳**：模型思考可能超过 60s，中间没有事件时发 `: ping` 注释帧，避免代理掐断连接。
- **同会话一把锁**：重复提交直接 409，而不是排队——排队会让用户以为卡死。
- **前端不做乐观渲染**：回答完全来自服务端事件，避免"界面显示了但后端失败了"的假象。

### 13.3 前端结构

```
web/src/
├── App.vue              # 布局、会话状态、SSE 事件归并、滚动跟随；上传入口与文件 chip 在输入框内
├── api.ts               # 类型化请求 + SSE 解析 + 带状态码的 ApiError（401 切回登录页）
├── types.ts             # 与后端事件一一对应的类型
├── components/
│   ├── Sidebar.vue      # 品牌、新建会话、会话列表（切换 / 行内二次确认删除）、当前用户与退出
│   ├── LoginView.vue    # 登录/注册卡片（没有路由库，App.vue 顶层 v-if 切换）
│   ├── ChatMessage.vue  # Markdown、工具时间线、错误提示
│   └── ArtifactCard.vue # 图表预览与下载
└── styles.css           # 设计变量与组件样式（无 UI 框架依赖）
```

上传与文件清单跟着「这次提问」走，所以放在输入框里（回形针按钮 + 整框拖入 + chip 上的 × 移除），
侧栏留给会话历史。打开页面时默认回到最近一次会话，点列表项切换、点 × 行内确认删除。


零 UI 框架依赖，运行时只有 `vue` + `marked` + `dompurify`（打包后 gzip 约 57 KB）。

### 13.4 启动与日志

| 命令                                                                | 行为                                           |
| ----------------------------------------------------------------- | -------------------------------------------- |
| `.\scripts\start_agent.ps1`                                       | 一键启动：端口 8000，控制台实时日志 + `workspace/agent.log` |
| `.\scripts\start_agent.ps1 -Port 8011 -LogLevel debug -AccessLog` | 换端口、看调试日志、连 HTTP 请求也打印                       |
| `.\scripts\start_agent.ps1 -NoLogFile`                            | 只输出到控制台                                      |
| `uv run sandbox-agent-web`                                        | 等价的手工命令（默认也写日志文件）                            |

日志长这样（一行一件事，不含模型 token，不会刷屏）：

```
16:52:32 INFO  server.app    | Agent 服务启动 → http://127.0.0.1:8000
16:52:32 INFO  server.app    | 模型 openai:qwen3.8-27b-nvfp4 @ http://172.16.23.100:8000/v1
16:52:50 INFO  sandbox.runtime | 沙箱会话已启动（sandbox-agent-runtime:py313，1707 ms）
16:52:52 INFO  server.manager | 会话 20261021-165248-a69d 已就绪（容器启动 3.1s，当前 1/3）
16:53:10 INFO  server.app    | 会话 20261021-165248-a69d 收到提问：各区域销售额排名
16:53:12 INFO  server.app    | 调用工具 run_python · 按区域汇总并出图
16:53:13 INFO  sandbox.runtime | 执行 #1 成功 · 812 ms · 421 字符 · 产物 1
16:53:14 INFO  server.app    | 图表已就绪 region_trend.chart.json（12.4 KB）
16:53:20 INFO  server.app    | 本轮完成 · 1 次执行 · 9.8s · 回答 486 字
```

- 文件按 **5 MB × 3 份**轮转，长期挂着不会写满磁盘；`--log-file ""` 可关闭。
- 另开一个窗口跟踪：`Get-Content workspace\agent.log -Wait`（等价 `tail -f`）。
- `--log-level debug` 会把 LangChain 内部日志也放出来排查模型问题；默认把 httpx/docker/langchain 的 INFO 压到 WARNING。

### 13.5 登录与多用户（ADR-024）

默认关闭；打开后 `/api/*` 全部需要登录，会话、上传文件与产物按用户隔离：

```bash
echo 'SANDBOX_AGENT_AUTH_ENABLED=1' >> .env
# 可选：固定签名密钥；不配则自动生成并写入 workspace/.auth_secret（重启不掉登录态）
# echo 'SANDBOX_AGENT_AUTH_SECRET=...' >> .env
uv run sandbox-agent-web
```

- **首次使用**：登录页切到「注册」，注册成功直接登录；`auth_allow_registration=0` 可关闭注册。
- **账号存储**：`pg_enabled=1` 存 PG `users` 表，否则 `workspace/.users.json`。
  密码是加盐 pbkdf2（20 万次），不存明文。
- **隔离口径**：会话列表只返回自己的 + 无主老会话（启用登录前创建的）；直接访问别人的
  session_id 一律 404；宿主目录按 `owner_key` 分桶（旧平铺目录仍可读，见 §12）。
- **登录态**：HttpOnly + SameSite=Lax cookie，默认 7 天（`auth_token_ttl_hours`）；
  HTTPS 反代下开 `auth_cookie_secure=1`。无状态令牌无法单独吊销，换 secret 等于全员下线。
- **公网部署**：务必关闭注册或加网络白名单——本服务会执行模型写的代码，开放注册等于开放算力。
  另需在反代层补登录限速（应用内没有）。

---

## 14. 交互图表（ECharts）

常规图表不再出 PNG：模型把**聚合后的数据**写成技能请求，`ai-to-echarts` 编译成受限 spec，
宿主校验后补全为 ECharts option，前端渲染成可交互图。

### 14.1 链路

```
沙箱 /sandbox/work/x.chart.request.json（已算好的 categories/time + series）
  → run_skill_script ai-to-echarts/chart.py：契约校验 + 选型 + 排版决策
  → /sandbox/out/x.chart.json（受限 spec）
  → _sync_artifacts 校验（字段白名单 / 限额 / 安全）
  → 覆写为最终 option（暗色主题、图例、dataZoom、aria）
  → SSE artifact {kind: "chart"} —— 工具执行时即时推送，不等整轮结束
  → 前端 ChartCard 异步加载 echarts → setOption
```

### 14.2 spec 字段（多写一个就拒）

`.chart.json` 由 `chart.py` 生成，**不要手写**。字段如下：

| 字段                   | 必填     | 说明                                                            |
| -------------------- | ------ | ------------------------------------------------------------- |
| `schema`             | 是      | 固定 `1`                                                        |
| `title` / `subtitle` | 是 / 否  | ≤80 字符；subtitle 放口径与单位                                        |
| `xAxis`              | 除饼 / 漏斗 / 仪表盘外必填 | `{type: category\|value\|time, name, data}`；`time` 不带 `data` |
| `yAxis`              | 否      | `{type: value\|category, name, data}`；横向条形时 y 为 category         |
| `series[]`           | 是      | `type` ∈ `line/bar/scatter/pie/radar/funnel/gauge`；bar + line 可组合（combo） |
| `source`             | 是      | 数据出处，如 `sales_2024.xlsx · n=288`                              |

数据形状：

- `line/bar`：`data` 为数字 / null 数组，长度等于类目数；
- 时间轴 `line`：`xAxis.type=time`，`data` 为 `[[时间, 数值], ...]`，不允许 null；
- 横向条形：`xAxis.type=value`、`yAxis.type=category`，`yAxis.data` 是类目；
- `scatter`：双 value 轴，`data` 为 `[[x, y], ...]`；
- `pie/funnel`：`data` 为 `[{name, value}]`，只能单系列；
- `radar`：`xAxis.data` 是维度名，`data` 是数字数组，1–6 条系列；
- `gauge`：单个 `{name, value}`，值域 0–100；
- `combo`：柱线组合，每条 series 声明 `type: bar|line`，至少各一条。

限额：系列 ≤8（雷达 ≤6）、单系列 ≤500 点、合计 ≤2000 点、饼图 ≤30 片、单文件 ≤256KB、单次执行 ≤4 张。
数字里的 `NaN/Inf` 自动转 `null`（JSON 不允许非有限数）。

### 14.3 什么时候仍用 matplotlib

箱线图、热力图、多子图、3D、带回归/置信区间的统计图，或需要像素级排版时——
提示词里写清了分界，模型会直接存 `/sandbox/out/*.png`。

### 14.4 安全

| 风险                                    | 处理                |
| ------------------------------------- | ----------------- |
| `formatter` / `itemStyle` 等任意字段       | 字段白名单，直接拒绝        |
| `image://` `http(s)://` `javascript:` | 字符串前缀黑名单          |
| 图表里夹带身份证 / 手机号                        | 正则命中即拒（数据会原样到浏览器） |
| 超大 payload                            | 点数、文件大小、图表数量三重限额  |

### 14.5 前端体积

| 产物                    | 原始      | gzip    |
| --------------------- | ------- | ------- |
| 主包                    | 158 KB  | 58.5 KB |
| echarts（异步，仅在真的看图时下载） | 591 KB  | 198 KB  |
| ChartCard（异步）         | 2.0 KB  | 1.1 KB  |

echarts 用静态具名导入 + `defineAsyncComponent` 保持可 tree-shaking；若改成 `import('echarts/charts')`  
这样的命名空间导入，体积会涨到 335 KB gzip。

### 14.6 ai-to-echarts 技能

图表生成由 `skills/ai-to-echarts/` 统一负责，宿主只保留**安全边界 + 暗色主题**。
`access-latency-report --emit spec` 也已改为在脚本内调用 `ai-to-echarts` 的编译器，
因此固定报告的三张图同样走这条链路；两份技能需要安装在同一父目录（仓库的 `skills/` 已满足）。

| 层 | 负责什么 |
| --- | --- |
| `SKILL.md` + `references/` | 数据契约、bar/line 自动选型、横向规则、null / 单位 / 图例规则 |
| `scripts/chart.py` | 确定性校验与编译；拒绝时给三段式原因；不聚合、不排序、不改数 |
| `charts/spec.py` | 白名单、限额、PII / 外链拦截、主题注入、dataZoom、aria |
| `ChartCard.vue` | 渲染与 PNG 导出 |

调用方式（模型在沙箱里执行）：

```text
run_skill_script(
  skill="ai-to-echarts",
  script="chart.py",
  arguments="--input /sandbox/work/region_trend.chart.request.json --out /sandbox/out --name region_trend"
)
```

设计取舍、可行性评估与收益见 [docs/ai-to-echarts-integration.md](docs/ai-to-echarts-integration.md)。

---

## 15. ClickHouse 数据源（经 db-hub-mcp）

把 ClickHouse 接成第二个数据来源，取数走 **MCP 网关** `db-hub-mcp`：宿主用 LangChain 官方适配器
（`langchain-mcp-adapters` 的 `MultiServerMCPClient`）发现并调用网关暴露的 `execute_sql` /
`search_objects`，模型侧仍是原来那三个 `ch_*` 工具。为什么从 ADR-011 的"宿主直连"改成 MCP、
换来的代价是什么，见 [ADR-026](docs/adr.md)。

一个必须知道的实现细节：适配器产出的工具**只有异步入口**（`coroutine`，没有 `func`），而本项目
轮次执行是同步的（ADR-023），所以外面包了一层同步门面；网关调用跑在调用线程里，每轮几次查询的
握手开销可以忽略。

### 15.1 开启

先确保网关在跑（下面是 db-hub-mcp 的默认形态）：

```json
{
  "name": "db-hub-mcp",
  "transport": "streamable-http",
  "url": "http://localhost:8080/mcp",
  "headers": {},
  "authMode": "none"
}
```

然后在 `.env` 里打开：

```bash
SANDBOX_AGENT_CH_ENABLED=1
SANDBOX_AGENT_CH_MCP_URL=http://localhost:8080/mcp
# SANDBOX_AGENT_CH_MCP_HEADERS={"Authorization":"Bearer ..."}   # 网关要鉴权时
# SANDBOX_AGENT_CH_MCP_TRUST_ENV=1                              # 只有需要走系统代理时
```

网关的工具名与默认一致（`execute_sql` / `search_objects`）就不用配
`SANDBOX_AGENT_CH_MCP_TOOL_QUERY` / `..._OBJECTS`；换网关只改这两个名字即可。

**不开启时工具数是 5 个**（`run_python` / `list_data_files` / `inspect_data_file` / `read_file` /
`run_skill_script`），不会因为没配数据库而多出三个必失败的工具；开启后追加 `ch_*` 三个并排在尾部。

### 15.2 三个工具

| 工具                                        | 用途                                     | 限额              |
| ----------------------------------------- | -------------------------------------- | --------------- |
| `ch_list_tables(database="", table="%")`  | 不传库名先列可用库；传库名列表、行数、注释与列类型              | 200 表           |
| `ch_query(sql, purpose="")`               | 即席只读查询，返回文本表格                          | 200 行 / 6000 字符 |
| `ch_export_query(sql, name="export.parquet")` | 分页导出 parquet 到 `/sandbox/data`           | 100 万行 / 50 MB  |

分工很硬：**聚合与排名走 `ch_query`，明细与出图走 `ch_export_query`**。
把几万行塞进 `ch_query` 只会被截断，据此算总计必然错——截断文案会直接告诉模型这一点。

### 15.3 三层限额怎么配合

| 层    | 机制                                                             | 作用                              |
| ---- | -------------------------------------------------------------- | ------------------------------- |
| SQL 层 | `cap_sql()` 把 `SELECT` / `WITH` 包成 `SELECT * FROM (...) LIMIT n+1` | **唯一可靠**的行数控制                   |
| 导出层  | `EXPLAIN ESTIMATE` 预估 → `count()` 精确计数 → 按 `CH_EXPORT_PAGE_ROWS` 分页 | 超限在拉数之前拒绝；分页控制单次 JSON 体积与内存峰值    |
| 渲染层  | 字符数截断                                                          | 宽表 / 长文本的最后一道                   |

多取 1 行是有意的：用来判断"还有更多"，从而明确告诉模型结果被截断了。
导出的 `DESCRIBE` 列类型用来把 JSON 里的字符串还原成数值/时间（见 15.5），`String` 类型的编号列不会被误转成数字。

### 15.4 只读与安全

直连时代的"服务端 `readonly=1`"没有了：db-hub 的 `execute_sql` 标着 `destructiveHint=true`，
**只读边界落在宿主** `guard.py`：

- 只放行 `SELECT` / `WITH` / `DESCRIBE` / `EXPLAIN` / `SHOW` / `EXISTS`，写与 DDL 直接拒绝；
- 单语句校验：`SELECT 1; DROP TABLE t` 这种多语句一律拒绝（网关支持 `;` 分隔多语句，不能指望它）；
- 禁 `SETTINGS ...`（防止覆盖 `max_execution_time` / 内存限额）、禁 `INTO OUTFILE`、禁 `FORMAT`、
  禁 `file()` / `url()` / `remote()` / `mysql()` 等外部表函数；
- 字符串字面量与注释里的关键字、分号不误判（匹配前先做掩码）；
- 网关侧仍建议用只读账号兜底——宿主校验管不住"网关自己决定执行什么"的未来版本。

容器里没有数据库驱动、也没有网络：`import clickhouse_connect` 一类的代码会被静态审查拦下，
并提示改用 `ch_export_query`。错误信息保留 ClickHouse 错误码与网关 `code`，URL 里的凭据会脱敏。

### 15.5 实测数据

网关 = `DBHub MCP Server` v2.1.0，库 = `default.demo_dim5_100`（100 行 × 8 列）。

| 场景                       | 结果                                                                                                        |
| ------------------------ | --------------------------------------------------------------------------------------------------------- |
| `tools/list`             | 2 个工具：`execute_sql` / `search_objects`                                                                     |
| `ch_query` 聚合            | 一次命中；`Decimal` 在 JSON 里是字符串（`"812.71"`），按 `DESCRIBE` 类型还原后参与计算                                             |
| 导出 100 行 → parquet        | 5,110 字节；`order_month`→`datetime64[ns]`、`order_cnt`→`Int64`、`sales_amount`/`profit`→`float64`、`region` 保持字符串 |
| 一次导出的网关开销                | 6 次 MCP 调用（estimate + count + describe + 3 页）约 8.3 s，≈1.4 s/次——适配器每次调用都新建 session（ADR-026 记录的代价）      |
| 写 / 多语句 / `SETTINGS` 尝试  | 全部在宿主被拒，网关未收到调用                                                                                           |

---

设计决策的取舍与被否决方案见 [`docs/adr.md`](docs/adr.md)。
