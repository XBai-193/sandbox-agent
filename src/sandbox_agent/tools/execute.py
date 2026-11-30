"""执行工具：把模型写的代码送进沙箱，并把结果整理成模型能读懂的回显。

工具描述（ACI）按"何时用 / 何时不用 / 环境事实 / 约定"四段写：
模型看不到容器内部，接口描述就是它的全部世界模型。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated

from langchain_core.tools import tool

from ..sandbox.runtime import ExecResult, SandboxRuntime
from ..text import strip_ansi, truncate

if TYPE_CHECKING:
    from ..config import Settings

EXEC_DESCRIPTION = """\
在隔离的 Docker 沙箱中执行 Python 代码，返回 stdout / stderr / 产物文件。数据计算、清洗、\
聚合、建模、绘图都必须走这里，不要心算或编造数字。

何时使用：
- 需要读取 /sandbox/data 下的数据文件做统计、清洗、透视、建模、画图时；
- 需要精确计算（求和、占比、同比、分位数、相关性）时。

何时不要使用：纯概念解释、无需计算的文字组织。

环境事实（已固定，不要试图改变）：
- Python 3.13；已装 pandas、numpy、openpyxl、xlsxwriter、matplotlib、pyarrow、scipy、tabulate。
- 工作目录 /sandbox；输入数据在 /sandbox/data；中间文件写 /sandbox/work；
  需要交付给用户的文件（图表、导出表）必须写到 /sandbox/out，系统会自动回传到本机。
- 容器完全断网、禁止 pip 安装、禁止子进程与系统命令。
- **容器内没有数据库客户端**：库里的数据必须先用 `ch_export_query` 导出成 parquet 到 /sandbox/data，
  再用 pandas 读；不要在代码里 import 任何数据库驱动。
- 单次执行超时 90 秒；**变量在同一会话多轮之间保留**，可以直接用上一轮定义的 df。

约定：
0. **需要让宿主精确记住某个计算结果时用 `emit(名字, 值)`**，例如
   `emit("total", df['销售额'].sum())`。它会把「名字 = 值」列在回显里并写入轨迹；
   `值` 必须由代码算出，不要手写常量。回答里可用 `[[名字]]` 引用（名字用英文小写下划线）。
1. 必须用 print() 输出关键结果——不打印就等于没算。
2. 大表先探路：df.shape / df.dtypes / df.head()，再决定聚合方式，避免超时。
3. 出错后读 traceback 定位最后一行，改完再跑；不要原样重试同一段代码。
4. 交互图先把聚合结果写成 `/sandbox/work/xxx.chart.request.json`，再用
   `run_skill_script(skill="ai-to-echarts", script="chart.py", ...)` 编译；不要手写
   `/sandbox/out/*.chart.json`。只有箱线图/热力图/多子图/3D 或点数超限时才用 matplotlib 存 PNG。
"""


def render_result(result: ExecResult, max_chars: int) -> str:
    """把执行结果渲染成稳定的文本协议，模型和人都能读。"""
    if result.blocked:
        return result.stderr.strip()

    status = {
        0: "成功",
        124: "超时",
        125: "沙箱不可用",
        126: "被安全策略拦截",
    }.get(result.exit_code, f"失败(exit={result.exit_code})")
    # status 与 duration_s 是规范 §8 的结构化字段，文本协议里也带上：
    # 模型据此决定"重试/换写法"，评估脚本据此不用再解析中文。
    # getattr 兜底：测试与外部调用可能只构造 ExecResult 的子集。
    duration_s = getattr(result, "duration_s", result.duration_ms / 1000.0)
    status_name = getattr(result, "status", "")
    header = (
        f"[执行 #{result.exec_id}] {status} · {duration_s:.1f}s"
        f" · exit={result.exit_code}"
        + (f" · status={status_name}" if status_name else "")
    )

    parts: list[str] = [header]

    stdout = strip_ansi(result.stdout)
    stderr = strip_ansi(result.stderr)

    if stdout.strip():
        body, omitted = truncate(stdout.rstrip(), max_chars, keep="head")
        parts.append("── stdout ──")
        parts.append(body)
        if omitted:
            parts.append(f"（stdout 已截断，省略 {omitted} 字符）")
    elif result.exit_code == 0:
        parts.append("── stdout ──")
        parts.append("（无输出）如需查看结果，请显式 print()；存储型结果可写入 /sandbox/out。")

    if stderr.strip():
        # traceback 的关键信息在末尾，保留尾部
        body, omitted = truncate(stderr.rstrip(), max_chars // 2, keep="tail")
        parts.append("── stderr ──")
        parts.append(body)
        if omitted:
            parts.append(f"（stderr 已截断，省略 {omitted} 字符）")

    # getattr 兜底：测试与外部调用可能只构造 ExecResult 的子集
    if getattr(result, "emits", None):
        parts.append("── 已登记结果（回答里可用 [[名字]] 引用）──")
        for key, value in result.emits:
            parts.append(f"- {key} = {value}")

    if result.artifacts:
        parts.append("── 产物（已回传到本机）──")
        for artifact in result.artifacts:
            size_kb = artifact.size_bytes / 1024
            label = "交互图表" if artifact.kind == "chart" else "文件"
            # 直接把正文引用写法给出来：模型不必记住占位符语法，照抄即可，
            # 图才会落在它对应的那段结论后面，而不是被堆到回答末尾。
            cite = (
                f"（正文引用：[[chart:{artifact.name}]]）"
                if artifact.kind in {"chart", "image"}
                else ""
            )
            parts.append(
                f"- [{label}] {artifact.name} · {size_kb:.1f} KB → {artifact.local_path}{cite}"
            )

    if result.charts:
        parts.append("── 交互图表（前端已可渲染）──")
        for chart in result.charts:
            parts.append(f"- {chart.title} · {chart.points} 个数据点")

    if result.chart_errors:
        parts.append("── 图表被拒（按提示改完再写一次）──")
        for error in result.chart_errors:
            parts.append(f"- {error}")

    if result.note:
        parts.append(f"── 说明 ──\n{result.note}")

    if result.recovered:
        parts.append("── 注意 ──\n容器曾异常并已重建，之前的 Python 变量已丢失；请重新读取数据文件，不要假设旧变量仍存在。")

    if result.findings:
        rules = ", ".join(sorted({f.rule for f in result.findings}))
        parts.append(f"（静态审查提示：{rules}；仅提示，不影响执行）")

    if result.exit_code != 0 and not result.timed_out:
        parts.append("── 下一步 ──\n读上面的 traceback，定位到具体行后修改；若同一错误已出现两次，换一种实现思路。")

    return "\n".join(parts)


def build_execute_tool(runtime: SandboxRuntime, settings: Settings):
    @tool("run_python", description=EXEC_DESCRIPTION)
    def run_python(
        code: Annotated[str, "要执行的完整 Python 代码，必须包含 print 语句"],
        purpose: Annotated[str, "一句话说明这段代码要回答什么问题，便于审计"] = "",
    ) -> str:
        result = runtime.execute(code, purpose=purpose)
        return render_result(result, settings.max_output_chars)

    return run_python
