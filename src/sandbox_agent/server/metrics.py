"""Prometheus 文本格式指标（手写，不引第三方依赖，见 ADR-030）。

为什么手写：本进程只有十来个 gauge/counter，``prometheus_client`` 会带来额外
依赖、全局注册表和"进程内单例"语义，而本项目的进程模型本来就是单进程单池。
手写十几行文本收益更高，也避免指标名被库的默认命名规则牵着走。

约定：指标名一旦对外（Grafana/告警）就不再改名，只允许新增；label 值必须转义
``\\``、``"``、换行三种字符——抓取器对未转义的换行会直接报解析错误。
"""

from __future__ import annotations

from typing import Any

#: Prometheus 的文本格式版本；``Response`` 用它当 media_type。
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"

_ESCAPES = str.maketrans({"\\": "\\\\", "\n": "\\n", '"': '\\"'})


def _escape(value: Any) -> str:
    return str(value).translate(_ESCAPES)


def _number(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _format(value: float) -> str:
    """整数不带小数点（计数器看着更干净），其它用 repr 保留精度。"""
    if value == value and value == int(value) and abs(value) < 1e15:  # not NaN
        return str(int(value))
    return repr(value)


def _metric(
    name: str, help_text: str, kind: str, samples: list[tuple[dict[str, str], float]]
) -> list[str]:
    lines = [f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"]
    for labels, value in samples:
        if labels:
            inner = ",".join(f'{key}="{_escape(val)}"' for key, val in labels.items())
            lines.append(f"{name}{{{inner}}} {_format(_number(value))}")
        else:
            lines.append(f"{name} {_format(_number(value))}")
    return lines


def render_prometheus(
    *,
    pool_stats: dict[str, Any],
    pool_metrics: dict[str, Any],
    sessions: int,
    max_sessions: int,
    max_sessions_per_user: int,
    turns: int,
    reconcile: dict[str, Any] | None = None,
    workers: int = 1,
) -> str:
    """把会话/池状态渲染成 Prometheus 文本格式（末尾换行）。"""
    lines: list[str] = []
    lines += _metric("sandbox_up", "服务是否存活（探针成功即 1）", "gauge", [({}, 1)])
    lines += _metric(
        "sandbox_sessions_active", "当前登记的会话数", "gauge", [({}, sessions)]
    )
    lines += _metric("sandbox_sessions_max", "全局会话上限", "gauge", [({}, max_sessions)])
    lines += _metric(
        "sandbox_sessions_per_user_max", "每账号会话上限（登录模式）", "gauge", [({}, max_sessions_per_user)]
    )
    lines += _metric("sandbox_turns_running", "正在执行的轮次数", "gauge", [({}, turns)])

    enabled = 1 if pool_stats.get("enabled") else 0
    lines += _metric("sandbox_pool_enabled", "容器池是否启用", "gauge", [({}, enabled)])
    containers = [
        ({"state": "total"}, _number(pool_stats.get("total"))),
        ({"state": "in_use"}, _number(pool_stats.get("in_use"))),
        ({"state": "idle"}, _number(pool_stats.get("idle"))),
    ]
    lines += _metric("sandbox_pool_containers", "池内各状态容器数", "gauge", containers)
    lines += _metric("sandbox_pool_max", "池容量上限", "gauge", [({}, _number(pool_stats.get("max")))])
    lines += _metric("sandbox_pool_waiting", "排队等容器的请求数", "gauge", [({}, _number(pool_stats.get("waiting")))])
    lines += _metric("sandbox_pool_leases", "当前有效租约数", "gauge", [({}, _number(pool_stats.get("leases")))])
    lines += _metric(
        "sandbox_pool_acquire_total", "累计成功取到容器的次数", "counter", [({}, _number(pool_metrics.get("acquire_total")))]
    )
    lines += _metric(
        "sandbox_pool_acquire_timeout_total",
        "累计排队超时次数",
        "counter",
        [({}, _number(pool_metrics.get("acquire_timeout_total")))],
    )
    lines += _metric(
        "sandbox_pool_release_total", "累计归还租约次数", "counter", [({}, _number(pool_metrics.get("release_total")))]
    )
    lines += _metric(
        "sandbox_pool_reaped_total",
        "累计被看门狗强制回收的租约数",
        "counter",
        [({}, _number(pool_metrics.get("reaped_total")))],
    )
    lines += _metric(
        "sandbox_pool_destroy_failed_total",
        "累计销毁容器失败的次数（进重试队列）",
        "counter",
        [({}, _number(pool_metrics.get("destroy_failed_total")))],
    )
    lines += _metric(
        "sandbox_pool_destroy_retry_pending",
        "等待重试销毁的容器数",
        "gauge",
        [({}, _number(pool_metrics.get("destroy_retry_pending")))],
    )
    last_error = pool_metrics.get("last_destroy_error")
    if last_error:
        lines += _metric(
            "sandbox_pool_destroy_last_error_info",
            "最近一次销毁失败的异常摘要（值为 1，内容在 label 里）",
            "gauge",
            [({"error": str(last_error)}, 1)],
        )

    # 幽灵容器对账（ADR-031）：看的是"同机死实例留下的容器被回收了多少"，
    # 与 P1-2 的验收口径一致（kill -9 重启后计数必须涨）。
    reconcile = reconcile or {}
    lines += _metric(
        "sandbox_reconcile_rounds_total",
        "累计对账轮数",
        "counter",
        [({}, _number(reconcile.get("rounds_total")))],
    )
    ghosts = [
        ({"kind": "dead_instance"}, _number(reconcile.get("ghosts_reclaimed_dead"))),
        ({"kind": "unlabeled"}, _number(reconcile.get("ghosts_reclaimed_unlabeled"))),
    ]
    lines += _metric("sandbox_ghosts_reclaimed_total", "累计回收的幽灵容器数", "counter", ghosts)
    lines += _metric(
        "sandbox_reconcile_failed_total",
        "累计对账删除失败的容器数",
        "counter",
        [({}, _number(reconcile.get("failed_total")))],
    )
    lines += _metric(
        "sandbox_reconcile_last_removed",
        "最近一轮对账回收的容器数",
        "gauge",
        [({}, _number(reconcile.get("last_removed")))],
    )
    # 多 worker 部署（ADR-035）：每进程一份池，容量按 WORKERS 均分；
    # 这个 gauge 让看板能确认"这个 Pod/进程组确实是 N 份，不是被配成了 1 份"。
    lines += _metric(
        "sandbox_workers",
        "Web 进程数（每进程一份容器池）",
        "gauge",
        [({}, _number(workers))],
    )
    return "\n".join(lines) + "\n"
