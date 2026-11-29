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
import shlex
import time

from llm_sandbox import InteractiveSandboxSession
from llm_sandbox.exceptions import ContainerError
from llm_sandbox.interactive import _INTERACTIVE_RUNNER_SCRIPT

from ..config import Settings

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


class CleanKernelSession(InteractiveSandboxSession):
    """接入已有容器，并保证拿到的内核不携带上一个租户的任何状态。"""

    #: 全新容器不必清理；复用容器才需要（由 open_clean_session 设置）
    _reset_on_open: bool = True

    def _bootstrap_runtime(self) -> None:
        if self._reset_on_open:
            self._reset_container()
        super()._bootstrap_runtime()

    def _handle_timeout(self) -> None:
        """超时只中断当前 cell。

        上游在 ``using_existing_container`` 时会把 ``_handle_timeout`` 实现成
        ``close()``（断开连接），而容器是池的资产、不能因为一次执行超时就半关闭。
        容器是否还健康由 ``SandboxRuntime._probe()`` 判断。
        """
        self._interrupt_runner()

    def _upload_runner_script(self) -> None:
        """以**容器用户**的身份写 runner 脚本，而不是走 ``put_archive``。

        上游 ``interactive.py`` 的实现是 ``NamedTemporaryFile(delete=False)`` + ``copy_to_runtime``：
        宿主临时文件在 POSIX 上是 0600，tar 成员把权限位带进容器，而 ``put_archive`` 又由
        dockerd 以 root 解包——落盘就成了 root 属主 + 0600。容器改成非 root 账号后，
        uid 1000 既读不到也 chown 不了（``cap_drop: ALL``），内核会以
        ``Failed to start interactive runtime`` 告终。

        这里改由容器用户自己执行 python 写文件：属主与权限天然一致，且不依赖任何
        上游的私有 helper。脚本正文来自上游常量，属于可信内容；用 base64 传递是为了
        避免引号/换行在 shell 里被二次解释。
        """
        encoded = base64.b64encode(_INTERACTIVE_RUNNER_SCRIPT.encode("utf-8")).decode("ascii")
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
