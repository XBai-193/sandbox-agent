"""干净内核：把池里借来的容器恢复成无状态，再启动新的 IPython runner。

为什么需要这一层：``llm_sandbox`` 的 ``InteractiveSandboxSession._bootstrap_runtime()``
启动新 runner 前**不会**杀掉上一个 runner，而且 ``_start_runner_process()`` 一上来就
``rm -f ready pid`` 把唯一的 pid 指针抹掉。于是上一个租户的 runner 会变成不可追踪的
孤儿进程，继续轮询同一个 commands 目录；它启动时还会 glob 并**重放**遗留的
``command-*.json``。两条叠加，新会话可能拿到旧内核的执行结果。

因此清理必须发生在 ``super()._bootstrap_runtime()`` **之前**：先按 pid 与 /proc 扫杀
旧 runner，再清空通道目录与业务目录，最后才让上游拉起新内核。
"""

from __future__ import annotations

import base64
import contextlib
import json
import logging
import shlex
import time
from pathlib import Path
from typing import Any

from llm_sandbox import InteractiveSandboxSession
from llm_sandbox.exceptions import ContainerError
from llm_sandbox.interactive import _INTERACTIVE_RUNNER_SCRIPT

from ..config import Settings
from .transfer import read_file as _read_file
from .transfer import write_file as _write_file

logger = logging.getLogger(__name__)

DATA_DIR = "/sandbox/data"
WORK_DIR = "/sandbox/work"
OUT_DIR = "/sandbox/out"
STATE_DIR = "/sandbox/state"
# 技能脚本也必须清：复用容器里残留上一租户改过的脚本，下一个人会照原样执行
SKILLS_DIR = "/sandbox/skills"

# 预置进内核的 emit()：模型显式登记"名字 → 值"，宿主据此做精确校验。
# 每次 open 都注入，内核重启后依然在；用 print + 固定前缀是为了不改任何文件约定。
_EMIT_BOOTSTRAP = """\
def emit(key, value):
    \"\"\"把计算结果登记给宿主：会出现在回显的「已登记结果」里，也写入轨迹。\"\"\"
    try:
        value = value.item()  # numpy/pandas 标量转原生类型；否则宿主拿到的是 "np.int64(42)" 这种串
    except AttributeError:
        pass
    print("@@EMIT@@ " + str(key) + "\\t" + repr(value))
"""

# 注意 ``[.]`` 的括号技巧：让 pkill/grep 的命令行自身不匹配这个模式，
# 否则清理脚本会把执行它的那个 sh 一起杀掉。
_RESET_SCRIPT = """\
pkill -9 -f '[.]interactive/runner.py' >/dev/null 2>&1 || true
for p in /proc/[0-9]*; do
  if tr '\\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q '[.]interactive/runner.py'; then
    kill -9 "${{p#/proc/}}" >/dev/null 2>&1 || true
  fi
done
rm -rf {channel}/commands {channel}/results
rm -f {channel}/ready {channel}/runner.pid {channel}/runner.log
find {data} {work} {out} {state} -mindepth 1 -delete
find /sandbox/.cache -mindepth 1 -delete
find {skills} -mindepth 1 -delete
rm -rf /home/sandbox/* /home/sandbox/.[!.]* >/dev/null 2>&1 || true
rm -rf /root/* /root/.[!.]* >/dev/null 2>&1 || true
mkdir -p {channel}/commands {channel}/results {data} {work} {out} {state} {skills}
"""

# 回收 runner 的整棵后代进程树。容器里没有 pkill/ps（python:slim 不带 procps），
# 只能扫 /proc 自己算 ppid → 先 SIGTERM 整棵子树、再 SIGKILL 兜底，最后报告
# runner 本身是否还活着（活着说明它卡在收不到 SIGINT 的 C 层调用里）。
_REAP_SCRIPT = """\
pid=$(cat {pid} 2>/dev/null || true)
[ -n "$pid" ] || exit 0
kids() {{
  for p in /proc/[0-9]*; do
    q=${{p#/proc/}}
    [ "$q" = "$pid" ] && continue
    ppid=$(awk '/^PPid:/{{print $2; exit}}' "$p/status" 2>/dev/null)
    if [ "$ppid" = "$1" ]; then echo "$q"; kids "$q"; fi
  done
}}
list=$(kids "$pid")
[ -n "$list" ] && kill -TERM $list >/dev/null 2>&1
sleep 0.3
list=$(kids "$pid")
[ -n "$list" ] && kill -KILL $list >/dev/null 2>&1
sleep 0.2
list=$(kids "$pid")
[ -n "$list" ] && kill -KILL $list >/dev/null 2>&1
if [ -d "/proc/$pid" ]; then echo runner-alive; else echo runner-gone; fi
"""

# 换掉一个卡死的内核（不重启容器）：先杀 runner，再清通道残留，最后让上游重新拉起。
# 通道里没消费掉的 command-*.json 必须删：新 runner 启动时会重放它们。
_RESET_KERNEL_SCRIPT = """\
pid=$(cat {pid} 2>/dev/null || true)
[ -n "$pid" ] && kill -9 "$pid" >/dev/null 2>&1
for p in /proc/[0-9]*; do
  if tr '\\0' ' ' < "$p/cmdline" 2>/dev/null | grep -q '[.]interactive/runner.py'; then
    kill -9 "${{p#/proc/}}" >/dev/null 2>&1 || true
  fi
done
rm -f {pid} {ready} {log}
rm -f {commands}/command-*.json {results}/result-*.json
exit 0
"""


# 恢复 SIGINT 的默认处理，让上游的 ``_interrupt_runner()`` 真正生效。
#
# 上游用 ``nohup ... &`` 从**非交互 shell** 启动 runner，POSIX 规定这种后台作业
# 继承 SIGINT/SIGQUIT = SIG_IGN（免得后台任务抢终端中断）。实测容器内
# ``/proc/<pid>/status`` 的 ``SigIgn`` 含 bit0/1/2，于是 ``kill -SIGINT`` 只落进
# 忽略名单：超时后 cell 照跑（``time.sleep(300)`` 一直占着），只能靠
# ``reset_kernel()`` 硬重启内核，变量全丢。
#
# runner 正文由我们自己写进容器（见 ``_upload_runner_script``），在正文最前面把
# SIGINT 换回 ``default_int_handler``，超时就退化成 KeyboardInterrupt，cell 被打断
# 而内核仍在——变量保住了。真正卡在 C 层（收不到信号）的情况仍由
# ``_reap_process_tree()`` + ``reset_kernel()`` 兜底。
_RUNNER_PREAMBLE = """\
import signal as _signal

_signal.signal(_signal.SIGINT, _signal.default_int_handler)
"""


def runner_script_source() -> str:
    """返回写入容器的 runner 脚本正文：SIGINT 前导 + 上游脚本。"""
    return _RUNNER_PREAMBLE + _INTERACTIVE_RUNNER_SCRIPT


class CleanKernelSession(InteractiveSandboxSession):
    """接入已有容器，并保证拿到的内核不携带上一个租户的任何状态。"""

    #: 全新容器不必清理；复用容器才需要（由 open_clean_session 设置）
    _reset_on_open: bool = True

    def _bootstrap_runtime(self) -> None:
        if self._reset_on_open:
            self._reset_container()
        super()._bootstrap_runtime()

    #: 超时后强制换内核的次数（运行期计数，用于 stats 与排障）
    _kernel_hard_resets: int = 0

    def _handle_timeout(self) -> None:
        """超时只中断当前 cell。

        上游在 ``using_existing_container`` 时会把 ``_handle_timeout`` 实现成
        ``close()``（断开连接），而容器是池的资产、不能因为一次执行超时就半关闭。
        容器是否还健康由 ``SandboxRuntime._probe()`` 判断。
        """
        self._interrupt_runner()

    def _interrupt_runner(self) -> None:
        """先 SIGINT 再收割进程树。

        不能复用上游实现：它拼的是 ``kill -SIGINT $(cat runner.pid)``，而镜像里的
        ``/bin/sh`` 是 dash，内建 kill 只认 ``-INT`` 这类短名，``-SIGINT`` 直接报
        ``kill: Illegal option -S`` 并返回 2（上游把 stderr 丢进 /dev/null，所以
        静默失效）。实测超时后 cell 继续跑、内核随后只能硬重启。

        ``subprocess.run(["sleep", 300])``、``multiprocessing`` 子进程、C 扩展里的
        死循环也都收不到中断，会活过超时继续占着 pids 与 CPU，所以最后再收割一遍
        进程树。
        """
        self._send_sigint()
        self._reap_process_tree()

    def _send_sigint(self) -> None:
        """向 runner 发 SIGINT：dash 内建 kill 只接受 ``-INT`` 这种写法。"""
        script = (
            f"if [ -f {shlex.quote(self._pid_file)} ]; then "
            f"kill -INT $(cat {shlex.quote(self._pid_file)}) >/dev/null 2>&1 || true; "
            "fi"
        )
        with contextlib.suppress(Exception):
            self.execute_command(f"/bin/sh -c {shlex.quote(script)}")

    def _reap_process_tree(self) -> str:
        """收割 runner 的后代进程；返回 ``runner-alive`` / ``runner-gone`` / ``""``。"""
        script = _REAP_SCRIPT.format(pid=self._pid_file)
        try:
            result = self.execute_command(f"/bin/sh -c {shlex.quote(script)}")
        except Exception as exc:  # noqa: BLE001 - 收割失败不该盖住超时异常
            logger.warning("收割 runner 进程树失败：%s", exc)
            return ""
        return (result.stdout or "").strip()

    def reset_kernel(self) -> bool:
        """把卡死的内核换掉，保留容器与全部文件。

        只用于"超时后内核不再响应"：SIGINT 打断不了 C 层调用，runner 会一直
        忙在那一轮里，下一轮执行必然继续超时。重启内核约 0.2s，比重建容器
        （2s+）便宜得多，也是唯一能同时保住上传文件与产物目录的做法。

        代价是变量丢失——调用方（``SandboxRuntime``）必须把这件事写进提示。
        """
        script = _RESET_KERNEL_SCRIPT.format(
            pid=self._pid_file,
            ready=self._ready_file,
            log=self._log_file,
            commands=self._commands_dir,
            results=self._results_dir,
        )
        try:
            result = self.execute_command(f"/bin/sh -c {shlex.quote(script)}")
        except Exception as exc:  # noqa: BLE001 - 失败交给调用方走重建容器
            logger.warning("重置内核失败：%s", exc)
            return False
        if result.exit_code:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            logger.warning("重置内核失败：%s", detail)
            return False
        self._runner_ready = False
        try:
            self._start_runner_process()
        except Exception as exc:  # noqa: BLE001
            logger.warning("重启内核失败：%s", exc)
            return False
        self._kernel_hard_resets += 1
        logger.info("内核超时卡死，已强制重启（第 %d 次）", self._kernel_hard_resets)
        return True

    # ------------------------------------------------------------------ 文件
    def write_file(self, remote: str, source: Path | bytes) -> None:
        """通过 exec 的 stdin 把字节写进容器。

        不依赖容器可写层，``read_only`` 根文件系统下同样可用；容器侧由容器用户
        ``cat >`` 落盘，属主权限天然一致（ADR-033）。
        """
        _write_file(self, remote, source)

    def read_file(self, remote: str) -> bytes:
        """通过 exec 的 stdout 读容器文件字节（不依赖可写层，ADR-033）。"""
        return _read_file(self, remote)

    def _write_remote_command(self, remote_path: str, request_id: str, code: str) -> None:
        """把一格的代码写进命令目录。

        上游用 ``NamedTemporaryFile`` + ``copy_to_runtime``（归档 API）：``read_only``
        根文件系统下既没有可写层、``/sandbox/.interactive`` 又是 tmpfs，两头都过不去。
        改走 exec 的 stdin（ADR-033）。
        """
        payload = json.dumps({"id": request_id, "code": code}, ensure_ascii=False)
        self.write_file(remote_path, payload.encode("utf-8"))

    def _read_remote_result(self, remote_path: str) -> dict[str, Any]:
        """读回一格的执行结果 JSON（走 exec 的 stdout，不依赖可写层，ADR-033）。"""
        payload: dict[str, Any] = json.loads(self.read_file(remote_path).decode("utf-8"))
        return payload

    def _ensure_runtime_dependencies(self) -> None:
        """跳过上游的 ``pip install``，只建通道目录。

        上游 ``interactive.py::_ensure_runtime_dependencies`` 每次开内核都跑一次
        ``pip install --cache-dir ... ipython``：镜像里 ipython 已预装，这条命令在
        可写层时代只是空转，但 ``read_only`` 根文件系统下会因 pip cache 目录只读而
        失败（``PIP_NO_INDEX=1`` 也装不了任何东西）。这里只保留建目录这一步。
        """
        result = self.execute_command(f"mkdir -p {self._commands_dir} {self._results_dir}")
        if result.exit_code:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise ContainerError(f"创建交互内核通道目录失败：{detail}")

    def _upload_runner_script(self) -> None:
        """以**容器用户**的身份写 runner 脚本，而不是走 ``put_archive``。

        上游 ``interactive.py`` 的实现是 ``NamedTemporaryFile(delete=False)`` + ``copy_to_runtime``：
        宿主临时文件在 POSIX 上是 0600，tar 成员把权限位带进容器，而 ``put_archive`` 又由
        dockerd 以 root 解包——落盘就成了 root 属主 + 0600。容器改成非 root 账号后，
        uid 1000 既读不到也 chown 不了（``cap_drop: ALL``），内核会以
        ``Failed to start interactive runtime`` 告终。

        这里改由容器用户自己执行 python 写文件：属主与权限天然一致，且不依赖任何
        上游的私有 helper。脚本正文=上游常量 + 恢复 SIGINT 的前导（``_RUNNER_PREAMBLE``，
        原因见该常量注释）；用 base64 传递是为了避免引号/换行在 shell 里被二次解释。
        """
        encoded = base64.b64encode(runner_script_source().encode("utf-8")).decode("ascii")
        writer = (
            "import base64,os,sys\n"
            "path = sys.argv[1]\n"
            "open(path, 'wb').write(base64.b64decode(sys.argv[2]))\n"
            "os.chmod(path, 0o644)\n"
        )
        script = (
            f"mkdir -p {shlex.quote(self._channel_dir)} && "
            f"{shlex.quote(self._python_exec_path)} -c {shlex.quote(writer)} "
            f"{shlex.quote(self._runner_script_path)} {shlex.quote(encoded)}"
        )
        # llm-sandbox 的 execute_command 不做 shell 解析，`&&` 必须交给 sh 自己处理。
        result = self.execute_command(f"/bin/sh -c {shlex.quote(script)}")
        if result.exit_code:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise ContainerError(f"写入交互内核脚本失败：{detail}")

    def _reset_container(self) -> None:
        self._restart_container()
        script = _RESET_SCRIPT.format(
            channel=self._channel_dir,
            data=DATA_DIR,
            work=WORK_DIR,
            out=OUT_DIR,
            state=STATE_DIR,
            skills=SKILLS_DIR,
        )
        result = self.execute_command(f"/bin/sh -c {shlex.quote(script)}")
        if result.exit_code:
            detail = (result.stderr or result.stdout or "").strip()[:300]
            raise ContainerError(f"重置容器状态失败：{detail}")

    def _restart_container(self) -> None:
        """重启容器再清文件：tmpfs（/tmp）随重启重建，残留进程一并消失。

        只清 data/work/out 是不够的：``/tmp`` 是 policy 明确允许写入的路径，
        而 tmpfs 在容器复用期间一直保留；只靠 ``find -delete`` 也杀不掉用户
        没被静态审查拦住的后台进程（例如通过 ``threading`` + 长任务留下的）。
        重启是唯一能同时解决"内存文件系统"和"残留进程"的便宜手段（约 0.5s）。
        """
        container = getattr(self, "container", None)
        if container is None:
            raise ContainerError("容器句柄不可用，无法重置")
        try:
            container.restart(timeout=2)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                container.reload()
                if container.status == "running":
                    return
                time.sleep(0.1)
        except ContainerError:
            raise
        except Exception as exc:
            raise ContainerError(f"重启容器失败：{exc}") from exc
        raise ContainerError("重启后容器未在 5s 内就绪")


def open_clean_session(settings: Settings, container_id: str, *, reset: bool = True) -> CleanKernelSession:
    """在已有容器上开一个干净内核。

    ``reset=False`` 用于**从未被任何人用过**的新容器（一次性使用模式下总是如此）：
    省掉一次重启，且不存在需要清的东西。

    ``session_timeout=None`` 是刻意的：池化后容器租期由 ``lease_idle_ttl_s`` 管，
    上游那个 1 小时的计时器会在租约使用中把连接关掉，属于误杀。
    """
    session = CleanKernelSession(
        lang="python",
        image=settings.image,
        container_id=container_id,
        workdir="/sandbox",
        max_memory=None,  # 复用容器时 mem_limit 无意义，别覆盖池容器的限制
        keep_template=True,
        verbose=False,
        timeout=settings.cell_timeout_s,
        session_timeout=None,
        skip_environment_setup=True,  # 镜像里 .sandbox-venv 已就绪，别再跑 venv/pip
    )
    session._reset_on_open = reset
    session.open()
    return session
