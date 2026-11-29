"""exec 通道文件传输：不依赖容器可写层。

Docker 的归档 API（``put_archive`` / ``get_archive``）有两个硬限制：

1. 只作用于容器的可写层——**看不见 tmpfs 挂载点**（ADR-028 实测）；
2. 根文件系统只读（``read_only=True``）时压根没有可写层（ADR-033）。

所以上传和产物回传统一走 ``docker exec`` 的 stdin/stdout：写文件是
``/bin/sh -c 'mkdir -p <parent> && cat > <path>'`` 再从 socket 灌字节，
读文件是 ``cat <path>`` 再收 daemon 回传的字节流。两条路都以容器用户身份执行，
既不需要放宽宿主文件权限，也不需要层里的中转目录。
"""

from __future__ import annotations

import contextlib
import posixpath
import shlex
import time
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import Any

#: 单次 ``send`` 的块大小：socket 缓冲有限，分块写避免大文件一次性占满内存。
_CHUNK_BYTES = 1 << 20
#: 写入等待上限（含 daemon 落盘时间）。上传配额是 50MB 级别，本地盘足够宽裕。
_WRITE_TIMEOUT_S = 120.0
_POLL_INTERVAL_S = 0.02


class TransferError(RuntimeError):
    """容器文件读写失败。语义包装（``SandboxUnavailable``）由调用方做。"""


def validate_remote_path(remote: str) -> str:
    """挡掉非绝对路径与 ``..``：命令会拼进 shell，不能允许路径穿越。"""
    if not remote.startswith("/"):
        raise TransferError(f"容器路径必须是绝对路径：{remote!r}")
    if ".." in PurePosixPath(remote).parts:
        raise TransferError(f"容器路径不允许包含 '..'：{remote!r}")
    return remote


def _container_api(session: Any) -> tuple[Any, str]:
    container = getattr(session, "container", None)
    api = getattr(getattr(container, "client", None), "api", None)
    if container is None or api is None:
        raise TransferError("容器句柄不可用，无法传输文件")
    return api, container.id


def _payload_chunks(source: Path | bytes) -> Iterator[bytes]:
    if isinstance(source, bytes):
        for start in range(0, len(source), _CHUNK_BYTES):
            yield source[start : start + _CHUNK_BYTES]
        return
    with source.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            yield chunk


def _send_all(raw: Any, chunk: bytes) -> None:
    """写满一个块。

    Windows 的 ``NpipeSocket.send`` 不做循环（单次 ``WriteFile``），POSIX 的
    ``SocketIO.write`` 也可能短写，所以这里自己按返回值推进。
    """
    view = memoryview(chunk)
    while view:
        sent = raw.send(view) if hasattr(raw, "send") else raw.write(view)
        if not sent:  # pragma: no cover - 写端异常关闭
            raise TransferError("写入容器 stdin 失败：连接提前关闭")
        view = view[sent:]


def _wait_for_exit(api: Any, exec_id: str, *, action: str) -> None:
    deadline = time.monotonic() + _WRITE_TIMEOUT_S
    while time.monotonic() < deadline:
        code = api.exec_inspect(exec_id).get("ExitCode")
        if code is not None:
            if code != 0:
                raise TransferError(f"{action} 失败（exit {code}）")
            return
        time.sleep(_POLL_INTERVAL_S)
    raise TransferError(f"{action} 超时（>{_WRITE_TIMEOUT_S:.0f}s）")


def write_file(session: Any, remote: str, source: Path | bytes) -> None:
    """把宿主字节/文件写进容器（``read_only`` 根文件系统下同样可用）。"""
    remote = validate_remote_path(remote)
    api, container_id = _container_api(session)
    # 容器路径一律按 POSIX 解析：宿主机可能是 Windows，Path() 会把 / 变成 \
    parent = posixpath.dirname(remote) or "/"
    script = f"mkdir -p {shlex.quote(parent)} && cat > {shlex.quote(remote)}"
    exec_id = api.exec_create(
        container_id,
        ["/bin/sh", "-c", script],
        stdin=True,
        stdout=False,
        stderr=True,
    )["Id"]
    sock = api.exec_start(exec_id, socket=True)
    try:
        raw = getattr(sock, "_sock", sock)
        for chunk in _payload_chunks(source):
            _send_all(raw, chunk)
    finally:
        # 关闭连接即关闭容器侧 stdin：``cat`` 收到 EOF 才会落盘退出。
        with contextlib.suppress(Exception):
            sock.close()
    _wait_for_exit(api, exec_id, action=f"写入 {remote}")


def read_file(session: Any, remote: str) -> bytes:
    """读出容器文件字节（以容器用户身份 ``cat``）。"""
    remote = validate_remote_path(remote)
    api, container_id = _container_api(session)
    exec_id = api.exec_create(
        container_id,
        ["cat", remote],
        stdout=True,
        stderr=True,
    )["Id"]
    output = api.exec_start(exec_id)
    data = output if isinstance(output, bytes) else str(output).encode("utf-8", "surrogateescape")
    code = api.exec_inspect(exec_id).get("ExitCode")
    if code:
        detail = data.decode("utf-8", "replace").strip()[:200]
        raise TransferError(f"读取 {remote} 失败（exit {code}）：{detail}")
    return data
