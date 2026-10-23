"""客户端工厂：进程级连接池复用。

为什么不每次 new client：每建一个 client 都会新建 urllib3 连接池，
而 Web 模式同时最多 3 个会话、每会话多轮查询，重复建连纯属浪费。
共享池要求关闭自动 session_id（官方明确：并发共享的客户端应设 ``autogenerate_session_id=False``）。
"""

from __future__ import annotations

import logging
import threading

import clickhouse_connect
import urllib3

from .config import ChConfig

logger = logging.getLogger(__name__)

_pool: urllib3.PoolManager | None = None
_pool_lock = threading.Lock()


def _get_pool(maxsize: int = 8) -> urllib3.PoolManager:
    global _pool
    with _pool_lock:
        if _pool is None:
            _pool = urllib3.PoolManager(
                maxsize=maxsize,
                block=False,
                retries=urllib3.Retry(total=1, backoff_factor=0.2),
            )
        return _pool


def close_pool() -> None:
    """服务退出时收尾；不调用也不会泄漏（进程级生命周期）。"""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.clear()
            _pool = None


def make_client(config: ChConfig, *, query_limit: int = 0) -> clickhouse_connect.driver.client.Client:
    """按配置建 client。

    ``readonly=1`` 与 ``max_execution_time`` 放在 client 级 settings：
    这是服务端强制，模型无论写什么 SQL 都绕不过去。
    """
    return clickhouse_connect.get_client(
        host=config.host,
        port=config.port,
        username=config.user,
        password=config.password,
        database=config.database,
        secure=config.secure,
        verify=config.verify,
        connect_timeout=config.connect_timeout,
        send_receive_timeout=config.send_receive_timeout,
        settings={
            # readonly=1：只允许读；写操作由服务端直接拒绝（实测 code 164）
            "readonly": 1,
            "max_execution_time": config.query_timeout,
        },
        # 兜底行数上限。实测只对"没有自带 LIMIT"的查询生效，
        # 所以真正的限额靠 guard.cap_sql()，这里只是第二道锁。
        query_limit=query_limit,
        # 错误信息保留 SQL 与符号名，去掉 host/URL（避免把内网地址泄进模型上下文），
        # 同时 code 属性仍然可用（实测 60/164/159 都能读到）
        show_clickhouse_errors="scrub",
        autogenerate_session_id=False,
        pool_mgr=_get_pool(),
        client_name="sandbox-agent",
    )


def check(config: ChConfig) -> tuple[bool, str]:
    """连通性与权限自检，供 --doctor 与工具首调使用。"""
    try:
        client = make_client(config)
    except Exception as exc:  # noqa: BLE001 - 自检要给出人话，不是抛栈
        return False, f"连接失败：{type(exc).__name__}: {exc}"
    try:
        version = client.server_version
        client.query("SELECT 1")
        return True, f"连通正常（ClickHouse {version}，{config.endpoint}）"
    except Exception as exc:  # noqa: BLE001
        return False, f"自检查询失败：{type(exc).__name__}: {exc}"
    finally:
        with_close(client)


def with_close(client: object) -> None:
    close = getattr(client, "close", None)
    if callable(close):
        try:
            close()
        except Exception:  # noqa: BLE001 - 收尾失败不影响主流程
            logger.debug("关闭 ClickHouse client 失败", exc_info=True)
