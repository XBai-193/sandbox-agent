"""Web 端登录：密码校验、无状态签名令牌、用户账号存储。

这一层是 HTTP 边界上的**真安全边界**（与 ``sandbox/policy.py`` 的 advisory 定位相反）：
cookie 验不过就进不来，所有 ``/api/*`` 会话端点都以这里的结论为准。

为什么不用 passlib / pyjwt：依赖表是刻意冻结的（供应链风险，见 README §6），
``hashlib.pbkdf2_hmac`` 与 ``hmac`` 都是 stdlib，够用且没有升级面。令牌是无状态
HMAC 签名：重启不掉登录态，代价是无法单独吊销某次登录（换 secret 等于全员下线，
这是有意的取舍，见 ADR-024）。

账号存储跟随后端配置（同理历史存储，ADR-023 的双后端模式）：``pg_enabled`` 时存
``users`` 表，否则存 ``workspace/.users.json``。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..config import Settings

logger = logging.getLogger(__name__)

AUTH_COOKIE = "sbx_agent_auth"
SECRET_FILE = ".auth_secret"
USERS_FILE = ".users.json"

# 用户名限定 ASCII：要进 cookie 载荷与 PG 主键，收紧字符集省掉一大堆归一化坑
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{2,32}$")

# 免登录路径：health 给监控探针；auth/* 是登录入口与状态查询（前端靠 me 决定渲染
# 登录页还是主界面）；其余非 /api/* 是 SPA 外壳与静态资源——外壳必须公开，
# 否则未登录用户连登录页都加载不出来。docs/openapi 不在白名单里，登录后可见。
PUBLIC_PATHS = frozenset(
    {
        "/api/health",
        "/api/auth/me",
        "/api/auth/login",
        "/api/auth/register",
        "/api/auth/logout",
    }
)

_ALGO = "pbkdf2_sha256"
# OWASP 对 PBKDF2-HMAC-SHA256 的建议是 60 万次（2023）；这里取 20 万是本地登录的
# 折中：单次约 60~100ms，登录/注册各一次，体验与暴力破解成本都还能接受
_PBKDF2_ITERATIONS = 200_000


# --------------------------------------------------------------------------- 密码
def hash_password(password: str) -> str:
    """格式自描述迭代次数的哈希串：``pbkdf2_sha256$迭代$盐$哈希``。

    自描述是为了以后能提高迭代次数而不作废旧账号——verify 按串里的数字跑。
    """
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("ascii"), _PBKDF2_ITERATIONS
    )
    return f"{_ALGO}${_PBKDF2_ITERATIONS}${salt}${digest.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """校验密码；格式损坏一律按不匹配处理（宁可直接拒绝）。"""
    try:
        algo, iterations, salt, expected = stored.split("$", 3)
        rounds = int(iterations)
    except ValueError:
        return False
    if algo != _ALGO or rounds <= 0:
        return False
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), rounds)
    return hmac.compare_digest(digest.hex(), expected)


_dummy_hash: str | None = None


def dummy_hash() -> str:
    """不存在的用户名也走一次等价的哈希校验，避免用响应耗时探测账号是否存在。

    惰性生成而不是模块级常量：一次 20 万次迭代约 60~100ms，不该让 CLI 之类的
    非 HTTP 入口付这个启动成本。
    """
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_hex(16))
    return _dummy_hash


# --------------------------------------------------------------------------- 令牌
def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _un_b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def issue_token(username: str, secret: bytes, ttl_s: int) -> str:
    """签发 ``载荷.签名`` 形式的令牌；载荷里只放用户名与绝对过期时间。"""
    payload = _b64url(
        json.dumps(
            {"u": username, "e": int(time.time()) + ttl_s}, separators=(",", ":")
        ).encode("utf-8")
    )
    signature = _b64url(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
    return f"{payload}.{signature}"


def read_token(token: str | None, secret: bytes) -> str | None:
    """验签 + 过期检查，返回用户名；任何异常都按未登录处理。"""
    if not token or "." not in token:
        return None
    payload, _, signature = token.partition(".")
    expected = _b64url(hmac.new(secret, payload.encode("ascii"), hashlib.sha256).digest())
    if not hmac.compare_digest(signature, expected):
        return None
    try:
        data = json.loads(_un_b64url(payload))
    except (ValueError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or int(data.get("e") or 0) < time.time():
        return None
    username = data.get("u")
    return username if isinstance(username, str) and username else None


def load_or_create_secret(settings: Settings) -> bytes:
    """显式配置优先；否则读 ``workspace/.auth_secret``；都没有就生成并固化。

    不落盘的话每次重启 secret 都变，所有浏览器会被踢回登录页。
    """
    if settings.auth_secret is not None:
        return settings.auth_secret.get_secret_value().encode("utf-8")
    path = settings.workspace_dir / SECRET_FILE
    try:
        existing = path.read_text(encoding="utf-8").strip()
    except OSError:
        existing = ""
    if existing:
        return existing.encode("utf-8")
    generated = secrets.token_hex(32)
    path.parent.mkdir(parents=True, exist_ok=True)
    # 与 store.write_state 同一套写法：进程内唯一临时名 + 原子改名
    temp = path.parent / f"{path.name}.{threading.get_ident()}.tmp"
    temp.write_text(generated, encoding="utf-8")
    temp.replace(path)
    logger.warning(
        "未配置 SANDBOX_AGENT_AUTH_SECRET，已生成签名密钥并写入 %s（换掉它会让所有登录态失效）",
        path,
    )
    return generated.encode("utf-8")


# --------------------------------------------------------------------------- 账号
class FileUserStore:
    """账号存 ``workspace/.users.json``（点文件，不匹配会话目录正则，不会混进列表）。"""

    def __init__(self, workspace_dir: Path) -> None:
        self._path = workspace_dir / USERS_FILE
        # 注册是"查重名 → 插入"，不加锁两个并发注册会都看到"没有这个名字"
        self._lock = threading.Lock()

    def _load(self) -> dict[str, dict[str, str]]:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError):
            logger.warning("用户文件损坏，按空账号表处理：%s", self._path)
            return {}
        users = data.get("users") if isinstance(data, dict) else None
        return users if isinstance(users, dict) else {}

    def _save(self, users: dict[str, dict[str, str]]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._path.parent / f"{self._path.name}.{threading.get_ident()}.tmp"
        temp.write_text(
            json.dumps({"users": users}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temp.replace(self._path)

    def create(self, username: str, password_hash: str) -> bool:
        """登记账号；重名返回 False。"""
        with self._lock:
            users = self._load()
            if username in users:
                return False
            users[username] = {
                "password_hash": password_hash,
                "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
            }
            self._save(users)
            return True

    def get_hash(self, username: str) -> str | None:
        entry = self._load().get(username)
        return str(entry.get("password_hash")) if isinstance(entry, dict) else None


class PgUserStore:
    """账号存 PG ``users`` 表（与历史共用连接池）。"""

    def __init__(self, settings: Settings, pool: Any | None = None) -> None:
        if pool is None:
            from .history.pg import build_pool

            pool, self._owns_pool = build_pool(settings), True
        else:
            self._owns_pool = False
        self._pool = pool

    def create(self, username: str, password_hash: str) -> bool:
        """登记账号；重名返回 False（靠主键冲突判定，天然防并发重复注册）。"""
        with self._pool.connection() as conn:
            cursor = conn.execute(
                "INSERT INTO users (username, password_hash) VALUES (%s, %s)"
                " ON CONFLICT (username) DO NOTHING",
                (username, password_hash),
            )
            return cursor.rowcount > 0

    def get_hash(self, username: str) -> str | None:
        with self._pool.connection() as conn:
            row = conn.execute(
                "SELECT password_hash FROM users WHERE username = %s", (username,)
            ).fetchone()
        return str(row["password_hash"]) if row else None

    def close(self) -> None:
        if self._owns_pool:
            self._pool.close()


def make_user_store(settings: Settings, pool: Any | None = None) -> FileUserStore | PgUserStore:
    """按配置选账号后端；``pool`` 由 app 的 lifespan 传入时复用同一个连接池。"""
    if settings.pg_enabled:
        return PgUserStore(settings, pool=pool)
    return FileUserStore(settings.workspace_dir)


class LoginThrottle:
    """登录失败退避：进程内滑动窗口，按 用户名|客户端IP 计数。

    只防在线字典攻击，不做账号锁定（锁定会被用来 DoS 别人）。多副本部署时
    每个副本各记一份，真正的全局限速要放到网关（README 已声明单进程）。
    """

    def __init__(
        self,
        *,
        max_failures: int = 5,
        window_s: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_failures = max(1, max_failures)
        self._window_s = max(1.0, window_s)
        self._clock = clock
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def retry_after(self, key: str) -> float | None:
        """还要等多少秒才能再试；窗口内失败次数不足则返回 None。"""
        with self._lock:
            stamps = self._prune(key)
            if len(stamps) < self._max_failures:
                return None
            return max(1.0, stamps[0] + self._window_s - self._clock())

    def record_failure(self, key: str) -> None:
        with self._lock:
            stamps = self._prune(key)
            stamps.append(self._clock())
            self._failures[key] = stamps

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)

    def _prune(self, key: str) -> list[float]:
        """返回窗口内的失败时刻（并顺手把过期条目清掉）。"""
        now = self._clock()
        stamps = [stamp for stamp in self._failures.get(key, []) if now - stamp < self._window_s]
        if stamps:
            self._failures[key] = stamps
        else:
            self._failures.pop(key, None)
        return stamps
