"""模型调用重试逻辑测试（不访问真实网络）。

验证 app.agent._create_message_with_retry：
- 遇到 APIConnectionError 会按退避重试，成功后返回结果；
- 重试次数用尽后把最后一次异常抛出；
- 非连接类异常不重试，直接抛出。
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

import anthropic
import httpx

from app import agent as agent_module


def _conn_error() -> anthropic.APIConnectionError:
    return anthropic.APIConnectionError(request=httpx.Request("POST", "http://test.local/v1/messages"))


class _FakeMessages:
    def __init__(self, failures: int, error: Exception | None = None) -> None:
        self.failures = failures
        self.error = error
        self.calls = 0

    async def create(self, **kwargs):
        self.calls += 1
        if self.calls <= self.failures:
            raise self.error or _conn_error()
        return {"ok": True, "model": kwargs.get("model")}


class _FakeClient:
    def __init__(self, failures: int, error: Exception | None = None) -> None:
        self.messages = _FakeMessages(failures, error)


class ModelRetryTest(unittest.IsolatedAsyncioTestCase):
    async def test_retries_connection_error_then_succeeds(self) -> None:
        client = _FakeClient(failures=2)
        # 测试里把重试等待改为 0，避免拖慢用例
        with patch.object(agent_module, "MODEL_RETRY_DELAYS", (0, 0, 0, 0)):
            result = await agent_module._create_message_with_retry(
                client, {"model": "deepseek-flash"}
            )
        self.assertEqual(result["model"], "deepseek-flash")
        self.assertEqual(client.messages.calls, 3)

    async def test_raises_after_all_attempts(self) -> None:
        client = _FakeClient(failures=99)
        with patch.object(agent_module, "MODEL_RETRY_DELAYS", (0, 0)):
            with self.assertRaises(anthropic.APIConnectionError):
                await agent_module._create_message_with_retry(client, {"model": "deepseek-flash"})
        # 初始 1 次 + 重试 2 次 = 3 次
        self.assertEqual(client.messages.calls, 3)

    async def test_non_connection_error_is_not_retried(self) -> None:
        client = _FakeClient(failures=99, error=ValueError("bad request"))
        with patch.object(agent_module, "MODEL_RETRY_DELAYS", (0, 0)):
            with self.assertRaises(ValueError):
                await agent_module._create_message_with_retry(client, {"model": "deepseek-flash"})
        self.assertEqual(client.messages.calls, 1)


if __name__ == "__main__":
    unittest.main()
