"""认证与登录态：scrypt 密码哈希 + 随机 Bearer token（数据库只存 token 的 SHA-256 摘要）。

- 密码：标准库 hashlib.scrypt + 每账号随机盐；从不存明文，也不存可逆加密。
- 令牌：secrets.token_urlsafe(32) 明文只在登录响应里出现一次（浏览器写进 HttpOnly Cookie）；
  库里存 SHA-256 摘要，有效期由 config.TOKEN_TTL_HOURS 控制（默认 12 小时），过期/logout/revoke_all 后即失效。
- 身份：user_id 一律从令牌解析，路由层不再信任客户端自报的 user_id。
"""

# 中文导读（认证）：
# - AuthError 带中文提示与 HTTP 状态码（400/401/409），路由层捕获后直接转 HTTPException。
# - register()：校验用户名/密码格式 → 哈希入库 → 发令牌；用户名重复返回 409。
# - login()：查账号 → 校验 scrypt 哈希（hmac.compare_digest 防时序侧信道）→ 发令牌；
#   账号不存在与密码错误返回同一句提示，避免枚举用户名。
# - resolve()：按 token 摘要查库 → 校验过期（过期顺手删除）→ 返回 {user_id, role}。
# - seed_account()：启动时幂等创建演示账号（demo-user / demo-user-2），密码只在首次创建时哈希一次。

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from . import config

# 密码最短长度：演示项目取 6，生产应更高并配强度校验。
MIN_PASSWORD_LENGTH = 6
# 用户名规则：3~32 位字母/数字/下划线/连字符（要能兼容 demo-user 这类预置 id）。
_USER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")
# scrypt 参数：n=2^14, r=8, p=1 是 OWASP 常见的交互式登录档位，单次约几十毫秒。
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DK_LEN = 32


class AuthError(ValueError):
    """认证错误：message 可直接展示给用户，status_code 给路由层用。"""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(value: datetime) -> str:
    # 与 storage 里 _now() 同格式：UTC + 秒级精度，字符串比较即可判断过期。
    return value.isoformat(timespec="seconds")


def hash_password(password: str) -> tuple[str, str]:
    """把明文密码哈希成 (hash_hex, salt_hex)，每次调用生成新的随机盐。"""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DK_LEN,
    )
    return digest.hex(), salt.hex()


def verify_password(password: str, password_hash: str, salt_hex: str) -> bool:
    """用同一份盐重算哈希并做常量时间比较。"""
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=bytes.fromhex(salt_hex),
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_DK_LEN,
    )
    return hmac.compare_digest(digest.hex(), password_hash)


def hash_token(token: str) -> str:
    """令牌摘录入库用；明文 token 只在登录/注册响应里给客户端一次。"""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def bearer_token(authorization: str | None) -> str | None:
    """从 Authorization: Bearer <token> 里取出 token；格式不对返回 None。"""
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


def _issue_token(storage: Any, user_id: str) -> dict[str, str]:
    """生成随机令牌，只把摘要写库，返回明文 token 与过期时间。"""
    token = secrets.token_urlsafe(32)
    expires_at = _iso(_now() + timedelta(hours=config.TOKEN_TTL_HOURS))
    storage.save_auth_token(hash_token(token), user_id, expires_at)
    return {"token": token, "expires_at": expires_at}


def _account(storage: Any, user_id: str, role: str) -> dict[str, Any]:
    return {"user_id": user_id, "role": role, **_issue_token(storage, user_id)}


def _validate(user_id: str, password: str) -> None:
    if not _USER_ID_RE.match(user_id):
        raise AuthError("用户名需为 3~32 位字母、数字、下划线或连字符")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AuthError(f"密码至少 {MIN_PASSWORD_LENGTH} 位")


def register(storage: Any, user_id: str, password: str, role: str = "customer") -> dict[str, Any]:
    """注册并自动登录：返回 user_id / role / token / expires_at。"""
    user_id = user_id.strip()
    _validate(user_id, password)
    password_hash, salt = hash_password(password)
    # 依赖存储层唯一键约束：并发注册同一用户名时只有一个能插入成功。
    if not storage.create_auth_user(user_id, password_hash, salt, role):
        raise AuthError("用户名已被注册", 409)
    return _account(storage, user_id, role)


def seed_account(storage: Any, user_id: str, password: str, role: str = "customer") -> None:
    """幂等创建预置演示账号：已存在就跳过（不重置密码，避免覆盖用户改过的密码）。"""
    if storage.get_auth_user(user_id) is not None:
        return
    password_hash, salt = hash_password(password)
    storage.create_auth_user(user_id, password_hash, salt, role)


def login(storage: Any, user_id: str, password: str) -> dict[str, Any]:
    """校验用户名密码并签发新令牌。"""
    row = storage.get_auth_user(user_id.strip())
    # 用户不存在与密码错误返回同一提示，避免被用来枚举账号。
    if row is None or not verify_password(password, row["password_hash"], row["salt"]):
        raise AuthError("用户名或密码错误", 401)
    return _account(storage, row["user_id"], row["role"])


def resolve(storage: Any, token: str | None) -> dict[str, Any] | None:
    """按令牌查当前用户；令牌不存在或已过期返回 None（过期顺手删库）。"""
    if not token:
        return None
    row = storage.get_auth_token(hash_token(token))
    if row is None:
        return None
    if row["expires_at"] <= _iso(_now()):
        storage.delete_auth_token(row["token_hash"])
        return None
    user = storage.get_auth_user(row["user_id"])
    if user is None:
        return None
    return {"user_id": user["user_id"], "role": user["role"], "expires_at": row["expires_at"]}


def logout(storage: Any, token: str | None) -> None:
    """注销当前令牌（只删这一枚，不影响同账号其它设备的登录态）。"""
    if token:
        storage.delete_auth_token(hash_token(token))


def revoke_all(storage: Any, user_id: str) -> int:
    """吊销该用户全部登录令牌（「退出所有设备」）；返回被删除的令牌条数。"""
    return storage.delete_user_tokens(user_id)
