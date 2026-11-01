"""登录基础件：密码哈希、令牌签发/校验、文件账号存储。

HTTP 层的接线在 ``test_server_auth.py``；这里只钉纯函数与文件存储的行为，
不碰 FastAPI、不碰 Docker。
"""

from __future__ import annotations

import time
from pathlib import Path

from sandbox_agent.config import Settings
from sandbox_agent.server import auth


def test_password_hash_roundtrip() -> None:
    stored = auth.hash_password("correct horse battery")
    assert stored.startswith("pbkdf2_sha256$")
    assert auth.verify_password("correct horse battery", stored)
    assert not auth.verify_password("wrong password", stored)


def test_password_hash_is_salted() -> None:
    """同一个密码两次哈希结果不同：盐必须随机，否则彩虹表一次打穿。"""
    assert auth.hash_password("same-password") != auth.hash_password("same-password")


def test_verify_rejects_malformed_hash() -> None:
    assert not auth.verify_password("x", "not-a-hash")
    assert not auth.verify_password("x", "pbkdf2_sha256$not-a-number$salt$hash")


def test_token_roundtrip() -> None:
    secret = b"test-secret"
    token = auth.issue_token("alice", secret, ttl_s=60)
    assert auth.read_token(token, secret) == "alice"


def test_token_expired_returns_none() -> None:
    secret = b"test-secret"
    token = auth.issue_token("alice", secret, ttl_s=-1)
    assert auth.read_token(token, secret) is None


def test_token_tampered_returns_none() -> None:
    secret = b"test-secret"
    token = auth.issue_token("alice", secret, ttl_s=60)
    payload, _, signature = token.partition(".")
    assert auth.read_token(f"{payload}.{'A' * len(signature)}", secret) is None
    # 改用户名但保留原签名：验签必须失败
    forged = auth._b64url(b'{"u":"bob","e":9999999999}')
    assert auth.read_token(f"{forged}.{signature}", secret) is None


def test_token_wrong_secret_returns_none() -> None:
    token = auth.issue_token("alice", b"secret-a", ttl_s=60)
    assert auth.read_token(token, b"secret-b") is None


def test_file_user_store_create_and_lookup(tmp_path: Path) -> None:
    store = auth.FileUserStore(tmp_path)
    assert store.create("alice", auth.hash_password("password1"))
    assert store.get_hash("alice") is not None
    assert store.get_hash("bob") is None


def test_file_user_store_rejects_duplicate(tmp_path: Path) -> None:
    store = auth.FileUserStore(tmp_path)
    assert store.create("alice", auth.hash_password("password1"))
    assert not store.create("alice", auth.hash_password("password2"))


def test_file_user_store_survives_corrupt_json(tmp_path: Path) -> None:
    (tmp_path / auth.USERS_FILE).write_text("{broken", encoding="utf-8")
    store = auth.FileUserStore(tmp_path)
    assert store.get_hash("alice") is None
    # 坏文件不应挡住新注册（按空表处理再整体覆写）
    assert store.create("alice", auth.hash_password("password1"))


def test_load_or_create_secret_persists(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_dir=tmp_path, auth_secret=None)
    first = auth.load_or_create_secret(settings)
    assert len(first) >= 32
    assert (tmp_path / auth.SECRET_FILE).is_file()
    # 重启（重新读盘）必须拿到同一个 secret，否则所有登录态都会失效
    assert auth.load_or_create_secret(settings) == first


def test_explicit_secret_wins(tmp_path: Path) -> None:
    settings = Settings(_env_file=None, workspace_dir=tmp_path, auth_secret="explicit-secret")
    assert auth.load_or_create_secret(settings) == b"explicit-secret"
    assert not (tmp_path / auth.SECRET_FILE).exists()


def test_username_pattern() -> None:
    assert auth.USERNAME_RE.match("alice")
    assert auth.USERNAME_RE.match("team-01_b")
    assert not auth.USERNAME_RE.match("a")  # 太短
    assert not auth.USERNAME_RE.match("中文名")
    assert not auth.USERNAME_RE.match("has space")


def test_token_not_valid_forever() -> None:
    """过期比较是绝对时间：签发时 +1 秒，睡一下就必须失效。"""
    secret = b"test-secret"
    token = auth.issue_token("alice", secret, ttl_s=1)
    assert auth.read_token(token, secret) == "alice"
    time.sleep(1.1)
    assert auth.read_token(token, secret) is None
