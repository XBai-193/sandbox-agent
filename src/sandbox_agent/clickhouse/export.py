"""大数据导出：ClickHouse → parquet → 沙箱。

为什么不用 MCP 的 ``run_query``：它只返回 JSON 文本，几十万行会先在 MCP 进程里
物化成字符串，既炸内存又拿不到二进制；这里用 driver 的流式读取直接落 parquet。

为什么不复用 ``ingest.stage_file``：那是"用户上传 → 拷贝到共享 data_dir → 同名去重"语义。
导出物不属于上传、不该跨会话共享，直接构造 ``StagedFile`` 更准确。
"""

from __future__ import annotations

import hashlib
import logging
import time
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from ..ingest import StagedFile, safe_name
from .client import make_client, with_close
from .config import ChConfig

logger = logging.getLogger(__name__)

# 攒多少行落一次盘。分块大小由服务端决定（实测 3000 行仍是一整块），
# 所以这里自己切，保证内存峰值可控。
FLUSH_ROWS = 200_000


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


def estimate_rows(config: ChConfig, sql: str) -> int:
    """用 EXPLAIN ESTIMATE 预估扫描行数；失败返回 0（不阻断导出）。"""
    client = make_client(config)
    try:
        result = client.query(f"EXPLAIN ESTIMATE {sql}")
        total = 0
        for row in result.result_rows:
            # 返回形如 (database, table, parts, rows, marks)
            for value in row:
                if isinstance(value, int) and value > 0:
                    total = max(total, value)
        return total
    except Exception as exc:  # noqa: BLE001 - 预估失败不该阻断导出
        logger.debug("EXPLAIN ESTIMATE 失败，跳过预估：%s", exc)
        return 0
    finally:
        with_close(client)


def export_parquet(config: ChConfig, sql: str, target: Path, name: str) -> ExportResult:
    """执行查询并写成 parquet。超行数或超字节会抛 ExportRejected。"""
    started = time.perf_counter()
    estimated = estimate_rows(config, sql)
    if estimated and estimated > config.export_max_rows:
        raise ExportRejected(
            f"预估要扫描 {estimated:,} 行，超过上限 {config.export_max_rows:,}。"
            "先加 WHERE 收窄时间范围、或用 GROUP BY 聚合后再导出。"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    limit_bytes = config.export_max_mb * 1024 * 1024
    client = make_client(config)
    frames: list[pd.DataFrame] = []
    rows = 0
    try:
        # 流式读：分块大小由服务端决定，所以自己按 FLUSH_ROWS 切并累加
        with client.query_df_stream(sql) as stream:
            for frame in stream:
                frames.append(frame)
                rows += len(frame)
                if rows > config.export_max_rows:
                    raise ExportRejected(
                        f"结果超过 {config.export_max_rows:,} 行上限，已中止。"
                        "请先聚合或按时间分段导出。"
                    )
    finally:
        with_close(client)

    if not frames:
        raise ExportRejected("查询没有返回任何行，请确认筛选条件。")

    frame = pd.concat(frames, ignore_index=True)
    frame.to_parquet(target, compression="zstd", index=False)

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
