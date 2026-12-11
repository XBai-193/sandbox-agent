# AGENTS.md

数据分析智能体：在可丢弃的 Docker 沙箱里执行模型写的 Python，完成 Excel/JSON 分析与交互图表。
本文件是**索引**，写给人或 agent 看；细节在 README 与 ADR，不在此重复。

指令分层：本文件（索引 + 硬约束，≤100 行）→ `README.md`（人类百科，可长）→ `docs/adr.md`（决策与代价）→ 本地记忆目录 `.workbuddy`（已 gitignore，不入库）。

## 快速定位

| 我要做什么 | 先看 |
|---|---|
| 理解架构 / 安全模型 | `README.md` §1、§6 |
| 改提示词与回答规范 | `src/sandbox_agent/prompts.py` |
| 改工具（ACI） | `src/sandbox_agent/tools/`，先读 ADR-003 |
| 新增技能 | `README.md` §11.1，技能放 `skills/` |
| 改沙箱 / 容器池 | `src/sandbox_agent/sandbox/`，先读 ADR-001/013/014/025 |
| 改数据库接入（MCP 网关） | `src/sandbox_agent/clickhouse/`，先读 ADR-026 |
| 改数字校验 / 占位符回填 | `src/sandbox_agent/verify.py`，ADR-017/018 |
| 改截断续写 / 输出上限 | `src/sandbox_agent/runner.py` 的 `continue_if_truncated`，ADR-019 |
| 改思考内容展示 | `src/sandbox_agent/agent.py` 的 `ReasoningChatModel`，ADR-020 |
| 改轨迹字段 | `src/sandbox_agent/runner.py` 的 `record_turn`，ADR-016 |
| 改会话列表 / 历史落盘 / 刷新回看 | `src/sandbox_agent/server/store.py`，先读 ADR-022/037 |
| 改历史存储后端 / 上下文 | `src/sandbox_agent/server/history/`，先读 ADR-023 |
| 改登录 / 用户 / 会话归属 | `src/sandbox_agent/server/auth.py`，先读 ADR-024 |
| 查历史决策 | `docs/adr.md` |

## 硬约束（违反会静默坏掉）

1. **工具面固定**：`run_python`、`list_data_files`、`inspect_data_file`、`read_file`、`run_skill_script`，外加可选 `ch_list_tables`、`ch_query`、`ch_export_query`（后三个经 MCP 网关 db-hub-mcp 取数，只读由 `src/sandbox_agent/clickhouse/guard.py` 兜底，ADR-026）。加工具前先读 ADR-003。
2. **只用 `SkillsMiddleware`**，不要换成 `create_deep_agent`；装配入口在 `src/sandbox_agent/skills.py`（ADR-015）。
3. **技能是数据**：`skills/<技能名>/SKILL.md`，目录名必须等于 frontmatter 的 `name`；脚本必须暴露 `main()`——包装层用 `runpy.run_path(..., run_name="skill_main")` 调用，`if __name__ == "__main__"` 不会触发。
4. **值由代码算出、模型只起名字**：核心数字走 `emit()` 登记 + `[[名字]]` 引用，由 `verify.py` 回填并交叉核对。不要改成让模型手写数字（ADR-018）。
5. **`policy.py` 不是安全边界**（ADR-004）：它是执行前的 AST 审查，真正的边界是容器。别在它上面堆安全功能。
6. **沙箱路径固定**：`/sandbox/data` 输入、`/sandbox/work` 中间、`/sandbox/out` 交付；容器断网，没有数据库客户端。
7. **测试里 `Settings` 必须显式传 `skills_dir`**（指向 tmp_path），否则单测会读到仓库里真实的技能目录。
8. **不要删本地记忆目录**：`.workbuddy` 已被 gitignore，属于会话记忆与技能缓存。
9. **上下文只由 checkpointer 提供**：每轮只给 `agent.invoke` 发增量消息（本轮提问、续写/返工提示），
   不要再手工拼全量 `messages`；裁剪用 `RemoveMessage` 按 id 删，且待删 id 必须先与当前 state 求交
   （指向不存在的 id 会抛 `ValueError`）。见 ADR-023。

## 验证（提交前必须全绿）

```bash
uv run ruff check .                                # 风格与导入
uv run pytest -q -m "not sandbox and not pg"       # 474 个，约 20 秒，无外部依赖
uv run pytest -q -m sandbox                        # 13 个，需要 Docker 与已构建镜像
uv run pytest -q -m pg                             # 19 个，需要 PostgreSQL（见下）
SANDBOX_AGENT_MCP_LIVE=1 uv run pytest -q -m mcp   # 6 个，需要本机 db-hub-mcp 网关
```

pg 用例要 `SANDBOX_AGENT_TEST_PG_DSN`，不设会自动 skip；**库名必须含 `test`**
（fixture 会整表清空，指向开发库等于删数据）：
`docker compose -f docker/compose.yaml --profile db up -d --wait` 起库，宿主 5432 常被本机
原生 PG 占用，容器固定映射到 5433；测试库先 `CREATE DATABASE sandbox_agent_test`。

技能口径回归（access-latency-report）：`skills/access-latency-report/scripts/verify_baseline.py`。
CI 见 `.github/workflows/ci.yml`，只跑 ruff 与默认用例（`-m` 那三条要外部服务）；
AGENTS.md 的引用路径由 `tests/test_agents_md.py` 守住。

## 本机环境

- Windows：`uv sync` 前先停 `sandbox-agent-web`（占用 `.venv` 内 exe，报 os error 32）。
- 系统设置了 HTTP 代理；访问本机/内网服务需绕过（curl 用 `--noproxy '*'`）。
- 沙箱镜像构建：`bash scripts/build_image.sh`（Windows 用同名 .ps1）。

## 提交约定

- 一个改动一个提交，提交信息说明"为什么"而不是"改了什么"。
- 新增或修改技能后跑 `pytest tests/test_skills.py -q`。
- 改动沙箱层后补跑一次 sandbox 用例，不要只看单测。
