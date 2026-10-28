"""技能工具：读技能正文、跑技能自带脚本。

这两个工具的分工很明确——**口径由技能正文写死，计算由脚本写死**，
模型只剩下"读 → 跑 → 引用 SUMMARY"三件事。任何一步让它自由发挥，
"固定口径"这个产品承诺就没了。
"""

from __future__ import annotations

import shlex
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

from langchain_core.tools import tool

from ..skills import get_skill, scan_skills, skills_root
from ..text import truncate
from .execute import render_result

if TYPE_CHECKING:
    from ..session import Session

READ_FILE_DESCRIPTION = """\
读取技能目录下的文件（`/skills/...`）：技能正文 SKILL.md、references/ 下的参考、
scripts/ 下的源码。读技能正文时**必须传 `limit=1000`**，默认 100 行不够。

只接受 `/skills/` 开头的路径。**不能用来读数据文件**：
- 用户上传的数据在 `/sandbox/data`，请用 `list_data_files` / `inspect_data_file` 看结构，
  或在 `run_python` 里用 pandas 读；
- 派生数据用 `run_python` 读。
"""

RUN_SCRIPT_DESCRIPTION = """\
执行技能自带的 Python 脚本（在容器内运行，产物自动回传到 `/sandbox/out`）。

何时使用：技能正文写明了对应脚本、且用户要的就是这套固定口径的结果。
何时不要使用：只是想换个参数看一眼——那种情况应该让脚本把结果写文件，
再用 `run_python` 读，而不是改脚本。

约定：
- `skill` 用技能名，`script` 只用文件名（如 `latency_report.py`），不要带目录；
- `arguments` 是命令行参数串，按 shell 习惯加引号即可，例如
  `--input /sandbox/data/ntn1.json --emit spec --spec-dir /sandbox/out`；
- 脚本在**独立命名空间**里执行，它定义的变量不会留在内核；需要中间结果
  请让脚本写进 `/sandbox/work` 或 `/sandbox/out`；
- 脚本的 stdout 里通常有 `SUMMARY {...}`，回答里的数字必须与它一致。
"""

_MAX_READ_CHARS = 24000


def _resolve_skill_path(raw: str, root: Path) -> tuple[Path | None, str]:
    """把模型给的 ``/skills/x/SKILL.md`` 解析成宿主机路径。

    只允许 ``/skills/`` 前缀，且解析结果必须仍落在 skills 根目录内——
    这是防 ``../../`` 穿越的唯一入口，不要改成字符串拼接比较。
    """
    value = (raw or "").strip().replace("\\", "/")
    if not value:
        return None, "路径为空"
    for prefix in ("/skills/", "skills/"):
        if value.startswith(prefix):
            value = value[len(prefix) :]
            break
    else:
        return None, (
            "只能读 /skills/ 下的技能文件。数据文件请用 list_data_files / inspect_data_file，"
            "或在 run_python 里用 pandas 读。"
        )
    candidate = (root / value).resolve()
    if not candidate.is_relative_to(root):
        return None, "路径越界：只允许读技能目录内的文件"
    if not candidate.is_file():
        return None, f"文件不存在：/skills/{value}"
    return candidate, ""


def _numbered(text: str, limit: int) -> tuple[str, int, bool]:
    lines = text.splitlines()
    shown = lines[:limit]
    body = "\n".join(f"{index:>4}\t{line}" for index, line in enumerate(shown, start=1))
    return body, len(lines), len(lines) > limit


def build_skill_tools(session: Session):
    settings = session.settings
    skills = scan_skills(settings)
    if not skills:
        return []

    root = skills_root(settings)

    @tool("read_file", description=READ_FILE_DESCRIPTION)
    def read_file(
        file_path: Annotated[str, "以 /skills/ 开头的路径，如 /skills/access-latency-report/SKILL.md"],
        limit: Annotated[int, "最多返回多少行；读技能正文请传 1000"] = 1000,
    ) -> str:
        target, error = _resolve_skill_path(file_path, root)
        if target is None:
            return error
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            return f"读取失败：{type(exc).__name__}: {exc}"

        body, total, truncated = _numbered(text, max(1, int(limit)))
        relative = target.relative_to(root).as_posix()
        header = f"文件：/skills/{relative}（{total} 行）"
        if truncated:
            header += f" · 仅显示前 {limit} 行，需要更多请调大 limit"
        if len(body) > _MAX_READ_CHARS:
            body, omitted = truncate(body, _MAX_READ_CHARS, keep="head")
            header += f" · 正文过长已截断（省略 {omitted} 字符）"
        return f"{header}\n{body}"

    @tool("run_skill_script", description=RUN_SCRIPT_DESCRIPTION)
    def run_skill_script(
        skill: Annotated[str, "技能名，如 access-latency-report"],
        script: Annotated[str, "scripts/ 下的文件名，如 latency_report.py"],
        arguments: Annotated[str, "命令行参数串，可留空"] = "",
    ) -> str:
        meta = get_skill(settings, skill)
        if meta is None:
            available = ", ".join(item.name for item in scan_skills(settings)) or "（无）"
            return f"未找到技能「{skill}」。当前可用：{available}"

        target = meta.script_path(script)
        if target is None:
            available = ", ".join(meta.scripts) or "（该技能没有脚本）"
            return f"脚本不存在：{meta.name}/{script}。可用：{available}"
        if len(arguments) > 1024:
            return "参数过长（上限 1024 字符）。"

        try:
            argv = shlex.split(arguments or "")
        except ValueError as exc:
            return f"参数解析失败（引号是否配对？）：{exc}"

        # 池模式下一轮可能换了容器，技能文件也会随之消失；每次执行前补齐，幂等且只几十 KB。
        # 同步**全部**技能而不是只同步当前脚本：技能之间可能互相依赖（例如
        # access-latency-report 的 --emit spec 会调用同级 ai-to-echarts 的编译器）。
        try:
            session.ensure_runtime()
            session.runtime.sync_skills(scan_skills(settings))
        except Exception as exc:  # noqa: BLE001 - 沙箱不可用要如实回给模型
            return f"沙箱不可用，无法执行技能脚本：{type(exc).__name__}: {exc}"

        remote = f"/sandbox/skills/{meta.name}/scripts/{script}"
        result = session.runtime.execute(
            _wrapper_code(remote, argv),
            purpose=f"skill:{meta.name}/{script}",
        )
        return render_result(result, settings.max_output_chars)

    return [read_file, run_skill_script]


def _wrapper_code(remote: str, argv: list[str]) -> str:
    """生成进容器的包装代码。

    只把路径与参数以**字面量**写进去，绝不拼接脚本源码：
    - 参数逐项 ``repr`` 转义，模型传 ``"; import os; ..."`` 也只会变成一个普通字符串；
    - 用 ``run_name='skill_main'`` 而不是 ``__main__``：不劫持内核的 ``__main__``，
      避免与 IPython 的运行时对象互相干扰。代价是脚本里的 ``if __name__ == "__main__"``
      不会触发，所以这里显式调用它暴露的 ``main()``——这也是技能的约定：
      **脚本必须把入口写成可调用的 main()**。
    """
    literal = "[" + ", ".join([repr(remote), *(repr(item) for item in argv)]) + "]"
    return (
        "import runpy, sys\n"
        f"sys.argv = {literal}\n"
        "try:\n"
        f"    _ns = runpy.run_path({remote!r}, run_name='skill_main')\n"
        "    _entry = _ns.get('main')\n"
        "    if callable(_entry):\n"
        "        _code = _entry()\n"
        "        if _code:\n"
        "            print(f'[skill] 退出码={_code}')\n"
        "except SystemExit as exc:\n"
        "    print(f'[skill] 退出码={exc.code}')\n"
    )
