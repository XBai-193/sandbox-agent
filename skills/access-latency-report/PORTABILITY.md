# 移植指南：把本技能装到别的 Agent

## 一句话结论

**能复用，但要改 3 处。** 计算逻辑（`scripts/latency_report.py`）与宿主完全无关，
`SKILL.md` 里也只剩「执行方式 / 数据路径 / 图表交付」三类宿主相关表述，
它们都已经在正文里写成"按宿主选一种"，所以**大多数情况下不用改文件，只要在提示里选对模式**。

---

## 分层可移植性

| 层 | 文件 | 可移植性 | 说明 |
| --- | --- | --- | --- |
| 计算 | `scripts/latency_report.py` | ✅ **100% 原样可用** | 纯 CLI；只依赖 pandas（仅读 xlsx/csv 时 import），JSON 场景纯标准库 |
| 口径文档 | `references/*.md` | ✅ 100% 原样可用 | 指标定义、字段映射、数据陷阱与宿主无关 |
| 技能说明 | `SKILL.md` | ⚠️ **已写成宿主无关** | 执行方式给了 A/B 两种；产物表列了三种模式 |
| 图表交付 | `--emit spec` | ⚠️ 需同级 `ai-to-echarts` | `.chart.json` 是本产品的受限 spec；脚本内部调用 `ai-to-echarts/scripts/chart.py` 编译 |
| 图表交付 | `--emit offline` | ✅ 通用 | 内联 SVG 单文件 HTML，零外部依赖 |
| 图表交付 | `--emit html` | ⚠️ 需联网 | 走 ECharts CDN |
| 前端占位符 | `[[chart:xxx.chart.json]]` | ❌ 仅 sandbox-agent | 用 `offline` 模式时正文不含它 |

---

## 装到不同宿主的做法

### 1. sandbox-agent（本产品）

无需改动。系统会自动发现 `skills/access-latency-report/`，用户输入里出现「接入时延分析」
口令时 pin 正文（其余问法一律不触发，见 `SKILL.md` 的「触发口令」一节），
模型调 `run_skill_script`，产物走 `--emit spec` 由前端渲染。`--emit spec` 会读取同级的
`skills/ai-to-echarts/scripts/chart.py`；`run_skill_script` 现在会同步全部技能，所以两份都在容器里。

### 2. Claude Code / Cursor / Codex 等有 shell 的 Agent

```bash
# 1) 把整个目录拷到宿主的技能目录（各家不同，见下）
# 2) 让 Agent 直接跑脚本，不要用 spec 模式
python skills/access-latency-report/scripts/latency_report.py \
  --input data/ntn1.json data/ntn2.json data/ntn3.json data/ntn4.json data/ntn5.json \
  --emit offline --out out/latency_report.html --title "ntn 接入时延分析"
```

技能目录位置参考：

| 宿主 | 用户级目录 | 项目级目录 |
| --- | --- | --- |
| Claude Code | `~/.claude/skills/` | `<repo>/.claude/skills/` |
| WorkBuddy | `~/.workbuddy/skills/` | `<repo>/.workbuddy/skills/` |
| Cursor / Codex / 其他 Agent Skills 兼容实现 | 见各家文档 | 见各家文档 |

> 共同点是**目录名必须等于 `SKILL.md` 的 `name`**（这里是 `access-latency-report`），
> 且 `SKILL.md` 首字符必须是 `---`。这两条不满足时，多数宿主会静默不加载。

### 3. 直接当 Python 脚本用（没有 Agent，只有命令行）

```bash
python latency_report.py --input 某批次.xlsx --emit offline --out 报告.html
```

不需要任何 Agent。这是排查"到底是技能机制的问题还是脚本的问题"最快的办法。

### 4. 装到 WorkBuddy（个人 skill）

```bash
mkdir -p ~/.workbuddy/skills
cp -r skills/access-latency-report ~/.workbuddy/skills/
```

重启会话后技能列表里会出现。WorkBuddy 没有 `run_skill_script`，模型会走 B 方案（shell 跑脚本）。

---

## 必须替换的三处

### ① 数据路径

`SKILL.md` 正文里已改为"路径原样传给 `--input`"，不再写死 `/sandbox/data`。
如果你的宿主路径固定，可以自己加一句约定，例如：

```markdown
本环境的用户上传文件在 `~/uploads/`，`--input` 用该目录下的绝对路径。
```

### ② 执行方式

- 宿主有 `run_skill_script` → 用它（A 方案）
- 否则 → `python <技能目录>/scripts/latency_report.py ...`（B 方案）

`SKILL.md` 两种都写了，模型会按可用工具自己选。若你的宿主只有特定工具，
可以删掉不适用的一节，减少模型犹豫。

### ③ 图表交付

| 场景 | 用哪个 |
| --- | --- |
| 通用、要能发给人、可能断网 | `--emit offline`（推荐） |
| 宿主认 `.chart.json` | `--emit spec`（需同级 `ai-to-echarts`） |
| 确定有网、想要交互图（hover/tooltip） | `--emit html` |

---

## 不需要改的部分（常见误解）

- **不用改 frontmatter**：`name` / `description` / `license` / `compatibility` / `metadata`
  都是 Agent Skills 规范字段。`metadata.keywords` 是自定义字段，规范允许自由扩展；
  别的宿主不读它也不影响加载（只是失去"关键词自动命中"这一层兜底）。
- **不用改脚本的 import**：只有 `pandas` 是外部依赖，且只在读 xlsx/csv/parquet 时才 import。
  纯 JSON 输入连 pandas 都不需要。
- **不用改口径**：`references/metrics.md` 里的阈值、分档、主因规则是业务定义，与平台无关。

---

## 目标环境需要什么

| 项 | 要求 |
| --- | --- |
| Python | 3.11+（用了 `X \| None` 与 `dataclass(slots=True)`） |
| 依赖 | **JSON 输入零依赖**；xlsx/csv 需 `pandas`（xlsx 另需 `openpyxl`；parquet 需 `pyarrow`）；`--emit spec` 需同级 `ai-to-echarts` |
| 网络 | **不需要**（`--emit offline` 模式零外部资源） |
| 磁盘 | 单次运行产物 < 100 KB（HTML 约 12 KB + 可选 md） |

> 实测：宿主默认 python（如 WorkBuddy 的 managed 3.13）没有 pandas，但跑 JSON 输入完全正常。
> 读 Excel 才需要换解释器——用项目 `.venv/Scripts/python.exe`（Windows）或 `.venv/bin/python`。
> 脚本对缺失依赖给了可操作的报错，不会只抛 traceback。

自检命令（确认环境够用）：

```bash
python latency_report.py --input 任意样本.json --emit offline --out /tmp/t.html
```

跑通即环境 OK。若输入是表格且报 `ModuleNotFoundError: pandas`，
`pip install pandas openpyxl` 即可（纯 JSON 数据可跳过）。

---

## 回归验收

脚本自带基线断言，换环境后跑一次就知道口径有没有跑偏：

```bash
python scripts/verify_baseline.py          # 只验本地样本
python scripts/verify_baseline.py --ch     # 额外验 ClickHouse 自洽性
```

期望（`data/ntn1..5.json`）：999 尝试 / 986 成功 / 13 失败 / 98.7%，
分档 442·259·285，均值 897.1s，高时延 544，主因 226/171/138/9。

> `verify_baseline.py` 默认去 `../../data/` 找样本，换环境时要么把样本放到同级 `data/`，
> 要么直接忽略它（它只是回归工具，不影响主脚本）。

---

## 已知的不通用之处

1. **`[[chart:]]` 占位符**：sandbox-agent 独有。用 `offline` 模式时正文不含它，无影响。
2. **`.chart.json` 的 7 字段限制**：那是本产品的校验规则，`offline` 模式不涉及。
3. **`main()` 入口约定**：sandbox-agent 用 `runpy.run_path(run_name='skill_main')` 并显式调 `main()`，
   所以 `if __name__ == "__main__":` 不会触发。脚本已按此写好（同时保留 `__main__` 分支），
   两种宿主都能跑。
4. **中文文案**：报告正文是中文。要给英文用户，改 `build_report` / `OFFLINE_TEMPLATE` 里的字符串即可。
