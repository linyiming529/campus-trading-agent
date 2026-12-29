"""同会话回合锁：Redis 分布式实现（跨 worker）+ 单进程内存回退。

对齐上游 commerce-agents 的 RedisTurnLock 语义：
- 抢锁 SET key token NX EX 120：只有键不存在时才写入，并带 TTL，worker 崩溃后自动解锁；
- 释放用 Lua 比较 token 再 DEL：一个回合超过 TTL 时，绝不会误删后来者持有的新锁；
- acquire 返回 None 表示该会话已有回合在跑，路由层回 409。
"""

# 中文导读（回合锁）：
# - 为什么需要它：/api/chat 是 SSE 长流，两个标签页或两个 uvicorn worker 同时写同一个会话，
#   会让消息历史交错、会话版本 CAS 冲突，所以「同一会话同一时刻只允许一个回合」。
# - RedisTurnLock 用 redis.asyncio，键 chat:turn-lock:{session_id}，TTL 由 config 控制（默认 120s）。
# - SessionLocks 是本地无 Redis 时的等价玩具实现：内存字典 + token 校验，但没有 TTL、不能跨进程。
# - make_turn_lock() 按 REDIS_URL 二选一；docker-compose.yml 注入 REDIS_URL，容器里默认走 Redis。

from __future__ import annotations

import secrets
from typing import Any

from . import config

# 释放锁的 Lua 脚本：GET 到的 token 与传入 token 相同才 DEL；整个脚本在 Redis 里原子执行。
_RELEASE_SCRIPT = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


class RedisTurnLock:
    """跨进程/跨容器的每会话回合互斥锁（SET NX EX + Lua compare-and-delete）。"""

    backend_name = "redis"

    def __init__(self, redis_url: str) -> None:
        # 延迟导入：没配 Redis 的环境不必安装 redis 包。
        from redis.asyncio import Redis

        self._redis = Redis.from_url(redis_url, decode_responses=True)
        self._ttl = config.TURN_LOCK_TTL_SECONDS
        self._prefix = config.TURN_LOCK_PREFIX

    def _key(self, session_id: str) -> str:
        return f"{self._prefix}{session_id}"

    async def acquire(self, session_id: str) -> str | None:
        """会话空闲时返回释放 token；已有回合在跑时返回 None。"""
        token = secrets.token_urlsafe(16)
        # NX=仅当键不存在，EX=TTL 秒数；两者一次原子命令完成，避免 SET + EXPIRE 之间的竞态。
        acquired = await self._redis.set(self._key(session_id), token, nx=True, ex=self._ttl)
        return token if acquired else None

    async def release(self, session_id: str, token: str) -> None:
        """只有 token 还匹配时才删键，防止 TTL 过期后的旧回合删掉新回合的锁。"""
        await self._redis.eval(_RELEASE_SCRIPT, 1, self._key(session_id), token)

    async def close(self) -> None:
        await self._redis.aclose()

    async def ttl(self, session_id: str) -> int:
        """仅用于测试/观测：返回当前锁剩余秒数，键不存在返回 -2。"""
        return int(await self._redis.ttl(self._key(session_id)))


class SessionLocks:
    """单进程内存回退：session_id → token 的字典，语义与 Redis 版一致但无 TTL、不跨进程。"""

    backend_name = "memory"

    def __init__(self) -> None:
        self._held: dict[str, str] = {}

    async def acquire(self, session_id: str) -> str | None:
        if session_id in self._held:
            return None
        token = secrets.token_urlsafe(8)
        self._held[session_id] = token
        return token

    async def release(self, session_id: str, token: str) -> None:
        # 同样校验 token，避免误删后来者的锁。
        if self._held.get(session_id) == token:
            self._held.pop(session_id, None)

    async def close(self) -> None:
        return None


def make_turn_lock() -> Any:
    """按 REDIS_URL 选后端；没有配置时回退单进程内存锁，保证本地测试无需外部服务。"""
    url = config.redis_url()
    if url:
        return RedisTurnLock(url)
    return SessionLocks()
