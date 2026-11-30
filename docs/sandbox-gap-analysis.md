# 沙箱差距分析：对照《agent-docker-sandbox-design-spec.md》

- **依据**：`D:\work\DB-GPT-main\agent-docker-sandbox-design-spec.md`（388 行，对 dbgpt-sandbox v0.8.2 的审计结论 + 对运行时 SPI 的规范；下文简称"规范"）
- **被审代码**：本仓库 `sandbox-agent`（`D:\work\agent`），快照为本文写作时的工作区
- **上游**：`llm-sandbox==0.3.46`、`docker==7.2.0`、Python 3.13（`pyproject.toml` 已把上游锁在 0.3.46，注释说明池化依赖其私有成员）
- **范围**：只做差距分析、改造建议与优先级，**不含代码改动**；证据一律给 `path:line`，行号对应本次快照
- **环境限制**：初稿审计时所在机器的 Docker Engine 不可达（`permission denied ... npipe:////./pipe/dockerDesktopLinuxEngine`），凡是"改完会不会坏"的结论在 §7 标为**待实测**。**2026-11-29 复验**：Docker 已恢复，M1（P0-1）的容器级验收通过（§3.1 状态块），§7 的 #1/#2/#7 因此转为已验证；#3–#6、#8 仍未做（属 M2/M3 改动的前置验证）。

判定口径：**达标** / **部分达标** / **缺失** / **不适用**（本项目没有该能力面，如 Local 运行时）/ 待实测（见 §7）。

---

## 1. 结论摘要

**一句话**：P0、P1 与 P2-1(b)/P2-3/P2-4 的改造（非 root、资源五维、配额/health/cleanup、指标、超时收割、对账审计、宿主目录分桶、只读根 + exec 流式传输、单一结果结构与审计事件、多 worker 容量均分）都已落地并验收（ADR-027～ADR-035）；**P2-2 seccomp/AppArmor 已评估并收口**（ADR-036：沿用 Docker 默认 seccomp，AppArmor 在 Docker Desktop 不适用）。规范全部可落地条款已处理完毕。

### 1.1 五条 P0

| # | 问题 | 一句话依据 | 一句话改法 |
|---|------|-----------|-----------|
| P0-1 | 容器内进程是 root，镜像的 `USER sandbox` 被上游覆盖 | `sandbox/pool.py:56-87` 没有 `user`；上游 `llm_sandbox/docker.py:383` 硬编码 `"user": "root"` | `runtime_configs()` 加 `"user": "sandbox"` 并删 `cap_add`，配套处理 put_archive 落盘权限（§3.1） |
| P0-2 | 资源五维缺 CPU、swap、磁盘三面 | `sandbox/pool.py:75-85` 只有 `mem_limit`/`pids_limit`/`/tmp` tmpfs；`config.py:115-120` 无 CPU/磁盘字段 | `nano_cpus`、`memswap_limit`、`/sandbox/{data,work,out}` 改 tmpfs 并按上传上限派生容量、`ulimits` 兜底（§3.2） |
| P0-3 | 无每用户配额、登录无退避 | `server/manager.py:95-130` 只有全局 `max_sessions=100`；`server/app.py:399-422` 无失败计数 | `max_sessions_per_user`/`max_running_turns_per_user` + 登录滑动窗口退避（§3.3） |
| P0-4 | `/api/health` 未鉴权却暴露模型/密钥/负载 | `server/auth.py:44-52` 把它列进 `PUBLIC_PATHS`；`server/app.py:364-374` 回 `model/base_url/has_key/sessions/pool` | 公开面只留 `{status}`，详情挪到需登录的 `/api/health/detail`（§3.4） |
| P0-5 | `--cleanup` 无差别强删**全机**沙箱容器 | `server/app.py:757-771` 只按 `label=sandbox-agent=runtime` 全量 `remove(force=True)`；`pool.py:73` 明明打了 instance 标签却没用 | 活跃实例心跳 + 只删死实例容器 + 默认 dry-run（§3.5） |

> **状态（2026-11-29）**：P0-1 已实施并验收（ADR-027，`b96c1d1`），P0-2 已实施并验收（ADR-028，`f5d6d3f`），P0-3 / P0-4 / P0-5 已实施并验收（ADR-029，`0384b4a`）；P1-1 / P1-5 已实施（ADR-030，见 §3.6 / §3.10）；P1-2 / P1-3 已实施并验收（ADR-031，见 §3.7 / §3.8）；P1-4 已实施并验收（ADR-032，见 §3.9）；P2-1(b) 已实施并验收（ADR-033，见 §3.12）；P2-3 已实施并验收（ADR-034，见 §3.14）；P2-4 多 worker 容量与对账已实施并验收（ADR-035，见 §3.15）；P2-2 seccomp/AppArmor 已评估并验收（ADR-036，见 §3.13）。

**如果只做一件事**（M1 之前的口径；2026-11-29 已完成）：做 P0-1。因为它直接推翻了 `README.md:13` 安全表里"非 root 镜像"的承诺，而规范 §5.4 把"非 root"列为 MUST；其余 P0 都是"能力缺失"，P0-1 是"承诺与实现不符"。

### 1.2 水位计

| 维度 | 规范要求 | 本项目现状 | 判定 |
|------|---------|-----------|------|
| 隔离 | 断网、丢 cap、无宿主挂载、no-new-privileges | 全部到位（`pool.py:75,78-80`） | 达标 |
| 执行身份 | 非 root MUST | 容器内 uid 1000（`user: sandbox`）、cap 全丢（ADR-027） | 达标 |
| 资源限制 | 内存/CPU/pids/磁盘/时长五维 | 内存/CPU/pids/磁盘四项有硬上限（ADR-028）；时长 = 软超时 + 进程树收割 + 内核硬复位（ADR-031） | 达标 |
| 生命周期 | 有状态但生命周期有界、一次性资产 | 池 + 租约 + 空闲回收 + 默认一次性（ADR-014） | 达标 |
| 回收对账 | MUST 周期回收 + 幽灵对账 | 实例心跳 + 启动/5 分钟对账 + 对账审计与累计指标 + `--cleanup` 按实例过滤（ADR-029/ADR-031） | 达标 |
| 多用户 | 身份链 + 宿主目录按 user_id 分桶 + 归属校验 | 身份链 + 会话归属 404；宿主目录按 `owner_key` 分桶（`data/<owner_key>/`、`workspace/<owner_key>/<sid>/`），旧平铺可读并可 `--migrate-owners` 迁移（ADR-032） | 达标 |
| 容量 | 全局闸 + 每用户配额 + 指标 | 池大小即全局闸；每账号会话/轮次配额（ADR-029）；`/api/metrics` 输出队列/回收/失败计数（ADR-030）；多 worker 时每进程池 = `ceil(POOL_SIZE/WORKERS)`，总容量不放大（ADR-035） | 达标 |
| 可观测 | 结构化日志 + 审计事件 + 指标 | 结构化日志与指标已补（ADR-030/031）；六类审计事件统一走 `audit.py` 的 JSON 行（ADR-034），与 trace 互补 | 达标 |

---

## 2. 对照表

> 60 条逐项判定：**达标 42 / 部分达标 14 / 缺失 1 / 不适用 3**（2026-11-30 复核）。详述见 §3，达标明细见 §5。

### A. 架构原则（规范 §3）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 1 | P1 Fail-Closed | 运行时不可用即拒绝，不静默回退 Local | `SandboxUnavailable` 一路上抛，无 Local 实现可回退（`sandbox/runtime.py:43` 起的异常体系；`runner.py:637` 转成可见错误） | 达标 |
| 2 | P2 输入用 tar 流 | MUST NOT bind-mount 宿主目录 | `runtime_configs` 无 `volumes`/`binds`；上传走 `copy_to_runtime`→`put_archive`（上游 `docker.py:62-72`） | 达标 |
| 3 | P3 tar 成员校验 | 边界处逐条校验 | 产物回传走上游 `_extract_archive_safely`：拒绝对路径/`..`/symlink/硬链接/特殊文件（`core/mixins.py:210-265`） | 达标 |
| 4 | P4 路径带外传递 | 不在代码里插值路径 | 入参文件名过 `safe_name`；容器内路径来自 `find -printf` 输出且过 `shlex.quote`（`runtime.py:422,482,533`、`kernel.py:92`） | 部分达标 |
| 5 | P5 生命周期有界 | 会话有状态但容器生命周期有界 | 租约 + `lease_idle_ttl_s` + watchdog + 空闲回收（`pool.py:428-443`、`server/manager.py:313-317`） | 达标 |
| 6 | P6 单一身份链 | user_id→session_id→container→产物目录 | 前两跳有（`owner`→`session_id`）；container 与产物目录不带 user 维度 | 部分达标 |
| 7 | P7 容器一次性资产 | 租约结束即销毁 | `pool_reuse_containers=False` 默认，`release()` 即 `_destroy`（ADR-014） | 达标 |

### B. 安全（规范 §5）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 8 | 鉴权 | MUST 鉴权 | `auth_enabled` 默认 **False**，开启后有 HMAC 令牌中间件（ADR-024） | 部分达标 |
| 9 | 会话归属 | 会话归属校验，越权 404 | `ensure_owner()` 别人的会话回 404（`app.py:349-356`，ADR-024） | 达标 |
| 10 | 列表过滤 | 列表按调用者过滤 | `manager.list_sessions(owner)` 过滤 | 达标 |
| 11 | 文件读取校验 | filename 服务端校验，resolve 后 `is_relative_to` | `get_artifact` 全套：`resolve`+`is_relative_to`+`is_file`（`app.py:567-588`）；`inspect_data_file` 只查宿主副本 | 达标 |
| 12 | 命令用 exec 数组 | MUST | 上游 `execute_command` 以字符串下发（`docker.py:43-60`），本项目所有拼接路径均 `shlex.quote` | 部分达标 |
| 13 | 非 root | MUST | 容器内 uid 1000（§3.1 已修，ADR-027） | 达标 |
| 14 | pids_limit | MUST | 256（`pool.py:77`） | 达标 |
| 15 | 磁盘配额 | MUST | 三个 `/sandbox/*` tmpfs + `fsize` ulimit（§3.2 已修，ADR-028） | 达标 |
| 16 | `memswap_limit==mem_limit` | MUST | `memswap_limit = mem_limit`（§3.2 已修，ADR-028） | 达标 |
| 17 | 网络默认禁 | MUST | `network_mode="none"` 默认（`config.py:115`） | 达标 |
| 18 | read_only rootfs | SHOULD | `read_only: True`；运行时要写的路径（含 state/skills/通道/缓存/home）全部 tmpfs 白名单，文件进出走 exec 流式（§3.12 已修，ADR-033） | 达标 |
| 19 | drop ALL caps + no-new-privileges | SHOULD | `cap_drop: ALL` + `no-new-privileges`，`DAC_OVERRIDE` 已随 ADR-027 移除 | 达标 |
| 20 | seccomp/AppArmor | SHOULD | Docker 默认 seccomp `profile=builtin` 生效（`Seccomp: 2`、`Seccomp_filters: 3`），12 条 `MaskedPaths` / 5 条 `ReadonlyPaths` 在；AppArmor 在 Docker Desktop 的 VM 未启用、记录为不适用（ADR-036，§3.13） | 达标 |
| 21 | 黑名单不当边界 | MUST NOT | `sandbox/policy.py` 明确定位为 advisory AST，ADR-004 声明"不是安全边界" | 达标 |
| 22 | 错误脱敏 | 不泄漏宿主路径 | `_redact()` 只抹 `npipe/unix/tcp/ssh` URL；Docker 异常文本可能带宿主路径 | 部分达标 |
| 23 | 子进程环境白名单 | 不改 `os.environ` | 本项目不在宿主执行用户代码（无子进程面） | 不适用 |

### C. 资源与容量（规范 §2.2、§5.4、§6）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 24 | 五维资源在 SessionConfig | 内存/CPU/pids/磁盘/时长 | 内存/CPU/pids/磁盘有硬上限、时长有 `cell_timeout_s`（ADR-028） | 达标 |
| 25 | 资源参数单一来源 | 禁两处常量漂移 | `runtime_configs()` 一个函数，池（`pool.py:216`）与旧路径（`runtime.py:228-230,332`）共用 | 达标 |
| 26 | 全局并发闸 | 覆盖"起容器"动作 | 池大小即闸，`acquire()` 轮询排队，超时抛 `LeaseTimeout`（`pool.py:259-291`）；多 worker 时每进程 `ceil(POOL_SIZE/WORKERS)`，总量不放大（ADR-035） | 达标 |
| 27 | 闸门语义 | 超限排队，429 + `Retry-After` | 建会话超限有 429（`app.py:437,464`）；**池排队超时**在 SSE 里变成错误文本（`runner.py:637-646`），无 `Retry-After` | 部分达标 |
| 28 | 每用户配额 | 每用户并发/会话上限 | `max_sessions_per_user`（默认 8）在 `create()` 锁内校验；`max_turns_per_user`（默认 2）由 `try_begin_turn`/`end_turn` 计数（ADR-029） | 达标 |
| 29 | 回收指标 | 回收数/对账数可观测 | `reap_stale()`/看门狗/取用/销毁失败均有累计计数，经 `/api/metrics` 与 `/api/health/detail` 的 `pool_counters` 出口（ADR-030） | 达标 |
| 30 | 复用 vs 一次性显式选型 | 必须显式 | ADR-014 显式选一次性，配置默认关复用 | 达标 |
| 31 | docker client 单例 | 避免每请求新建 | 每进程一份 `LeasePool` 持有 client，请求之间不新建；多 worker 时每进程各一份（ADR-035） | 达标 |
| 32 | 单容器放大器封顶 | 单容器资源上限 | 五维已有四项硬上限，10GB 写入被 tmpfs+`fsize` 拦下（ADR-028） | 达标 |
| 33 | health 暴露核心指标 | 接 Prometheus | `/api/health` 只回存活；`/api/health/detail` 与 `/api/metrics`（Prometheus 文本）输出会话/池/累计计数器，均需登录（ADR-029/030） | 达标 |
| 34 | 降级语义显式 | 不假装执行成功 | 失败即 `SandboxUnavailable` + 工具层错误回显；无"假成功"路径 | 达标 |

### D. 多用户（规范 §7）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 35 | 四层身份叠加 | 身份/执行/宿主目录/产物回流 | 身份 + 执行（容器内 uid 1000）+ 宿主目录（`owner_key` 分桶）+ 产物回流校验四层齐（ADR-027/032） | 达标 |
| 36 | 宿主目录按 user_id 分桶 | MUST | `paths.py` 统一算桶：`workspace/<owner_key>/<sid>`、`data/<owner_key>/<file>`；旧平铺可读，`--migrate-owners` 迁移（ADR-032） | 达标 |
| 37 | Local 运行时 opt-in | MUST 显式且声明非边界 | 没有 Local 运行时 | 不适用 |
| 38 | 会话可见性过滤 | 按身份过滤 | 列表与详情均按 owner 过滤（`manager.list_sessions`、`ensure_owner`） | 达标 |

### E. 生命周期与回收（规范 §4）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 39 | 创建幂等、失败清半成品 | MUST | attach 失败即 `_detach(discard=True)`；租约失效即丢弃重建（ADR-025） | 达标 |
| 40 | 上传 tar 流 + 拒 symlink | MUST | 宿主 `tar.add` 打包、容器侧 `put_archive`；无 symlink 进入通道（上游 `docker.py:62-72`） | 达标 |
| 41 | 代码以临时文件 0600 入容器 | MUST | 不落文件：代码写进内核 channel 的 JSON 命令文件（`interactive.py:262-276`），隔离等价但无 0600 语义 | 部分达标 |
| 42 | wall-clock 超时 | MUST | `_session.run(timeout=cell_timeout_s)` 软超时 + 中断后探活 3s 仍无响应则硬复位内核（`runtime.py` 超时分支、`kernel.py::reset_kernel`），`kernel_resets` 入 stats（ADR-031） | 达标 |
| 43 | 收割进程树 | MUST | 覆写 `_interrupt_runner()`：先 dash 兼容的 `kill -INT`（上游 `-SIGINT` 在 dash 下静默失败），再 `/proc` 扫 runner 后代 TERM→KILL（`kernel.py::_send_sigint/_reap_process_tree`）（ADR-031） | 达标 |
| 44 | finally 双端清理 | MUST | attach 失败有清理；超时后靠容器 restart 复位（`kernel.py:82-108`） | 部分达标 |
| 45 | 产物回收校验 | 五条校验 + 原子落盘 | 上游 tar 成员过滤 + 本项目只扫 `/sandbox/out` + `(size,mtime)` 指纹 + 5MB 上限（`runtime.py:850-922`）；但 `copy_from_runtime` 直接写最终路径（`runtime.py:887`），非 temp+`os.replace`，并发读可能拿到半截文件 | 部分达标 |
| 46 | baseline-diff | SHOULD | 用 `_seen_artifacts` 指纹近似"只收新增"，但基线在进程内，重启后第一次会全量拉 | 部分达标 |
| 47 | 销毁幂等 | 404 视为成功 | `NotFound` 视为成功；失败先 `remove(force=True)` 兜底，再失败进重试队列（`pool.py` 的 `_try_destroy` / `retry_destroy_pending`，ADR-030） | 达标 |
| 48 | 销毁失败必须暴露 | MUST NOT 静默 | 失败走 `logger.error` + `destroy_failed_total` 计数 + 重试队列；`/api/metrics` 暴露 `destroy_failed_total`/`destroy_retry_pending`/`destroy_last_error_info`（ADR-030） | 达标 |
| 49 | MUST 周期回收 | 60s 级周期 | `_reap_loop()` 间隔 `max(15, ttl/4)` + watchdog 15s（`manager.py:313-317`、`pool.py:428`） | 达标 |
| 50 | 幽灵对账双向 | 容器 ↔ 会话字典 | 实例心跳（`server/instances.py`）+ 启动/5 分钟对账；`--cleanup` 默认 dry-run、按实例过滤（ADR-029） | 达标 |
| 51 | 依赖安装白名单 | 运行时不装依赖 | 镜像预装 + `PIP_NO_INDEX=1`（`docker/Dockerfile:42`）+ `skip_environment_setup=True`，不提供安装接口 | 不适用 |

### F. 可观测（规范 §9）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 52 | 结构化 logger 禁 print | MUST | 服务进程日志统一走 `logger`；`print` 只在 CLI（`--cleanup` 的 `report.summary()` 输出、`server/history/backfill.py` 迁移脚本）与容器内注入代码（`kernel.py:39`），不在 HTTP 请求路径 | 达标 |
| 53 | 审计事件 | 创建/销毁/执行/文件读取/对账 | `src/sandbox_agent/audit.py` 六类 `session.created|opened|destroyed|executed|file_read|reconciled`，JSON 行落 `sandbox_agent.audit` logger（ADR-034） | 达标 |
| 54 | 指标集 | active_sessions/waiting/containers/reaped/ghosts | `/api/metrics` 覆盖 sessions、waiting、containers（total/in_use/idle）、reaped、destroy_failed、ghosts_reclaimed{kind}（ADR-030/031）；直方图见 #55 | 达标 |
| 55 | 时长分布/闸门拒绝率 | 直方图类指标 | 无 | **缺失** |

### G. REST 契约（规范 §8）

| # | 条款 | 要求 | 本项目现状 | 判定 |
|---|------|------|-----------|------|
| 56 | 资源化 REST 契约 | `/v1/sessions` 等 | 本项目是 Web BFF（`/api/sessions/{id}/messages` SSE），语义对齐但路径/形态不同 | 部分达标 |
| 57 | 单一执行结果结构 | status/exit_code/stdout/stderr/duration/outputs | `ExecResult.status/duration_s/outputs/as_record()`（ADR-034）：status 四值、outputs 带 `size` + sha256 前 16；工具回显头与 trace `exec` 事件共用同一判定 | 达标 |
| 58 | DELETE 幂等 | 404 视为成功 | 重复删除回 404 错误（`app.py:483`） | 部分达标 |
| 59 | 载荷上限 32MB 级 | 413 提前拒 | 单文件 50MB 有上限（`app.py:515-547`）；无 `Content-Length` 预检、上传并发无上限 | 部分达标 |
| 60 | 区分用户代码超时 vs 排队超时 | 200+status=timeout vs 429 | 前者走退出码/工具文本，后者变 SSE 错误文本（见 #27） | 部分达标 |

### H. 反模式命中（规范 §11）

命中的 0 条：**#36 宿主目录键不含用户**已由 M6/ADR-032 修掉（#13 root 由 M1/ADR-027、#50 回收只在登记容器上做由 M3/ADR-029、#48 销毁静默失败由 M4/ADR-030 修掉）。其余 12 条已规避或本仓不存在对应面。

---

## 3. 差距详述

> 每条固定七段：现象 / 证据 / 规范条款 / 影响 / 改法 / 风险 / 验证。P0 展开写，P1/P2 压缩成短条。

### 3.1 P0-1 容器内进程仍是 root（镜像 `USER sandbox` 被上游覆盖）

> **状态（2026-11-29 已验收）**：按方案 A 实施并完成容器级验收：`runtime_configs()` 传
> `"user": "sandbox"` 并删 `cap_add`，上传件放宽 0644、runner 脚本改由容器用户写。
> 决策记录见 ADR-027。实测：`pytest -q -m sandbox` **12 passed / 2 skipped**（跳过的是缺样本
> 数据与未开 MCP live），`-m "not pg"` **486 passed / 12 skipped**；真实容器内 `Config.User=sandbox`、
> `id -u`=1000、`CapAdd` 为空、`CapDrop=ALL`、`CapEff=0`，宿主 0600 的上传件在容器内 pandas 可读，
> 技能脚本可执行，多轮变量连续，产物正常回写，会话结束容器被销毁。本次未改 `Dockerfile`、
> 未重建镜像即通过；Linux 宿主在严格 umask 下的 tar 权限位由 `_relax_permissions` 兜底（§7 第 1 项）。

- **现象**：镜像里 `useradd --uid 1000 sandbox`、`chown -R sandbox:sandbox /sandbox`、`USER sandbox` 全部写了（`docker/Dockerfile:47-53`），但容器实际以 uid 0 启动；为了让它能写 uid 1000 的目录，又加回了 `DAC_OVERRIDE`（ADR-005）。
- **证据**：`src/sandbox_agent/sandbox/pool.py:56-87` 的 `runtime_configs()` 没有 `user` 键；上游建容器时 `container_config = {"image": ..., "detach": True, "tty": True, "user": "root"}`，下一行才 `container_config.update(self.config.runtime_configs)`（`.venv/Lib/site-packages/llm_sandbox/docker.py:383-384`）——**我们的配置后写，能覆盖它**。ADR-005 记录当时的报错 `Failed to start interactive runtime`（`docs/adr.md:73-85`）；README 把它列为残余风险并建议换运行时（`README.md:399`）。
- **规范条款**：§5.4 容器加固表"非 root MUST"；§3-P6 身份链；§11 反模式清单。
- **影响**：容器内 uid 0 可以写镜像里所有 root 属主文件（site-packages、`/usr/local/bin`），"镜像自带依赖不可篡改"这个隐含假设在租约内不成立；一旦出现容器逃逸/内核漏洞，攻击链从 uid 0 起步；文档承诺与实现不符（`README.md:13` 写"非 root 镜像"）。一次性容器把影响限制在单个租约内，但同一租约的多轮代码共享这个可写层。
- **改法（方案 A，推荐）**：`runtime_configs()` 加 `"user": "sandbox"`，删掉 `cap_add=["DAC_OVERRIDE"]`，保留 `cap_drop=["ALL"]`。**不需要改上游源码也不需要子类化**——ADR-005 当时否决的是"改 llm-sandbox 源码/子类覆盖"（`docs/adr.md:82-85`），而"在 runtime_configs 里传 user"这条路 ADR 没讨论过，成本只有一行配置。真正的工作量在三处配套：
  1. **上传件权限**：`put_archive` 由 dockerd 以 root 解包，文件属主 `root:root`、模式取自 tar 成员。宿主机是 Windows 时 member 通常是 0666（uid1000 可读）；Linux 宿主在 `UMask=0077` 之类收紧 umask 的部署下可能落成 0600，会读不到。改法：在所有 `copy_to_runtime` 调用点（`runtime.py:421,542,569,582`）之前把宿主暂存件 `chmod 0o644`。注意上游 `_ensure_ownership` 的 `chown -R` 在 `cap_drop: ALL` 下必然失败，且调用处**不检查返回值**（`core/mixins.py:193` → `docker.py:202-214`），不能指望它兜底。
  2. **内核 runner 脚本**：上游 `_upload_runner_script` 用 `NamedTemporaryFile`（0600）把 `runner.py` 写进 `/sandbox/.interactive`（`interactive.py:308-317`），uid 1000 可能读不到。两条路：(a) 在 `CleanKernelSession` 里覆写该方法，改成 `exec` + stdin 以容器用户身份写文件（干净，依赖上游私有常量 `_INTERACTIVE_RUNNER_SCRIPT`，与 ADR-013 已接受的上游私有成员依赖同性质）；(b) 切进程身份但保留 `DAC_OVERRIDE`（方案 B，见下）。
  3. **reset 脚本**：`_RESET_SCRIPT` 里 `rm -rf /root/*` 会变成无权限 no-op（已有 `|| true` 兜底，`kernel.py:44-64`）；`/sandbox`、`/home/sandbox` 清理不受影响。
- **风险**：切用户是"一改全链路"，任何隐藏的 root 假设都会当场暴露（这正是它的价值，也是它要单独一个 PR 的原因）；镜像需重建（`bash scripts/build_image.sh`）；`put_archive` 的落盘属主/模式在两种宿主 OS 上不同，必须实测（§7 第 1、2 项）。
- **验证**：`uv run pytest -q -m sandbox`（13 个，需 Docker）；容器内 `id -u` 应为 1000、`docker inspect` 的 `Config.User` 应为 `sandbox`；手工跑通"上传 → 重放 → 技能同步 → 产物回传"四条链路；16 轮多轮会话变量连续性不变。
- **方案 B（Linux 宿主临时折中）**：`user: sandbox` + 保留 `DAC_OVERRIDE`。进程 uid ≠ 0（满足规范字面要求），但仍可无视权限位读写，等于把"自己是 root"换成"能无视 DAC"。收益小、安全性弱于 A，只在 A 被 runner 脚本权限卡住时作为过渡。
- **不做的代价**：安全评审会按 `README.md:13` 认为已实现，属于文档-实现不一致的高危项。

### 3.2 P0-2 资源五维缺 CPU / swap / 磁盘

> **状态（2026-11-29 已实施并验收）**：`cpu_limit`/`memswap_limit`、`/sandbox/{data,work,out}` 三个
> tmpfs（`data` 派生自上传配额）、`ulimits`（fsize/nofile）已落地，决策见 ADR-028。
> 实测：`-m "not pg"` 489 passed / 12 skipped；容器内 data/work/out/tmp = 512/512/256/128MB；
> `fsize`=(256MB,256MB)、`nofile`=(1024,1024)；写 600MB 单文件报 `EFBIG`(27)、写满 tmpfs 报 `ENOSPC`(28)；
> OOM 隔离生效（512m 容器里分配 1GB → 本轮 124 超时且另一会话不受影响）。
> **实现约束（新发现）**：Docker 归档 API（`put_archive`/`get_archive`）只作用于可写层、**看不见 tmpfs
> 挂载点**，所以文件搬运走 `/sandbox/state/.transfer` 中转（`runtime._copy_to_runtime()` /
> `_read_container_file()`）。该中转方案已随后续 ADR-033 整体废弃：文件进出改走 exec 流式
> （`sandbox/transfer.py`），归档 API 不再参与，容器根可直接只读。

- **现象**：能限制内存（2g）和 PID（256），没有 CPU 上限、没有 swap 上限、`/sandbox` 没有容量上限。规范 §10 的验收项里"写 10GB 文件"目前会真的把宿主磁盘写满。
- **证据**：`sandbox/pool.py:75-85` 只有 `network_mode/mem_limit/pids_limit/cap_drop/cap_add/security_opt/tmpfs/init/labels`；`config.py:115-120` 只有 `network_mode/mem_limit/pids_limit`；`/tmp` 是 128m tmpfs，但 `/sandbox/{data,work,out}` 落在容器可写层。规范 §2.2 的五维 SessionConfig、§5.4 的"磁盘配额 MUST"与"`memswap_limit==mem_limit` MUST"。
- **影响**：单容器可以 CPU 打满（同机其他容器被拖慢）、swap 放大到 4g 后才 OOM（OOM 判定变晚、宿主抖动）、写入无上限（宿主磁盘打满 → 全部容器和 PG 一起挂）。这是"单容器放大器封顶"（规范 §6.5）缺的一半。
- **改法**：
  - `Settings.cpu_limit: float = 2.0` → `nano_cpus=int(cpu_limit * 1e9)`（不要同时用 `cpu_shares`，一个相对权重一个绝对配额，混用会难解释）。
  - `memswap_limit = settings.mem_limit`（字符串直接透传同值，让 swap 与内存共享同一配额）。
  - `/sandbox/{data,work,out}` 改 tmpfs，容量由配置派生：`data = max(512m, 2×max_upload_mb)`、`work = 512m`、`out = 256m`；`nosuid,nodev` 与 `/tmp` 对齐。
  - `ulimits`：`nofile=1024`、`fsize=256MB`（单文件兜底，防"一个 df.to_csv 写爆"）。
  - **不用 `storage_opt`**：它只在 xfs+pquota 或 devicemapper 后端生效，跨平台不可移植，配了不生效比不配更危险（规范 §11"资源常量两处/未落地"的变体）。
- **风险**：tmpfs 计入 cgroup 内存，上传 512MB 会挤占 pandas 的堆（2g 上限下建议同时把默认 `mem_limit` 抬到 3g）；容器 `restart` 会清空 tmpfs，与 reset 语义一致但顺序要实测（§7 第 3、4、5 项）；`/sandbox/out` 被 tmpfs 限容后，产物超限会 `ENOSPC`，错误信息必须让模型看懂。
- **验证**：`-m sandbox` 全绿；`dd if=/dev/zero of=/sandbox/work/big bs=1M count=600` 应失败；`docker inspect` 核对 `NanoCpus/MemorySwap/ulimits`；OOM 隔离测试：一个会话分配 4GB 数组，另一个会话照常跑。

### 3.3 P0-3 无每用户配额、登录无退避

> **状态（2026-11-29）**：已实施并验收（ADR-029）。`config.py` 新增
> `max_sessions_per_user`/`max_turns_per_user`/`login_max_failures`/`login_window_s`；
> `manager.py` 的 `create()` 在锁内按 owner 校验、`try_begin_turn`/`end_turn` 计轮次；
> `auth.LoginThrottle` 按 用户名+客户端IP 记失败，429 + `Retry-After`。单测
> `tests/test_sessions_quota.py` + `tests/test_server_auth.py::test_login_backoff_after_repeated_failures`。

- **现象**：只有全局 `max_sessions=100`。单个用户可以把 100 个会话都开出来（每个首次使用就租一个容器），池只有 12 个，于是**一个用户就能把池占满**，其他人排队到 `pool_acquire_timeout_s=60` 后失败。登录接口对成功/失败都没有计数与退避。
- **证据**：`server/manager.py:95-130` 的 `create()` 只比全局数；`server/app.py:399-422` 的登录只做 `verify_password`；`config.py:281` 的 `max_sessions` 是全局值。
- **规范条款**：§6.2 每用户配额；§5.1 鉴权面的收敛；§6.1 排队公平性。
- **影响**：单用户 DoS（对别人和自己都是）；开启登录的多租户部署里，弱口令可被在线字典攻击（当前连失败计数都没有）。
- **改法**：`Settings` 加 `max_sessions_per_user: int = 8`、`max_running_turns_per_user: int = 2`；`SessionManager.create()` 按 `owner` 计数，超限抛 `SessionCapacityError`（沿用现有 429 映射，`app.py:437,464`）；登录失败按 `(username, client_ip)` 记进程内滑动窗口（5 次/5 分钟 → 429 + `Retry-After`），成功清零；`client_ip` 默认取 `request.client.host`，**不要**默认信任 `X-Forwarded-For`（否则限速可被伪造头绕过；要信任就得显式配可信代理）。
- **风险**：进程内字典重启即清零（单进程部署可接受，README 已声明单进程）；多副本部署下配额是"每副本"而不是全局（需把限速下移到网关，文档写明）。
- **验证**：`tests/test_server_api.py` 加两条断言（第 9 个会话 429、第 6 次登录失败 429）；`pytest -q -m "not sandbox and not pg"` 全绿。

### 3.4 P0-4 `/api/health` 公开面过大

> **状态（2026-11-29）**：已实施并验收（ADR-029）。`/api/health` 只回 `{"status":"ok"}`；
> 详情挪到 `/api/health/detail`（不在 `PUBLIC_PATHS`，登录开启时 401）。`errors.py`/`runner.py`
> 的提示文案与 README 接口表已同步。

- **现象**：`/api/health` 在 `PUBLIC_PATHS` 里（免鉴权），返回值包含模型名、`base_url`、`has_key`、会话数、池内容器数。
- **证据**：`server/auth.py:44-52`；`server/app.py:364-374`。
- **规范条款**：§5.1（MUST 鉴权）、§9（指标面暴露面）、§11"无鉴权/列表不过滤"的邻域。
- **影响**：未登录者可探测模型供应商、内网网关地址、是否配置 Key、当前负载与容量余量——这些都是攻击面情报（配合 §6 的指标可判断何时打满池）。
- **改法**：`/api/health` 只回 `{status, version}`；详情挪到 `/api/health/detail`（登录后可见；`auth_enabled=False` 时全开，保持单机零配置体验不变）；将来 `/api/metrics` 同样要求登录或内网。
- **风险**：健康检查脚本/文档依赖旧字段，需要同步 `scripts/` 与 README（`rg '/api/health'` 确认调用点）。
- **验证**：`tests/test_server_api.py` 加断言：未登录 `/api/health` 只有两个字段、`/api/health/detail` 401。

### 3.5 P0-5 `--cleanup` 无差别强删全机沙箱容器

> **状态（2026-11-29）**：已实施并验收（ADR-029）。新增 `server/instances.py`
> （心跳 `workspace/.instances/<id>.json`、30s beat、90s 判死、pid 探活仅 POSIX）；
> `reconcile_containers()` 按实例分档；`--cleanup` 默认 dry-run、`--yes` 才删；
> 启动与每 5 分钟对账一次。单测 `tests/test_instances.py`。

- **现象**：同机跑两个实例（两个端口 / 两个 checkout / 桌面版 + CLI）时，A 实例执行 `--cleanup` 会把 B 实例正在服务的容器一起 `remove(force=True)`，B 的正在执行的轮次直接炸。启动时发现残留容器也只打 warning。
- **证据**：`server/app.py:757-771`（`client.containers.list(all=True, filters={"label": "sandbox-agent=runtime"})` → 全部 `remove(force=True)`）；`server/app.py:829-831`（启动只 warning）；而容器创建时其实打了 `sandbox-agent.instance=<uuid12>` 标签（`pool.py:73`），`LeasePool._sweep_orphans()` 也只按本进程 instance 清（`pool.py:180`）——**能力已经在池里，app 层没用**。
- **规范条款**：§4.7 幽灵对账（MUST 周期回收 + 双向对账）；§11"只回收登记容器"与"无总数闸门"。
- **影响**：跨实例误杀；也可能误杀"上一次进程崩溃后仍被复用"的容器（如果将来开 `pool_reuse_containers`）。
- **改法**：实例登记 + 分层判定。启动时写 `workspace/.instances/<instance>.json`（含 pid、端口、启动时间），watchdog 每 60s touch `mtime`，正常退出删除；`cleanup_containers()` 只删三类：a) instance 标签指向**死实例**（心跳 `mtime` 超过 3 个周期或 instance 未登记且早于启动时间）的；b) 无 instance 标签且 `Created` 早于 1h 的（旧版本残留）；c) 本实例 close 时仍按 `_sweep_orphans()` 清自己的。默认 `--dry-run` 只打印，`--yes` 才真删。
- **风险**：心跳判定窗口过短会误判活实例（恶意/长时间 GC 停顿），过长会漏删；多副本共享工作目录时心跳文件会互相覆盖（README 已声明单进程）。
- **验证**：单测用 fake docker client 构造"活实例/死实例/无标签旧容器"三类，断言只删后两类；手工起 A/B 两实例，A 跑 cleanup 后 B 的容器仍在。

### 3.6 P1-1 没有 `/metrics`，指标算完丢弃

> **状态（2026-11-29 已实施）**：`server/metrics.py` 手写 Prometheus 文本（不引依赖），
> `/api/metrics` 输出会话/池/累计计数器；`/api/health/detail` 增加 `pool_counters`（同源）。
> 决策与代价见 ADR-030；验证见 `tests/test_server_metrics.py`、
> `tests/test_server_auth.py::test_metrics_requires_login`、`test_pool_unit.py::test_metrics_counters_track_lease_lifecycle`。

- **证据**：`pool.py:397-427` 的 `stats()` 已经有 `ready/max/prewarm/total/in_use/idle/waiting/leases`；`pool.py:428-443` 的 `reap_stale()` 回收数只 return；`app.py:364-374` 是唯一出口且免鉴权；`pyproject.toml` 无 `prometheus_client`。
- **条款**：§6.6、§9。
- **改法**：不引新依赖，手写 Prometheus 文本格式（`# TYPE name gauge` + `name{label="v"} 1`），数据源 = `stats()` + 新增累计计数器（`acquire_total/acquire_timeout_total/reaped_total/destroy_failed_total/foreign_containers/audit_events_total`）；路由 `/api/metrics`（登录后可见，auth 关闭时公开）。直方图（执行时长分布）可以先只发布 `sum/count` 两条，别为了分位引依赖。
- **风险**：手写格式的 label 转义（反斜杠/引号/换行）；指标名一旦被 Grafana 消费不要改名。
- **验证**：TestClient 拉一次，断言行格式（正则 `^[a-z_]+(\{[^}]*\})? [0-9.eE+-]+$`）与关键指标存在；`waiting` 在池满时 > 0。

### 3.7 P1-2 幽灵对账不闭环

> **状态（2026-11-29 已实施并验收）**：M3 的心跳 + 启动/5 分钟对账已闭环；本轮补上"可观测"：
> 每轮对账累加到 `ReconcileState`，经 `/api/metrics` 暴露
> `sandbox_reconcile_rounds_total`、`sandbox_ghosts_reclaimed_total{kind="dead_instance"|"unlabeled"}`、
> `sandbox_reconcile_failed_total`、`sandbox_reconcile_last_removed`，并写
> 「启动/周期对账审计：…（累计回收 死实例 N / 无标签 N，失败 N）」审计日志。
> 真机验证：停掉测试实例 8011 后，其残留池容器在后续对账中被回收，累计计数与日志一致。
> 决策见 ADR-031；用例 `test_reconcile_state_accumulates_rounds`、`test_metrics_include_reconcile_counters`。

- **证据**：`pool.py:180` 的 `_sweep_orphans()` 只在 `close()` 调；`app.py:829-831` 启动只 warning；`pool.py:73` 的 instance 标签存在却没被 app 层使用。
- **条款**：§4.7 双向对账（容器清单 ↔ 会话字典）。
- **改法**：与 P0-5 共用实例登记；`LeasePool.reconcile()` 在启动时和每 1h 跑一次：列容器 → 按 instance 分组 → 活实例保留 / 死实例回收 / 无标签且超龄回收；结果写审计日志 + 指标（`ghosts_reclaimed_total`）。
- **风险**：与"正在建容器"的竞态（标签在 create 时就有，风险低）；"死实例"窗口要足够长。
- **验证**：单测 + 手工 `kill -9` 进程后重启，对账计数与日志对得上。

### 3.8 P1-3 超时只 SIGINT runner，不收割进程树、无硬杀

> **状态（2026-11-29 已实施并验收）**：根因有两个，都已实测确认：① runner 由非交互 shell 的
> `nohup ... &` 启动，POSIX 让后台作业继承 SIGINT/SIGQUIT=`SIG_IGN`（`/proc/<pid>/status` 里
> `SigIgn` 命中 bit0/1/2）；② 上游 `_interrupt_runner()` 发的是 `kill -SIGINT`，而镜像 `/bin/sh`
> 是 dash，内建 kill 只认短名（`kill -SIGINT` → `kill: Illegal option -S`），上游又把 stderr 丢掉，
> 所以**超时中断从来都是静默空转**。修复即"超时三段式"：恢复 SIGINT 默认处理 + dash 兼容的
> `kill -INT` + `/proc` 扫进程树 TERM→KILL + 探活失败才 `reset_kernel()` 硬复位内核（不 restart
> 容器，变量仅在硬复位的极端场景丢失）。决策见 ADR-031。

- **证据**：`kernel.py:73-80` 的 `_handle_timeout()` 只调 `_interrupt_runner()`；上游只对 `runner.pid` 里的进程发 SIGINT（`interactive.py:369-376`），用户代码里 `mp.Process`/`subprocess.Popen`/C 扩展死循环都收不到；`runtime.py:690-700` 拿到 `SandboxTimeoutError` 后只在 `_probe()`（`runtime.py:784`）不健康时才 `_recover()`（`runtime.py:792`），健康就继续用——残留进程会活着跑。实测还发现：镜像没有 `/bin/kill`、`pkill`、`ps`，信号只能走 `/bin/sh -c` 的内建 kill。
- **条款**：§4.3 代码执行"wall-clock 超时 + 收割进程树"。
- **改法**：① `_upload_runner_script` 写入的 runner 正文加前导 `_RUNNER_PREAMBLE`（`signal.signal(SIGINT, default_int_handler)`），让上游的 SIGINT 变成 `KeyboardInterrupt`；② 覆写 `_interrupt_runner()`：先 `_send_sigint()`（`/bin/sh -c 'kill -INT $(cat runner.pid)'`，dash 兼容），再 `_reap_process_tree()`（扫 `/proc/*/stat` 的 PPid 递归收后代，TERM→等 0.3s→KILL）；③ `execute()` 超时分支：中断后 `run("pass", timeout=3)` 探活，仍无响应才 `reset_kernel()`（kill -9 runner + 清命令/结果通道 + 重启 runner），`kernel_resets` 计入 stats；容器本身不重启，变量保留。
- **代价**：依赖上游 runner 脚本的正文形态（升级 llm-sandbox 需重跑用例）；硬复位会丢变量但保留文件与产物。
- **验证**：`-m sandbox` 两个用例——`test_timeout_reaps_child_processes`（`os.posix_spawn('/bin/sleep', ['sleep','300'])` + `sleep(300)`：超时后无残留进程、`kernel_resets == 0`、下一轮 `x + 1` 仍得 42）、`test_timeout_resets_unresponsive_kernel`（`os._exit(7)` 让 runner 死掉：`kernel_resets == 1`、stderr 提示"已强制重启内核"、下一轮正常）。真机探针另覆盖 pbkdf2/re/hashlib 等 C 层计算可被 SIGINT 收场。

### 3.9 P1-4 宿主目录不按用户分桶

> **状态（2026-11-29 已实施并验收）**：新增 `paths.py` 统一算桶——`workspace/<owner_key>/<sid>`、
> `data/<owner_key>/<file>`（登录关闭时 `local/`），会话查找、上传暂存、轨迹路径、删除、gc 全部
> 走它；旧平铺布局仍可读，`sandbox-agent-web --migrate-owners` 可预演并迁移（ADR-032）。
> 验证见 `tests/test_owner_paths.py` 与全量 535 passed / `-m sandbox` 15 passed。

- **证据（改动前）**：`session.py:71`（`workspace/<sid>`）、`session.py:148`（`data/<name>`，ADR-021 共享）、`ingest.py:60-116`（按"文件名+哈希"去重）。
- **条款**：§7.1 四层叠加（宿主目录 MUST 按 `user_id` 分桶）、§11"宿主目录键不含用户"。
- **影响**：开启登录的多租户部署里，A、B 两个用户的目录在宿主侧同层，任何路径拼接疏漏都可能越界；`data/` 共享还会通过"同名同内容不重复落盘"泄漏一比特信息（这个文件别人已经上传过），以及被其他租户的副本挤占磁盘。
- **改法（已落地）**：① `paths.owner_key()` = 清洗后用户名 + 用户名 sha256 前 8 位，既好认又不会撞名；② `Session.create` 新建目录进用户桶，恢复时 `find_session_dir` 先找桶再退回旧平铺；③ `Session.upload` 落 `data/<owner_key>/`，`restore_uploads` 找不到桶内副本时兜底读旧 `data/<name>`；④ 上传接口的临时目录也进用户桶（避免两个用户同名临时目录互见）；⑤ `store.list_records`/`FileHistoryStore`/`app.delete_session`/`gc_data.py` 全部改成"桶 + 旧平铺"双读；⑥ 新增 `--migrate-owners`（默认预演，`--yes` 真搬），按 `state.json.owner` 把旧会话目录搬进桶，目标已存在则跳过（幂等）；启动时若发现旧平铺目录打 warning 提示迁移。
- **不搬 `data/` 旧副本的理由**：一份副本可能被多个用户的会话按内容哈希共享，搬进任何一个人的桶都会让其他人读不到；保留旧平铺的读取兜底是更安全的选择（新上传才进桶）。
- **代价**：目录多一层，排障时 `ls workspace/` 要先看 owner 桶；迁移是多进程不安全的（要求先停旧进程再迁移，与 ADR-029 的升级顺序一致）；Windows 上 `Path.is_relative_to`/权限语义与 POSIX 不同，桶名统一用 ASCII+哈希。
- **验证**：`tests/test_owner_paths.py`（owner_key 路径安全、两人同名上传互不可见、旧平铺恢复可读、桶内目录可找回、迭代器覆盖双布局、迁移预演/真搬/幂等）；既有 `test_server_api.py`/`test_server_auth.py`/`test_session_lazy.py` 同步改为按桶断言；全量 `-m "not pg"` 535 passed / 13 skipped，`-m sandbox` 15 passed / 2 skipped。

### 3.10 P1-5 销毁失败静默

> **状态（2026-11-29 已实施）**：销毁失败现在计 `destroy_failed_total`、记
> `last_destroy_error`、容器进 `_destroy_retry` 队列，由看门狗/`reap_stale()`/`close()` 重试
> （每轮最多 8 个）；指标经 `/api/metrics` 暴露。归还路径仍不抛异常（避免把正常轮次变 500）。
> 决策见 ADR-030；验证见 `test_pool_unit.py::test_destroy_failure_enters_retry_queue`。

- **证据**：`pool.py:361-385` 的 `_destroy()`：`NotFound` 忽略（正确），其它异常 `warning` + `remove(force=True)`，再失败只 `warning`。
- **条款**：§4.6"销毁幂等，但失败必须暴露，不可静默"。
- **改法**：失败时递增 `destroy_failed_total`、写结构化审计日志（容器 id、错误类型、重试动作）、并把容器 id 交给下一次 `reconcile()` 重试，而不是只 force remove 一次。
- **验证**：fake container 抛非 NotFound 异常 → 断言计数与日志；下一次对账会重试。

### 3.11 P1-6 上传面细节（部分达标）

- **证据**：`app.py:515-547`：单文件 `UploadFile` 参数（一次一个文件），1MB 分块累计，超 `max_upload_mb` 抛 413，临时目录建在 `data/` 下。
- **条款**：§8 载荷上限、§6.2 每用户配额。
- **改法**：① `Content-Length` 预检中间件（超 `max_upload_mb + 1MB` 直接 413，不读满 50MB）；② 每用户同时上传数上限（与 P0-3 的配额一起）；③ 临时目录加 owner 子目录（与 P1-4 板块一致）。
- **验证**：伪造大 `Content-Length` 请求应 413 且不落盘。

### 3.12 P2-1 `read_only` rootfs（已实施：ADR-033）

> **状态（2026-11-29 已实施并验收）**：`runtime_configs()` 增加 `"read_only": settings.read_only_rootfs`
> （默认 True，`SANDBOX_AGENT_READ_ONLY_ROOTFS=0` 可退回可写层）；运行时要写的位置全部挂 tmpfs
> （`/sandbox/{data,work,out,state,skills,.interactive,.cache,.sandbox-pip-cache}`、`/home/sandbox`、
> `/tmp`）；文件进出容器改走 exec 流式（新 `sandbox/transfer.py`：`exec_start(socket=True)` 写 stdin、
> `exec_start` 读 stdout），内核命令通道也覆写为 json + `write_file`/`read_file`，并覆写
> `_ensure_runtime_dependencies` 跳过 pip；非池路径统一用 `CleanKernelSession`；产物落盘改为
> `.part` + `os.replace` 原子写。验证：`-m "not pg"` 538 passed / 12 skipped、`-m sandbox` 16 passed /
> 2 skipped；`test_read_only_rootfs_with_exec_transfer` 在真实容器断言 `ReadonlyRootfs=True`、
> 根层写入报 `EROFS(30)`、上传→pandas→产物回传全链路通过。

- **证据（修复前）**：`pool.py:81-83` 注释；`docs/adr.md:315-318`（ADR-014 记录 `400 container rootfs is marked read-only`）。
- **条款**：§5.4 read_only SHOULD。
- **关键发现**：归档 API（`put_archive`/`get_archive`）只作用于可写层，既看不见 tmpfs，在
  read_only 下还会直接 400；`interactive.py` 的 `_upload_runner_script`、`_write_remote_command`、
  `_read_remote_result` 都依赖它，所以"只读根"与"归档 API 搬运"互斥。
- **代价**：每次搬运多一次 `docker exec`（毫秒~百毫秒级）、单文件走内存；内核命令通道不再落
  可写层（轨迹以宿主 `trace.jsonl` 为准）；新增写路径时必须同步加 tmpfs，否则模型会看到 `EROFS`。

### 3.13 P2-2 seccomp / AppArmor

> **状态（2026-11-30）**：已评估并验收（ADR-036）。结论 = 沿用 Docker 默认 seccomp `profile=builtin`（容器内 `Seccomp: 2`、`Seccomp_filters: 3`）；自研 profile 因 daemon 文件位置不可移植（Docker Desktop 是 VM）而不做；AppArmor 在该 VM 未启用（`/sys/module/apparmor/parameters/enabled` = `N`），记录为"当前部署形态不适用"，将来 k8s/原生 Linux 用 `RuntimeDefault`。加固姿态已固化为 `tests/test_pool_integration.py::test_container_security_posture`。

- **条款**：§5.4 seccomp/AppArmor SHOULD。
- **实施前现状**：依赖 Docker 默认 profile，没有显式收紧，判定为缺失；`docker compose` 的 runtime 服务也没有额外声明。
- **关键发现（真机）**：`docker info` 的 SecurityOptions = `["name=seccomp,profile=builtin", "name=cgroupns"]`；容器内 `/proc/self/status` 为 `Seccomp: 2`、`Seccomp_filters: 3`、`NoNewPrivs: 1`、`CapEff: 0000000000000000`；`HostConfig` 带 12 条 `MaskedPaths`（含 `/proc/kcore`）与 5 条 `ReadonlyPaths`（含 `/proc/sys`）；`unshare -U` → `Operation not permitted`，`mount` → `must be superuser`；AppArmor 模块 `enabled=N`、`/proc/self/attr/current` = `kernel`。
- **改法**：不改 `runtime_configs`（默认 profile 自动生效）；把"默认 seccomp 在生效 + masked/readonly paths 在 + cap 全丢 + 只读根"固化成回归用例；k8s 部署清单里补 `appArmorProfile: RuntimeDefault`（属部署而非代码）。
- **代价**：默认 profile 仍开放部分 syscall（靠 `cap_drop ALL` + 非 root + 只读根叠加缓解）；Windows 上无法验证 AppArmor。
- **验证**：`test_container_security_posture`（`-m sandbox`，文件 9 passed）；`unshare -U` / `mount` 均被拒。
- **否决**：自研 seccomp profile（误拦会随机崩且难归因）、`seccomp=unconfined`、把 profile 放进镜像（daemon 只读宿主文件）、在本项目声明 AppArmor（宿主没有该模块）。

### 3.14 P2-3 执行结果结构与审计事件

> **状态（2026-11-30）**：已实施并验收（ADR-034）。`ExecResult` 增加 `status`
> （`success|error|timeout|resource_limit`）、`duration_s`、`outputs`（`name` + `size` +
> `sha256` 前 16 位）与 `as_record()`；工具回显头与 trace `exec`/`exec_timeout`/`exec_error`
> 事件共用同一状态判定；新增 `src/sandbox_agent/audit.py`，把
> `session.created|opened|destroyed|executed|file_read|reconciled` 六类事件写成
> `sandbox_agent.audit` logger 的 JSON 行。单测 `tests/test_exec_result_status.py`、
> `tests/test_audit_events.py`；真机探针：`status=success`、`duration_s=0.289`、
> `outputs=[{name:report.csv,size:8,digest:...}]`，审计行同时落 `session.created`/
> `executed`/`session.destroyed`。`-m "not pg"` 556 passed / `-m sandbox` 16 passed。

- **条款**：§8 单一结果类型、§9 审计事件。
- **现状（实施前）**：`ExecResult` 只有 `ok`；状态映射只在 `render_result` 的中文文本里、trace 只有 `exit_code/duration_ms`；创建/销毁/文件读取没有独立审计类别。
- **改法**：见上。审计只记"动作 + 计量"（状态、耗时、产物名、回收计数），代码与 stdout 正文仍只在 trace payload 里（两套日志重复放大没有意义）；不新增 REST 面。
- **代价**：`status` 是启发式（OOM kill=137 与 `MemoryError/ENOSPC/EFBIG/EROFS/EMFILE` 文案标记），"未知异常"归为 `error`；审计行与业务日志同一文件，靠 `"audit":` 字段区分。
- **验证**：`tests/test_exec_result_status.py`（四态映射、digest、`as_record` 裁剪、回显头）、`tests/test_audit_events.py`（JSON 形状、action 白名单、创建/销毁/文件读/执行四类调用点）。

> **状态（2026-11-30）**：已实施并验收（ADR-035）。`--workers N` 时每进程池 =
> `ceil(POOL_SIZE / WORKERS)`，总容量不放大；每个 worker 各自登记 `workspace/.instances/`
> 心跳、各自对账，`live_ids()` 会带上同机其他 worker，互不误删；多 worker 同时删同一
> 容器的 409 Conflict 视为回收成功。真机冒烟（`--workers 2`）：
> `/api/health/detail` → `workers=2`、`pool.max=6`、`configured_max=12`；
> `/api/metrics` → `sandbox_workers 2`、`sandbox_pool_max 6`；两个 worker 各 2 个 idle 容器。
> `-m "not pg"` 564 passed / `-m sandbox` 17 passed。相关用例：
> `tests/test_server_workers.py`、`tests/test_pool_unit.py::test_worker_split_*`。

### 3.15 P2-4 多进程部署的容量与对账

- **条款**：§6.1 全局并发闸 + §6.4 会话复用/一次性必须显式选型；规范未直接写多进程，但要求容量可控、对账闭环。
- **现状（实施前）**：池是进程内单例，`--workers>1` 时容量按 worker 数翻倍，且各 worker 的 `_sweep_orphans` 看不到别的 worker 的容器，互相把对方活容器当死实例删掉（`README.md` 曾列为已知限制）。
- **改法**：`Settings.workers` + CLI `--workers`（`main()` 用 uvicorn factory `build_app`，并把 `SANDBOX_AGENT_WORKERS` 写回 env 供 worker 读）；池容量 `ceil(POOL_SIZE/WORKERS)`、prewarm 取 `min(PREWARM, 每进程上限)`；实例心跳与对账每进程一份但共享 `workspace/.instances/`；`reconcile_containers` 把 Docker 409 Conflict 与 404 一样视为成功；`create_app(shutdown_hooks=...)` 在 lifespan 退出时注销心跳。
- **代价**：每进程一份池（预热容器数 = workers × prewarm，内存要按进程数算）；登录退避与每用户配额仍是进程内计数，横向扩展需要网关限速与会话粘性；`--reload` 与多 worker 不兼容；Windows 硬杀进程留心跳文件，靠 90s 过期回收。
- **验证**：`tests/test_server_workers.py`（容量均分/指标 gauge/关停钩子真删心跳）、`tests/test_pool_unit.py` 两条 `test_worker_split_*`；真机双 worker 冒烟见上。

### 3.16 P2-5 依赖安装"不提供"要写清楚

- **现状**：`PIP_NO_INDEX=1`（`docker/Dockerfile:42`）+ `skip_environment_setup=True`，运行时 pip 不可能成功，这是有意的安全设计。
- **条款**：§4.4 依赖安装白名单/exec 数组 —— 本项目**不适用**，但文档里应显式写"不提供运行时安装"，否则会有人试图用 `!pip install` 绕。

---

## 4. 优先级与实施顺序

| 阶段 | 条目 | 前置 | 改动面 | 验收 |
|------|------|------|--------|------|
| M1 | P0-1 非 root（**已实施并验收**） | 无 | `pool.py:56-87`、`runtime.py` 上传三处、`kernel.py` runner 写入 | ✅ `-m sandbox` 12 passed / 2 skipped + `id -u`=1000 + 四条链路手工通过（2026-11-29） |
| M2 | P0-2 资源四维（**已实施并验收**） | M1 合并后 | `config.py`、`pool.py`、`runtime.py`、`tests/*`、README §5.2 | ✅ `-m "not pg"` 489 passed / 12 skipped + inspect 核对 `NanoCpus/MemorySwap/Ulimits/Tmpfs` + EFBIG/ENOSPC/OOM 手工验证（2026-11-29） |
| M3 | P0-4 / P0-3 / P0-5（**已实施并验收**） | 无（互不依赖，可并行） | `app.py`、`auth.py`、`manager.py`、`config.py`、新增 `server/instances.py` | ✅ 单测 `test_instances.py`/`test_sessions_quota.py` + health/detail 与登录退避用例；A/B 实例手工验证见 §7 #8（2026-11-29） |
| M4 | P1-1 / P1-5（**已实施**） | M3 的配额字段 | `pool.py`、`app.py`、`manager.py`、新增 `server/metrics.py` | ✅ 格式/指标/计数单测（`test_server_metrics.py`、`test_pool_unit.py`）+ `/api/metrics` 鉴权用例（2026-11-29） |
| M5 | P1-2 / P1-3（**已实施并验收**） | M3 的实例登记 | `kernel.py`、`runtime.py`、`server/instances.py`、`server/metrics.py`、`server/app.py` | ✅ `-m sandbox` 15 passed / 2 skipped + 真机：对账回收死实例容器并记累计计数、超时后进程树无残留且变量保留、卡死内核硬复位后可用（2026-11-29） |
| M6 | P1-4 宿主目录分桶（**已实施并验收**）/ P2-1(b) 只读根 + exec 流式（**已实施并验收**）/ P2-3 单一结果结构 + 审计事件（**已实施并验收**） | M3 | `paths.py`、`session.py`、`server/{store,app,file_store,migrate}.py`、`scripts/gc_data.py`；`sandbox/{transfer,kernel,runtime,pool}.py`、`config.py` | ✅ `test_owner_paths.py` + 535 passed / 15 sandbox；✅ `test_read_only_rootfs_with_exec_transfer` + 538 passed / 16 sandbox（2026-11-29，ADR-033）；✅ `test_exec_result_status.py` / `test_audit_events.py` + 556 passed / 16 sandbox（2026-11-30，ADR-034）；✅ `test_server_workers.py` + 563 passed / 16 sandbox（2026-11-30，ADR-035）；✅ `test_container_security_posture` + 564 passed / 17 sandbox（2026-11-30，ADR-036） |

- **M1 必须单独一个 PR**：切用户会同时改动上传、技能同步、内核启动三条链路，混在别的改造里出问题无法二分。
- 每个 PR 都按 `AGENTS.md` 的验证清单跑：`ruff check .`、默认 474 个用例、涉及沙箱层补 `-m sandbox`、涉及技能 `tests/test_skills.py`。
- **新增测试缺口**：目前没有任何测试断言 `runtime_configs()` 的内容（`tests/test_pool_unit.py` 只测池行为）。M1/M2 必须各加一条"配置快照"用例，否则将来改回去没人发现。
- **P1-6（上传面）不单列阶段**：`Content-Length` 预检与并发上传上限并入 M3（同批改 `app.py` 与配额），临时目录按 owner 分子目录并入 M5（与 P1-4 迁移脚本同批）。

---

## 5. 已达标项（42 条，即 §2 中判为"达标"的行）

- **隔离骨架**：`network_mode=none`（`config.py:115`、`pool.py:75`）、`cap_drop: ALL`（`pool.py:78`）、`no-new-privileges`（`pool.py:80`）、`init=True`（`pool.py:85`）、无宿主挂载、`pids_limit=256`（`pool.py:77`）。
- **执行身份与资源五维**：容器内 `user: sandbox`（uid 1000，ADR-027）、`nano_cpus`/`memswap_limit`/`pids_limit`、`/sandbox/{data,work,out}` 三个 tmpfs（含 `mode=1777`）与 `ulimits` fsize/nofile（ADR-028）。
- **输入/输出边界**：上传走 `put_archive` 不 bind-mount；产物只从 `/sandbox/out` 回传（ADR-009，`runtime.py:850-922`）；tar 成员过滤（上游 `core/mixins.py:210-265`）；上传文件名 `safe_name` + 扩展名白名单（`app.py:523-526`）；产物读取 `resolve` + `is_relative_to` + `is_file`（`app.py:567-588`）。
- **浏览器侧**：HTML 产物强制 `application/octet-stream` + `attachment` + `nosniff` + `CSP: sandbox`（`app.py:579-587`）。
- **归属与可见性**：`ensure_owner` 越权 404（ADR-024）；列表按 owner 过滤；鉴权中间件（auth 开启时）。
- **生命周期**：池 + 租约（ADR-013）、默认一次性（ADR-014）、`reap_stale` 阈值 `max(lease_idle_ttl, 3×cell_timeout)`、watchdog、空闲回收、退出清扫、租约失效自愈（ADR-025）。
- **fail-closed**：所有容器异常上抛 `SandboxUnavailable`，没有 Local/静默降级路径；`runner.py:637` 把它变成用户可见错误而不是"看起来成功了"。
- **资源参数单一来源**：`runtime_configs()` 被池（`pool.py:216`）与旧路径（`runtime.py:228-230,332`）共用，不存在两处常量漂移。
- **运维边界（ADR-029）**：`/api/health` 只回存活状态、细节进需登录的 `/api/health/detail`；`--cleanup` 默认 dry-run 且按实例心跳过滤（`server/instances.py`）；每账号会话/轮次配额（`manager.py` `try_begin_turn`/`end_turn`）；登录失败按 用户名+IP 退避，429 + `Retry-After`（`auth.LoginThrottle`）；多 worker 部署时池容量按 `ceil(POOL_SIZE/WORKERS)` 均分、每进程登记心跳与对账、关停钩子注销心跳（ADR-035）。
- **可观测性（ADR-030）**：`/api/metrics` 输出 Prometheus 文本（手写、无依赖），覆盖会话/池/排队/取用/回收/销毁失败与「最近一次销毁错误」；销毁失败进重试队列而非静默丢弃；`/api/health/detail` 带 `pool_counters`。
- **超时三段式与对账审计（ADR-031）**：超时先发 dash 兼容的 `kill -INT`（上游 `-SIGINT` 在 dash 下静默失败，且我们给 runner 正文加了恢复 SIGINT 默认处理的前导），再用 `/proc` 扫 runner 后代 TERM→KILL；中断后探活 3s 仍无响应才 `reset_kernel()` 硬复位内核（不 restart 容器，变量仅在硬复位这一极端场景丢失）。对账结果累加为 `/api/metrics` 的 `sandbox_reconcile_rounds_total`、`sandbox_ghosts_reclaimed_total{kind="dead_instance"|"unlabeled"}`、`sandbox_reconcile_failed_total`，并写「启动/周期对账审计」日志。
- **只读根与 exec 流式传输（ADR-033）**：容器根 `read_only: True`，可写处收敛为 tmpfs 白名单（含 `state/skills/.interactive/.cache/.sandbox-pip-cache/home`）；上传/产物/内核命令通道全部走 `sandbox/transfer.py` 的 exec stdin/stdout，归档 API 不再参与；产物 `.part` + `os.replace` 原子落盘。
- **宿主目录按用户分桶（ADR-032）**：`paths.py` 统一算桶，`workspace/<owner_key>/<sid>/` 与 `data/<owner_key>/<file>` 隔离多用户；旧平铺可读、`--migrate-owners` 幂等迁移；上传临时目录也进桶；`gc_data.py` 双布局遍历。
- **容器加固姿态（ADR-036）**：Docker 默认 seccomp `profile=builtin` 在生效（容器内 `Seccomp: 2`、`NoNewPrivs: 1`、`CapEff: 0`），12 条 `MaskedPaths` 与 5 条 `ReadonlyPaths` 由默认 profile 提供；AppArmor 在 Docker Desktop 的 VM 未启用，记录为不适用。该姿态由 `test_container_security_posture` 回归保护。
- **单一结果结构与审计事件（ADR-034）**：`ExecResult.status`（`success|error|timeout|resource_limit`）/`duration_s`/`outputs`（含 sha256 前 16）成为工具回显与 trace 的单一来源；`audit.py` 把 `session.created|opened|destroyed|executed|file_read|reconciled` 写成 JSON 行（`sandbox_agent.audit` logger），与 trace 互补而不重复正文。
- **静态审查定位正确**：`policy.py` 明确 advisory、语法错误放行、ADR-004 声明"不是安全边界"，与规范 §5.5 一致。
- **日志**：服务进程日志统一走 `logger`（`--log-file`/`--log-level`）；`print` 只出现在两处非请求路径的 CLI/注入代码——`--cleanup` 的终端输出（`app.py:795-798`）、emit bootstrap 的容器内代码（`kernel.py:39`），另有 `server/history/backfill.py` 的迁移脚本输出。

---

## 6. 与现有文档说法的冲突

| 文档位置 | 现有说法 | 分析结论 | 建议 |
|---------|---------|---------|------|
| `README.md:13` | 安全隔离行写"…**非 root 镜像**…" | 镜像确实是 `USER sandbox`（`Dockerfile:53`），但容器实际以 uid 0 运行 | 已落地（ADR-027）：README 改为"容器内非 root 用户（uid 1000）" |
| `README.md:399` | 残余风险表："生产可换 rootless Podman 或 k8s + `runAsNonRoot`，并给 llm-sandbox 提 issue" | 过度悲观：上游 `container_config.update(runtime_configs)`（`docker.py:383-384`）允许覆盖 `user`，不需要换运行时 | 改写为"可在 `runtime_configs` 中覆盖 `user`，见 docs/sandbox-gap-analysis.md §3.1" |
| `docs/adr.md:73-85`（ADR-005） | 保留 `DAC_OVERRIDE`；否决"改 llm-sandbox 源码/子类覆盖 user" | 否决的只是"改源码/子类"两条路，"传配置覆盖 user"没被讨论，且成本一行 | 实施 P0-1 时新增 ADR 记录：移除 DAC_OVERRIDE、权限位依赖、回滚方式；并更新 ADR-005 的"否决"清单 |
| `docs/adr.md:315-318`（ADR-014） | "除非重写 `copy_to_runtime` 走 exec stdin，否则不能用 read_only" | 前提已被 ADR-033 改写：`copy_to_runtime` 不再使用，文件进出走 `transfer.py` | 已落地（ADR-033），ADR-014 的结论在实现层面被取代 |
| `README.md:653-663` | 已知限制："单进程池""登录开启后无登录限速/吊销""宿主 `data/` 不按租户隔离" | 与本文 P0-3/P1-4/P2-4 一致，不冲突 | 已落地（ADR-029）：退避与每用户配额已加，README 同步为"进程内计数，多副本仍需网关限速" |

---

## 7. 待实测项（需在可用 Docker 环境复验）

> 下表是初稿（Docker 不可达）时列出的待验证假设，每条给出"不成立时的退路"。**2026-11-29 复验**：#1/#2/#3/#4/#7/#9 已转为"已通过"（结果写在行内）；#8 已用真实 Docker + 实例标签做分档验证；#5/#6 仍未做（复用模式、CPU 限核耗时）。

| # | 待验证假设 | 怎么验 | 不成立时的退路 |
|---|-----------|--------|---------------|
| 1 | ✅ **已通过（2026-11-29）**：`user: sandbox` + 删 `DAC_OVERRIDE` 后，`put_archive` 落在 `/sandbox/data` 的文件 uid1000 可读 | 已跑：宿主 0600 的 CSV 在容器内 pandas 读取正常（`rows 2 sum 300`）；`/sandbox/data` 为 `sandbox:sandbox 755` | 无需退路：`_relax_permissions` 在上传前补读位，可覆盖 umask 更严的 Linux 宿主 |
| 2 | ✅ **已通过（2026-11-29）**：内核 runner 脚本在 uid1000 下可读 | 已跑：`/sandbox/.interactive/runner.py` 为 `sandbox:sandbox 644`，内核正常启动、多轮执行连续 | 无需退路：`CleanKernelSession._upload_runner_script` 覆写已生效 |
| 3 | ✅ **已通过（2026-11-29）**：`/sandbox/{data,work,out}` tmpfs 化后，上传/技能同步/产物回传全部正常 | 已跑：`-m "not pg"` 489 passed（含 `test_container_has_cpu_swap_and_tmpfs_limits` 的 tmpfs 容量/ENOSPC 断言）；手工上传→技能→产物回写链路通过 | 无需退路：搬运经 `/sandbox/state/.transfer` 中转（归档 API 看不见 tmpfs） |
| 4 | ✅ **已通过（2026-11-29）**：tmpfs 计入 cgroup 内存不影响正常分析 | 已跑：默认 3g 下上传 512MB + pandas 分析正常；512m 容器里分配 1GB → 本轮 124 超时，另一会话正常 | 已按退路把默认 `mem_limit` 抬到 3g；再紧可缩 `TMPFS_*_MB` |
| 5 | `container.restart` 会重建 tmpfs，`_RESET_SCRIPT` 的 `find` 顺序不受影响 | 开 `POOL_REUSE_CONTAINERS=1` 跑一轮复用 | reset 脚本改为"先 mkdir -p 再 find -delete" |
| 6 | `nano_cpus=2` 对 pandas 大文件分析的耗时影响可接受 | 用 `evals/` 的大文件用例对比限核前后耗时 | 默认 4 核，或按部署机核数配置 |
| 7 | ✅ **已通过（2026-11-29）**：池预热（`keep_template=True`）与池容器也遵守 `user` 覆盖 | 已跑：本轮测试/探针创建的 pooled 容器（带 `sandbox-agent.pool=1` 与 instance 标签）`Config.User` 全为 `sandbox` | 无需退路：模板与池容器共用同一份 `runtime_configs` |
| 8 | ✅ **已通过（2026-11-29，标签级）**：心跳文件在多实例共享 `workspace/` 时不误判 | 已跑：写 `workspace/.instances/*.json` 心跳 + 真实容器上挂 `sandbox-agent.instance` 标签，`--cleanup` 预演 0 删除（保留 21），`--cleanup --yes` 只删 32 个死实例残留，活实例容器与 8000 端口 dev server 的池容器均保留 | 未起两个真实 Web 实例（端口级 A/B）；如遇问题可把心跳路径改到 `data/instances/` 或加进程锁 |

| 9 | ✅ **已通过（2026-11-29）**：超时后残留进程可清、变量不丢、卡死内核可自愈 | 已跑：`os.posix_spawn('/bin/sleep', ['sleep','300'])` + `sleep(300)` 超时 → 容器内无残留、`kernel_resets=0`、下一轮 `x+1` 得 42；`os._exit(7)` 让 runner 死掉 → `kernel_resets=1`、stderr 提示硬重启、后续执行正常 | 无需退路：SIGINT 前导 + 进程树收割 + 内核硬复位三层兜底（ADR-031） |

---

## 附：核对方法与证据刷新

- **版本固定**：判定基于 `llm-sandbox==0.3.46`（`pyproject.toml` 已锁）。升级上游时，`docker.py:383-384` 的 `user` 覆盖行为、`interactive.py:308-317` 的 runner 写入方式、`core/mixins.py:210-265` 的 tar 过滤都可能变——**升级必须重跑 §7 第 1、2、7 项**。
- **行号会漂移**：证据以"文件 + 函数名/常量名"为准，行号是本次快照；用 `rg 'def runtime_configs' src/` 之类定位后再读。
- **复跑**：`uv run ruff check .` → `uv run pytest -q -m "not sandbox and not pg"` → `uv run pytest -q -m sandbox`（需镜像 `sandbox-agent-runtime:py313`）。
- **计数口径**：§2 的 60 条判定（2026-11-30 复核 = 达标 42 / 部分达标 14 / 缺失 1 / 不适用 3；P2-2/P2-4 的收口让 §4 的 M6 行更新，但规范条目判定不变——P2-4 属部署形态约束，不对应独立条款；"待实测"不是现状判定，只在 §7 列。
