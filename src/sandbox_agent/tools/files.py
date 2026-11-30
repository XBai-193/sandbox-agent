"""数据文件工具：清单与结构探察。

``inspect_data_file`` 刻意放在宿主机执行（不经过 LLM、不经过沙箱）：
它只是"看一眼表结构"，用确定性的代码比让模型写 pandas 更省一次往返，
也不会因为模型写错 sheet 名而误导后续分析。真正的计算仍然全部在沙箱里。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING, Annotated

import pandas as pd
from langchain_core.tools import tool

from ..audit import audit_event
from ..ingest import ALLOWED_SUFFIXES, safe_name
from ..sandbox.runtime import SandboxUnavailable
from ..text import truncate

if TYPE_CHECKING:
    from ..session import Session

LIST_DESCRIPTION = """\
列出沙箱内的文件：/sandbox/data（用户上传的原始数据）、/sandbox/work（中间文件）、\
/sandbox/out（已回传到本机的交付产物）。

在开始分析前先调用一次，确认文件名与大小；用户说"刚才那个文件"时也用它核对。
"""

INSPECT_DESCRIPTION = """\
在不执行代码的情况下查看一个已上传文件的结构：工作表、列名、类型、前几行、缺失情况。\
用于决定后续怎么读、怎么聚合。只支持用户上传过的文件（CSV/TSV/Excel/JSON/JSONL），\
派生数据请用 run_python 检查。

参数 filename 用 list_data_files 返回的文件名（可以带 /sandbox/data/ 前缀）。
"""

_MAX_PREVIEW_ROWS = 5
_MAX_SHEETS = 6
_READ_ENCODINGS = ("utf-8-sig", "utf-8", "gbk")


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{value:.1f} GB"


def format_listing(raw: str) -> str:
    if not raw.strip():
        return (
            "（沙箱内暂无文件）\n"
            "请先请用户上传数据文件（支持 CSV/TSV/XLSX/XLS/JSON/JSONL/Parquet），"
            "或直接在 run_python 里用 pandas 构造数据。"
        )

    groups: dict[str, list[str]] = {"/sandbox/data": [], "/sandbox/work": [], "/sandbox/out": []}
    for line in raw.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        path, size_text, mtime = parts
        try:
            size = _human(int(size_text))
        except ValueError:
            size = size_text
        for prefix in groups:
            if path.startswith(prefix + "/"):
                groups[prefix].append(f"  - {Path(path).name} · {size} · {mtime}")
                break

    labels = {
        "/sandbox/data": "输入数据 /sandbox/data",
        "/sandbox/work": "中间文件 /sandbox/work",
        "/sandbox/out": "交付产物 /sandbox/out",
    }
    chunks = []
    for prefix, items in groups.items():
        chunks.append(f"{labels[prefix]}（{len(items)} 个）")
        chunks.extend(items or ["  （空）"])
    return "\n".join(chunks)


def _read_csv_preview(path: Path, sep: str | None) -> str:
    last_error: Exception | None = None
    for encoding in _READ_ENCODINGS:
        try:
            frame = pd.read_csv(path, nrows=200, sep=sep, encoding=encoding, low_memory=False)
            break
        except UnicodeDecodeError as exc:
            last_error = exc
        except Exception as exc:  # noqa: BLE001 - 解析失败要原样告诉模型
            return f"读取失败：{type(exc).__name__}: {exc}\n建议改用 run_python 自行 pd.read_csv 并捕获异常。"
    else:
        return f"无法解码文件（尝试 {', '.join(_READ_ENCODINGS)} 均失败）：{last_error}"

    lines = [
        f"格式：分隔文本（encoding={encoding}，预览前 200 行）",
        f"列（{len(frame.columns)}）：{', '.join(map(str, frame.columns))}",
        "类型：" + ", ".join(f"{c}={t}" for c, t in frame.dtypes.items()),
        f"缺失：{int(frame.isna().sum().sum())} 个（仅统计预览行）",
        "前几行：",
        frame.head(_MAX_PREVIEW_ROWS).to_string(max_colwidth=28),
        "提示：总行数请用 run_python 里 len(df) 统计。",
    ]
    return "\n".join(lines)


def _read_excel_preview(path: Path) -> str:
    workbook = pd.ExcelFile(path, engine="openpyxl")
    sheets = workbook.sheet_names[:_MAX_SHEETS]
    lines = [f"格式：Excel，工作表 {len(workbook.sheet_names)} 个：{', '.join(workbook.sheet_names)}"]
    if len(workbook.sheet_names) > _MAX_SHEETS:
        lines.append(f"（仅预览前 {_MAX_SHEETS} 个）")
    for sheet in sheets:
        frame = workbook.parse(sheet, nrows=200)
        lines.append(f"\n— 工作表「{sheet}」：{len(frame.columns)} 列")
        lines.append(f"  列：{', '.join(map(str, frame.columns))}")
        lines.append("  类型：" + ", ".join(f"{c}={t}" for c, t in frame.dtypes.items()))
        lines.append(frame.head(_MAX_PREVIEW_ROWS).to_string(max_colwidth=24))
    lines.append("\n提示：总行数请用 run_python 里 len(df) 统计。")
    return "\n".join(lines)


def _read_json_preview(path: Path, lines_mode: bool) -> str:
    if lines_mode:
        rows = []
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for index, line in enumerate(handle):
                if index >= 200:
                    break
                if line.strip():
                    rows.append(json.loads(line))
        frame = pd.DataFrame(rows)
        return "\n".join(
            [
                "格式：JSON Lines（每行一个对象，预览前 200 行）",
                f"列（{len(frame.columns)}）：{', '.join(map(str, frame.columns))}",
                frame.head(_MAX_PREVIEW_ROWS).to_string(max_colwidth=28),
                "提示：总行数请用 run_python 统计。",
            ]
        )

    payload = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    if isinstance(payload, list):
        frame = pd.DataFrame(payload[:200])
        return "\n".join(
            [
                f"格式：JSON 数组，元素 {len(payload)} 个（预览前 200 个）",
                f"列（{len(frame.columns)}）：{', '.join(map(str, frame.columns))}",
                frame.head(_MAX_PREVIEW_ROWS).to_string(max_colwidth=28),
            ]
        )
    if isinstance(payload, dict):
        lines = [f"格式：JSON 对象，顶层键 {len(payload)} 个"]
        for key, value in list(payload.items())[:30]:
            kind = type(value).__name__
            if isinstance(value, list):
                lines.append(f"- {key}: list[{len(value)}]")
            elif isinstance(value, dict):
                lines.append(f"- {key}: dict(keys={list(value)[:8]})")
            else:
                preview, _ = truncate(str(value), 60)
                lines.append(f"- {key}: {kind} = {preview}")
        lines.append("提示：嵌套结构建议用 run_python + json_normalize 展平。")
        return "\n".join(lines)
    return f"格式：JSON 标量（{type(payload).__name__}），无表格结构。"


def build_file_tools(session: Session):
    @tool("list_data_files", description=LIST_DESCRIPTION)
    def list_data_files() -> str:
        try:
            listing = format_listing(session.runtime.list_files())
        except SandboxUnavailable as exc:
            # 工具层必须返回文本：异常逃出 ToolNode 会直接中断整轮对话
            return (
                f"读取沙箱文件列表失败：{exc}\n"
                "容器恢复后已上传文件会自动重放；请稍后重试，若持续失败请检查 Docker。"
            )
        missing = [
            name
            for name, item in session.uploads.items()
            if not getattr(item, "available", True)
        ]
        if missing:
            listing += (
                "\n\n注意：以下已登记文件在服务器上已丢失，当前无法读取；"
                "请告诉用户需要重新上传：" + "、".join(missing)
            )
        return listing

    @tool("inspect_data_file", description=INSPECT_DESCRIPTION)
    def inspect_data_file(
        filename: Annotated[str, "文件名，如 sales_2024.xlsx 或 /sandbox/data/sales_2024.xlsx"],
    ) -> str:
        name = safe_name(Path(filename).name)
        staged = session.uploads.get(name)
        if staged is None:
            available = ", ".join(session.uploads) or "（无）"
            return (
                f"未找到已上传文件「{name}」。已上传：{available}\n"
                "如果是 run_python 生成的派生文件，请直接用 pandas 读取检查。"
            )

        suffix = staged.suffix
        if suffix not in ALLOWED_SUFFIXES:
            return f"不支持预览 {suffix} 类型，请用 run_python 读取。"

        try:
            if suffix in {".csv", ".tsv"}:
                body = _read_csv_preview(staged.host_path, "\t" if suffix == ".tsv" else None)
            elif suffix in {".xlsx", ".xls"}:
                body = _read_excel_preview(staged.host_path)
            elif suffix in {".json", ".jsonl"}:
                body = _read_json_preview(staged.host_path, lines_mode=suffix == ".jsonl")
            else:
                return f"{suffix} 为列式格式，请在 run_python 中用 pd.read_parquet 检查。"
        except Exception as exc:  # noqa: BLE001 - 预览失败不应中断对话
            return (
                f"预览失败（{type(exc).__name__}: {exc}）。\n"
                "建议改用 run_python 读取：先 pd.read_excel(..., sheet_name=None) 看结构。"
            )

        audit_event(
            "file_read",
            session_id=session.session_id,
            name=staged.name,
            bytes=staged.size_bytes,
            kind=suffix,
            via="inspect_data_file",
        )
        return f"文件：{staged.name} · {staged.size_human}\n{body}"

    return [list_data_files, inspect_data_file]
