"""请求限流：按「规则名 + 客户端 IP」的固定窗口计数，多 worker 用 Redis 共享，未配置时进程内内存回退。

- 规则由路由层映射（见 main.py 的 _RATE_LIMIT_ROUTES），本模块只负责计数：
  login 10 次/分钟、register 20 次/分钟、product_draft（AI 生成草稿）10 次/分钟。
- Redis 模式：key=ratelimit:{name}:{identity}，INCR + TTL（第一次计数时设置过期），多 worker 共享同一计数；
  超限返回 (False, retry_after 秒)，路由层转 HTTP 429 + Retry-After。
- 内存模式：按窗口分桶计数（bucket = time // window），用于本地无 Redis 的回退与单元测试。
- 测试/压测可用环境变量 RATE_LIMIT_ENABLED=0 关闭（RateLimiter.enabled=False 时直接放行）。
"""

# 中文导读：
# - DEFAULT_RULES：规则名 → (窗口内最多次数, 窗口秒数)。改阈值只动这里。
# - check(name, identity)：先计数再判断；返回 (是否放行, 建议等待秒数)。
# - close()：进程退出时释放 Redis 连接（main.lifespan 调用）。

from __future__ import annotations

import time
from typing import Any

# 默认规则：只在路由层明确映射的入口上生效（见 main._RATE_LIMIT_ROUTES）。
DEFAULT_RULES: dict[str, tuple[int, int]] = {
    "login": (10, 60),  # 登录：同 IP 每分钟最多 10 次，抬高弱密码爆破成本
    "register": (20, 60),  # 注册：同 IP 每分钟最多 20 次，限制批量开号
    "product_draft": (10, 60),  # AI 商品草稿：同 IP 每分钟最多 10 次，限制刷模型额度
}


class RateLimiter:
    """固定窗口限流器；有 redis_url 时跨 worker 共享计数，否则单进程内存计数。"""

    def __init__(
        self,
        *,
        redis_url: str = "",
        enabled: bool = True,
        rules: dict[str, tuple[int, int]] | None = None,
    ) -> None:
        self.enabled = enabled
        # 允许调用方只覆盖个别规则（测试里用小阈值），其余沿用默认规则。
        self.rules = {**DEFAULT_RULES, **(rules or {})}
        self._redis: Any = None
        if redis_url:
            from redis.asyncio import Redis

            self._redis = Redis.from_url(redis_url, decode_responses=True)
        # 内存回退：key=(规则名, 身份) → (窗口编号, 已计数次数)
        self._memory: dict[tuple[str, str], tuple[int, int]] = {}

    async def check(self, name: str, identity: str) -> tuple[bool, int]:
        """记一次请求并返回 (allowed, retry_after_seconds)。"""
        if not self.enabled:
            return True, 0
        limit, window = self.rules[name]
        if self._redis is not None:
            key = f"ratelimit:{name}:{identity}"
            pipe = self._redis.pipeline()
            pipe.incr(key)
            pipe.ttl(key)
            count, ttl = await pipe.execute()
            # 第一次计数（或键意外没有过期时间）时补上 TTL，保证窗口结束后自动恢复。
            if count == 1 or ttl < 0:
                await self._redis.expire(key, window)
                ttl = window
            if count > limit:
                return False, max(1, int(ttl))
            return True, 0
        bucket = int(time.time() // window)
        old_bucket, old_count = self._memory.get((name, identity), (bucket, 0))
        count = old_count + 1 if old_bucket == bucket else 1
        self._memory[(name, identity)] = (bucket, count)
        if count > limit:
            return False, max(1, int((bucket + 1) * window - time.time()))
        return True, 0

    async def close(self) -> None:
        if self._redis is not None:
            await self._redis.aclose()
