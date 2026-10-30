"""命令行入口：多轮 REPL + 一次性提问 + 环境自检。

刻意不引入 Web 框架：先把"能在终端里连续追问"这件事做扎实，
服务化只需复用 ``Session`` 与 ``run_turn``，不必改沙箱层。
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path
from typing import Any

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage
from pydantic import ValidationError
from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

from .agent import build_agent
from .config import Settings, load_settings
from .ingest import UploadRejected
from .runner import changed_artifacts, execute_turn, snapshot_artifacts
from .sandbox.docker_env import describe_endpoint, ensure_docker_endpoint
from .session import Session
from .tools.files import format_listing

logger = logging.getLogger(__name__)

HELP_TEXT = """\
[b]命令[/b]
  /help              显示本帮助
  /upload <路径>     上传数据文件（CSV/TSV/XLSX/XLS/JSON/JSONL/Parquet）
  /files             查看沙箱内文件清单
  /stats             查看会话与沙箱统计
  /trace             显示轨迹文件路径与最近事件
  /clear             清空对话历史（沙箱与变量保留）
  /restart           重建沙箱容器（对话保留，Python 变量丢失）
  /exit              退出（自动关闭容器）

直接输入问题即可多轮追问，例如："按月份汇总销售额并画图，再解释一下 3 月的异常。"
"""


class ToolEcho(BaseCallbackHandler):
    """把工具调用实时打到终端。

    用回调而不是流式解析：不依赖具体 provider 的 chunk 结构，
    也不会因为打印逻辑影响工具执行结果。
    """

    def __init__(self, console: Console, verbose: bool = False) -> None:
        self.console = console
        self.verbose = verbose
        self._started: dict[str, float] = {}

    def on_tool_start(self, serialized: dict[str, Any], input_str: Any, **kwargs: Any) -> None:
        name = (serialized or {}).get("name", "tool")
        self._started[str(kwargs.get("run_id") or name)] = time.perf_counter()
        if name == "run_python" and self.verbose and isinstance(input_str, dict):
            code = str(input_str.get("code", "")).strip().splitlines()
            preview = code[0][:90] if code else ""
            purpose = str(input_str.get("purpose", ""))[:60]
            self.console.print(f"[dim]  ↳ {purpose or preview}[/dim]")
        elif self.verbose:
            self.console.print(f"[dim]  ↳ {name}[/dim]")

    def on_tool_end(self, output: Any, **kwargs: Any) -> None:
        text = getattr(output, "content", output)
        if not isinstance(text, str):
            text = str(text)
        first_line = text.strip().splitlines()[0] if text.strip() else "（无返回）"
        key = str(kwargs.get("run_id") or "")
        elapsed = ""
        if key in self._started:
            elapsed = f" · {time.perf_counter() - self._started.pop(key):.2f}s"
        color = "green" if "成功" in first_line else ("yellow" if "拦截" in first_line else "red")
        self.console.print(f"[{color}]  ⚙ {first_line[:110]}[/{color}][dim]{elapsed}[/dim]")

    def on_tool_error(self, error: BaseException, **kwargs: Any) -> None:
        self.console.print(f"[red]  ⚙ 工具异常：{type(error).__name__}: {error}[/red]")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sandbox-agent",
        description="在 Docker 沙箱中运行代码的数据分析智能体",
    )
    parser.add_argument("question", nargs="*", help="直接提问（不给则进入交互模式）")
    parser.add_argument("-f", "--file", action="append", default=[], help="启动时上传的数据文件，可重复")
    parser.add_argument("--model", help="模型标识，如 openai:gpt-4o-mini / deepseek:deepseek-chat")
    parser.add_argument("--base-url", help="OpenAI 兼容网关地址")
    parser.add_argument("--image", help="沙箱镜像，默认 sandbox-agent-runtime:py313")
    parser.add_argument("--timeout", type=int, help="单次代码执行超时（秒）")
    parser.add_argument("--workspace", help="产物与会话目录，默认 ./workspace")
    parser.add_argument("--verbose", action="store_true", help="显示工具调用细节")
    parser.add_argument("--doctor", action="store_true", help="只做环境自检，不启动会话")
    return parser


def _settings_from_args(args: argparse.Namespace) -> Settings:
    overrides: dict[str, Any] = {}
    if args.model:
        overrides["model"] = args.model
    if args.base_url:
        overrides["model_base_url"] = args.base_url
    if args.image:
        overrides["image"] = args.image
    if args.timeout:
        overrides["cell_timeout_s"] = args.timeout
    if args.workspace:
        overrides["workspace_dir"] = Path(args.workspace)
    return load_settings(**overrides)


def run_doctor(settings: Settings, console: Console) -> int:
    """开跑前把"跑不起来"的原因一次性说清楚，比运行中报栈友好得多。"""
    table = Table(title="环境自检", show_lines=False)
    table.add_column("检查项", style="bold")
    table.add_column("结果")
    table.add_column("说明", style="dim")

    failures = 0

    def record(name: str, ok: bool, detail: str) -> None:
        nonlocal failures
        table.add_row(name, "[green]通过[/green]" if ok else "[red]失败[/red]", detail)
        if not ok:
            failures += 1

    def note(name: str, detail: str) -> None:
        table.add_row(name, "[dim]信息[/dim]", detail)

    note("Python 解释器", sys.executable)

    endpoint = ensure_docker_endpoint()
    record("Docker 端点", True, endpoint or describe_endpoint())

    try:
        import docker

        client = docker.from_env()
        version = client.version().get("Version", "?")
        record("Docker 守护进程", True, f"Engine {version}")
    except Exception as exc:  # noqa: BLE001
        message = str(exc)
        denied = any(token in message for token in ("拒绝访问", "Access is denied", "(5,"))
        hint = ""
        if denied:
            hint = (
                "｜疑似权限问题：解释器所在盘符不被允许访问 Docker 管道，"
                "可执行 scripts/setup_env.ps1 把 .venv 指向 C 盘"
            )
        record("Docker 守护进程", False, f"{type(exc).__name__}: {message[:160]}{hint}")
        client = None

    if client is not None:
        try:
            client.images.get(settings.image)
            record("沙箱镜像", True, settings.image)
        except Exception:  # noqa: BLE001
            record("沙箱镜像", False, f"未找到 {settings.image}，先执行 docker build")

    record(
        "模型密钥",
        settings.resolve_api_key() is not None,
        "已配置" if settings.resolve_api_key() else "未找到 SANDBOX_AGENT_MODEL_API_KEY / OPENAI_API_KEY 等",
    )
    record("模型", True, settings.model + (f" @ {settings.model_base_url}" if settings.model_base_url else ""))

    try:
        settings.ensure_dirs()
        probe = settings.workspace_dir / ".write_probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        record("工作目录可写", True, str(settings.workspace_dir.resolve()))
    except Exception as exc:  # noqa: BLE001
        record("工作目录可写", False, f"{type(exc).__name__}: {exc}")

    console.print(table)
    if failures:
        console.print(f"[red]有 {failures} 项未通过，请先修复再运行。[/red]")
    else:
        console.print("[green]全部通过，可以开始。[/green]")
    return 1 if failures else 0


def _print_banner(console: Console, session: Session, settings: Settings) -> None:
    console.print(
        Panel.fit(
            f"[bold]数据分析沙箱智能体[/bold]\n"
            f"模型 [cyan]{settings.model}[/cyan]"
            + (f" @ {settings.model_base_url}" if settings.model_base_url else "")
            + f"\n镜像 [cyan]{settings.image}[/cyan] · 超时 {settings.cell_timeout_s}s\n"
            f"会话 [dim]{session.session_id}[/dim]\n"
            f"输入 [bold]/help[/bold] 查看命令，[bold]/exit[/bold] 退出",
            border_style="cyan",
        )
    )


def _upload(session: Session, console: Console, raw_path: str) -> None:
    path = Path(raw_path.strip().strip('"').strip("'")).expanduser()
    try:
        staged = session.upload(path)
    except UploadRejected as exc:
        console.print(f"[red]上传被拒绝：{exc}[/red]")
        return
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]上传失败：{type(exc).__name__}: {exc}[/red]")
        return
    console.print(f"[green]已上传[/green] {staged.name} · {staged.size_human} → /sandbox/data/{staged.name}")


def _print_trace(session: Session, console: Console) -> None:
    lines = Path(session.tracer.path).read_text(encoding="utf-8").splitlines()[-8:]
    console.print(f"轨迹文件：[cyan]{session.tracer.path}[/cyan]")
    for line in lines:
        console.print(f"[dim]{line[:220]}[/dim]")


def _print_artifacts(paths: list[Path], console: Console) -> None:
    if not paths:
        return
    console.print("[bold]本轮产物[/bold]")
    for path in paths:
        size_kb = path.stat().st_size / 1024
        console.print(f"  [green]{path.name}[/green] · {size_kb:.1f} KB → [cyan]{path}[/cyan]")


# 兼容旧引用（测试与外部脚本用的是下划线命名）
_snapshot_artifacts = snapshot_artifacts
_changed_artifacts = changed_artifacts


def run_turn(
    session: Session,
    agent: Any,
    history: list[BaseMessage],
    question: str,
    console: Console,
    verbose: bool,
) -> None:
    echo = ToolEcho(console, verbose=verbose)
    with console.status("[cyan]分析中…[/cyan]", spinner="dots"):
        outcome = execute_turn(session, agent, history, question, callbacks=[echo])

    if outcome.interrupted:
        console.print("\n[yellow]已中断本轮。沙箱状态保留，可以继续追问。[/yellow]")
        return
    if outcome.error:
        logger.error("本轮执行失败: %s", outcome.error)
        console.print(f"[red]本轮失败：{outcome.error}[/red]")
        if outcome.hint:
            console.print(f"[yellow]{outcome.hint}[/yellow]")
        else:
            console.print("[dim]可尝试 /restart 重建沙箱，或检查模型配置（--doctor）。[/dim]")
        return

    console.print()
    if outcome.answer:
        console.print(Markdown(outcome.answer))
    else:
        console.print("[yellow]模型没有给出文本回复（可能只调用了工具），可以继续追问。[/yellow]")
    _print_artifacts(outcome.artifacts, console)
    continues = f" · 自动续写 {outcome.continues} 次" if outcome.continues else ""
    console.print(
        f"[dim]本轮 {outcome.executions} 次执行{continues} · {outcome.elapsed_s:.1f}s · "
        f"轨迹 {session.tracer.path.name}[/dim]\n"
    )


def interactive(session: Session, agent: Any, console: Console, verbose: bool) -> None:
    history: list[BaseMessage] = []
    _print_banner(console, session, session.settings)

    while True:
        try:
            line = console.input("[bold cyan]你 ›[/bold cyan] ").strip()
        except (EOFError, KeyboardInterrupt):
            console.print()
            break
        if not line:
            continue

        if line.startswith("/"):
            command, _, argument = line.partition(" ")
            command = command.lower()
            if command in {"/exit", "/quit"}:
                break
            if command == "/help":
                console.print(HELP_TEXT)
            elif command == "/upload":
                if not argument.strip():
                    console.print("[yellow]用法：/upload <文件路径>[/yellow]")
                else:
                    _upload(session, console, argument)
            elif command == "/files":
                console.print(format_listing(session.runtime.list_files()))
            elif command == "/stats":
                console.print(Panel(str(session.stats), title="会话统计", border_style="dim"))
            elif command == "/trace":
                _print_trace(session, console)
            elif command == "/clear":
                history.clear()
                console.print("[green]已清空对话历史（沙箱变量保留）。[/green]")
            elif command == "/restart":
                with console.status("重建沙箱容器…", spinner="dots"):
                    session.runtime.reset()
                console.print("[green]沙箱已重建：文件已重放，Python 变量已清空。[/green]")
            else:
                console.print(f"[yellow]未知命令 {command}，输入 /help 查看。[/yellow]")
            continue

        run_turn(session, agent, history, line, console, verbose)

    console.print("[dim]正在关闭沙箱容器…[/dim]")


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.WARNING,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _build_parser().parse_args(argv)
    console = Console()
    try:
        settings = _settings_from_args(args)
    except ValidationError as exc:
        console.print("[red]配置有误，已拒绝启动：[/red]")
        for error in exc.errors():
            field_name = ".".join(str(part) for part in error["loc"])
            message = error["msg"]
            # pydantic 的边界错误是英文，这里换成更直白的中文
            if error["type"] == "less_than_equal":
                message = f"不能大于 {error['ctx']['le']}"
            elif error["type"] == "greater_than_equal":
                message = f"不能小于 {error['ctx']['ge']}"
            if field_name == "max_tokens":
                message += "（这是单次回复上限，不是上下文长度；建议 4096~8192）"
            console.print(f"  · [bold]{field_name}[/bold]：{message}")
        console.print("[dim]检查 .env 或环境变量；数值范围见 .env.example 注释。[/dim]")
        return 2

    if args.doctor:
        return run_doctor(settings, console)

    if not settings.resolve_api_key():
        console.print(
            "[red]未找到模型 API Key。[/red]\n"
            "请设置 SANDBOX_AGENT_MODEL_API_KEY（或 OPENAI_API_KEY），"
            "或复制 .env.example 为 .env 后填写。"
        )
        return 2

    try:
        session = Session.create(settings)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]沙箱启动失败：{type(exc).__name__}: {exc}[/red]")
        console.print("[dim]运行 `sandbox-agent --doctor` 查看详细诊断。[/dim]")
        return 3

    try:
        for raw in args.file:
            _upload(session, console, raw)

        agent = build_agent(session)
        question = " ".join(args.question).strip()

        if question:
            history: list[BaseMessage] = []
            run_turn(session, agent, history, question, console, args.verbose)
        else:
            interactive(session, agent, console, args.verbose)
        return 0
    finally:
        session.close()
        if args.verbose:
            console.print(f"[dim]会话结束：{session.stats}[/dim]")


if __name__ == "__main__":
    sys.exit(main())
