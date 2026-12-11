"""大数据导出：经 MCP 网关分页取数 → parquet → 沙箱。

为什么不再一次性查询：MCP 的 ``execute_sql`` 只返回 JSON 文本，几十万行会先在
网关进程里物化成字符串，既炸内存又拿不到二进制。这里分页拉取（每页
``export_page_rows`` 行），逐页拼成 DataFrame，再按 ClickHouse 列类型还原 dtype。

为什么需要"还原类型"：JSON 把 ``Decimal`` / ``Int64`` 序列化成字符串
（实测 ``"sales_amount": "812.71"``），不还原的话导出的 parquet 里数值列是字符串，
模型算平均值会得到拼接结果；反过来 ``device_id`` 这类 ``String`` 列必须保持字符串，
不能被 ``to_numeric`` 变成数字。

为什么不复用 ``ingest.stage_file``：那是"用户上传 → 拷贝到共享 data_dir → 同名去重"语义。
导出物不属于上传、不该跨会话共享，直接构造 ``StagedFile`` 更准确。
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from ..ingest import StagedFile, safe_name
from .config import McpConfig
from .mcp import SqlGateway
from .query import classify_type, count_rows, describe_types, estimate_rows, fetch_page

logger = logging.getLogger(__name__)


class ExportRejected(ValueError):
    """导出前的预估或限额检查未通过。"""


@dataclass(frozen=True, slots=True)
class ExportResult:
    staged: StagedFile
    rows: int
    estimated_rows: int
    elapsed_ms: int


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _as_text(series: pd.Series) -> pd.Series:
    return series.map(lambda value: None if value is None else str(value))


def _coerce(series: pd.Series, ch_type: str) -> pd.Series:
    """按 ClickHouse 类型把 JSON 里的字符串还原成合适的 pandas dtype。"""
    kind = classify_type(ch_type)
    if kind == "int":
        numeric = pd.to_numeric(series, errors="coerce")
        # 只有整列都能安全转成数字才转；否则（如空串、超范围）退回字符串，不丢数据
        if numeric.notna().sum() == series.notna().sum() and not numeric.isna().any():
            return numeric.astype("Int64")
        return _as_text(series)
    if kind == "float":
        numeric = pd.to_numeric(series, errors="coerce")
        if numeric.notna().sum() == series.notna().sum():
            return numeric
        return _as_text(series)
    if kind == "datetime":
        parsed = pd.to_datetime(series, errors="coerce")
        if parsed.notna().sum() == series.notna().sum():
            return parsed
        return _as_text(series)
    if kind == "string":
        return _as_text(series)
    return series


def _to_frame(rows: list[dict[str, Any]], columns: list[str], types: dict[str, str]) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=columns)
    for column in columns:
        frame[column] = _coerce(frame[column], types.get(column, ""))
    return frame


def export_parquet(gateway: SqlGateway, config: McpConfig, sql: str, target: Path, name: str) -> ExportResult:
    """分页执行查询并写成 parquet。超行数、超时或超字节会抛 ExportRejected。"""
    started = time.perf_counter()
    timeout = float(config.export_timeout)
    deadline = started + timeout

    estimated = estimate_rows(gateway, sql, timeout=timeout)
    if estimated and estimated > config.export_max_rows:
        raise ExportRejected(
            f"预估要扫描 {estimated:,} 行，超过上限 {config.export_max_rows:,}。"
            "先加 WHERE 收窄时间范围、或用 GROUP BY 聚合后再导出。"
        )

    total = count_rows(gateway, sql, timeout=timeout)
    if total == 0:
        raise ExportRejected("查询没有返回任何行，请确认筛选条件。")
    if total > config.export_max_rows:
        raise ExportRejected(
            f"查询将返回 {total:,} 行，超过上限 {config.export_max_rows:,}。"
            "先聚合或按时间分段导出。"
        )

    # DESCRIBE 失败时退化成"按 JSON 原样保留"，不阻断导出
    types = describe_types(gateway, sql, timeout=timeout)
    if not types:
        logger.debug("DESCRIBE 未取到列类型，导出将不做 dtype 还原")

    limit_bytes = config.export_max_mb * 1024 * 1024
    page_size = int(config.export_page_rows)
    target.parent.mkdir(parents=True, exist_ok=True)

    frames: list[pd.DataFrame] = []
    rows = 0
    offset = 0
    try:
        while True:
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                raise ExportRejected(
                    f"导出超过 {config.export_timeout} s 上限，已中止。"
                    "请先聚合、减少列数，或按时间分段导出。"
                )
            page_columns, page = fetch_page(gateway, sql, limit=page_size, offset=offset, timeout=remaining)
            if not page:
                break
            columns = page_columns or list(page[0].keys())
            frames.append(_to_frame(page, columns, types))
            rows += len(page)
            if rows > config.export_max_rows:
                raise ExportRejected(
                    f"结果超过 {config.export_max_rows:,} 行上限，已中止。"
                    "请先聚合或按时间分段导出。"
                )
            if len(page) < page_size:
                break
            offset += len(page)

        if not frames:
            raise ExportRejected("查询没有返回任何行，请确认筛选条件。")

        frame = pd.concat(frames, ignore_index=True)
        frame.to_parquet(target, compression="zstd", index=False)
    except BaseException:
        target.unlink(missing_ok=True)
        raise

    size = target.stat().st_size
    if size > limit_bytes:
        target.unlink(missing_ok=True)
        raise ExportRejected(
            f"导出文件 {size / 1024 / 1024:.1f} MB 超过 {config.export_max_mb} MB 上限，已删除。"
            "请减少列数（只 SELECT 需要的列）或先聚合。"
        )

    staged = StagedFile(
        host_path=target,
        name=safe_name(name),
        size_bytes=size,
        sha256=_sha256(target),
        suffix=".parquet",
    )
    return ExportResult(
        staged=staged,
        rows=len(frame),
        estimated_rows=estimated,
        elapsed_ms=int((time.perf_counter() - started) * 1000),
    )
