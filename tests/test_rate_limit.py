"""限流中间件测试：用内存模式 RateLimiter 替换全局限流器，验证 429、Retry-After 与规则隔离。

真实 Redis 模式的限流在容器里用 curl 冒烟验证（见 README）；单元测试用内存回退避免依赖外部服务。
"""

# 中文导读：
# - 全局测试环境设 RATE_LIMIT_ENABLED=0（其它测试不被限流）；本文件把 main.rate_limiter 替换成
#   enabled=True 的内存限流器，并给 login/register 配了很小的阈值方便断言。
# - 断言：前 N 次正常返回业务状态码（401/200/409），第 N+1 次返回 429 + Retry-After + 中文 detail；
#   不同规则的计数互相独立。

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault(
    "APP_DB_PATH",
    str(pathlib.Path(tempfile.gettempdir()) / "campus_trading_test_api.db"),
)
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.rate_limit import RateLimiter  # noqa: E402


class RateLimitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)

    def test_login_rate_limited_with_retry_after(self) -> None:
        # 只把 login 收紧到 3 次/分钟，其它规则沿用默认值
        limiter = RateLimiter(redis_url="", enabled=True, rules={"login": (3, 60)})
        with patch.object(main, "rate_limiter", limiter):
            for _ in range(3):
                response = self.client.post(
                    "/api/auth/login",
                    json={"user_id": "ghost-no-user", "password": "wrong-pass"},
                )
                self.assertEqual(response.status_code, 401)
            blocked = self.client.post(
                "/api/auth/login",
                json={"user_id": "ghost-no-user", "password": "wrong-pass"},
            )
            self.assertEqual(blocked.status_code, 429)
            self.assertIn("Retry-After", blocked.headers)
            self.assertGreaterEqual(int(blocked.headers["Retry-After"]), 1)
            self.assertIn("频繁", blocked.json()["detail"])

            # 登录限流不影响其它规则：第一次注册不会被 429
            reg = self.client.post(
                "/api/auth/register", json={"user_id": "rl-isolated", "password": "secret123"}
            )
            self.assertNotEqual(reg.status_code, 429)

    def test_register_rule_is_independent(self) -> None:
        limiter = RateLimiter(redis_url="", enabled=True, rules={"register": (1, 60)})
        with patch.object(main, "rate_limiter", limiter):
            first = self.client.post(
                "/api/auth/register", json={"user_id": "rl-second", "password": "secret123"}
            )
            self.assertNotEqual(first.status_code, 429)
            second = self.client.post(
                "/api/auth/register", json={"user_id": "rl-third", "password": "secret123"}
            )
            self.assertEqual(second.status_code, 429)

    def test_disabled_limiter_allows_everything(self) -> None:
        limiter = RateLimiter(redis_url="", enabled=False, rules={"login": (1, 60)})
        with patch.object(main, "rate_limiter", limiter):
            for _ in range(4):
                response = self.client.post(
                    "/api/auth/login",
                    json={"user_id": "ghost-no-user", "password": "wrong-pass"},
                )
                self.assertEqual(response.status_code, 401)


if __name__ == "__main__":
    unittest.main()
