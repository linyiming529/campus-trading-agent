"""PostgreSQL / Redis 集成测试：在配置了 DATABASE_URL / REDIS_URL 的环境（app 容器）里运行。

PostgreSQL 已是项目唯一数据源（没有 SQLite 回退）；这里直接连主库验证 CAS / 原子累加 /
清除代次与账号唯一键，以及 Redis 的跨进程回合锁语义。测试数据都用随机 key 并在结束时清理。
"""

# 中文导读：
# - PostgresStorageTest：模拟两个 worker 各自 load 同一会话，验证后写者触发 SessionConflictError；
#   验证购物车 ON CONFLICT 累加、记忆清除代次、账号唯一键。
# - RedisTurnLockTest：用两个独立的 RedisTurnLock 实例模拟两个进程，验证互斥、
#   token 校验（旧 token 不能删新锁）与 TTL 自动过期。

from __future__ import annotations

import asyncio
import secrets
import unittest

from app import config
from app.storage import PostgresStorage, SessionConflictError
from app.turn_lock import RedisTurnLock


@unittest.skipUnless(config.database_url(), "未配置 DATABASE_URL，跳过 PostgreSQL 集成测试")
class PostgresStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = PostgresStorage(config.database_url())
        self.tag = secrets.token_urlsafe(4)

    def tearDown(self) -> None:
        self.storage.close()

    def test_backend_and_session_cas(self) -> None:
        self.assertEqual(self.storage.backend_name, "postgres")
        first = self.storage.start_session(f"cas-{self.tag}")
        sid = first["session_id"]
        # 两个 worker 同时持有 version=1，先写者成功、后写者必须冲突。
        worker_a = self.storage.load_session(sid)
        worker_b = self.storage.load_session(sid)
        worker_a["state"]["seen_products"] = {"AR-1001": {"title": "x"}}
        # worker_b 也要真的有改动，否则 save_session 的「无变化短路」会直接返回，测不到 CAS。
        worker_b["state"]["seen_products"] = {"AR-1002": {"title": "y"}}
        self.storage.save_session(worker_a)
        with self.assertRaises(SessionConflictError):
            self.storage.save_session(worker_b)
        self.assertEqual(self.storage.load_session(sid)["version"], 2)
        self.storage.delete_session(sid)

    def test_cart_atomic_accumulation(self) -> None:
        record = self.storage.start_session(f"cart-{self.tag}")
        sid = record["session_id"]
        self.storage.add_cart(sid, "AR-1001", 2)
        self.storage.add_cart(sid, "AR-1001", 3)
        lines = {row["product_id"]: row["quantity"] for row in self.storage.cart_lines(sid, _catalog(self.storage))}
        self.assertEqual(lines.get("AR-1001"), 5)
        self.storage.delete_session(sid)

    def test_clear_memory_generation(self) -> None:
        subject = f"mem-{self.tag}"
        self.storage.upsert_fact(subject, {"key": "k", "value": "v"})
        self.assertEqual(len(self.storage.get_facts(subject)), 1)
        self.storage.clear_memory(subject)
        self.assertEqual(self.storage.get_facts(subject), [])
        self.assertEqual(self.storage.purge_generation(subject), 1)
        self.storage.clear_memory(subject)
        self.assertEqual(self.storage.purge_generation(subject), 2)

    # 注册账号靠唯一键约束防重：并发/重复插入同一个 user_id 时第二次返回 False。
    def test_auth_user_unique_constraint(self) -> None:
        user_id = f"auth-{self.tag}"
        self.assertTrue(self.storage.create_auth_user(user_id, "hash-a", "salt-a", "customer"))
        self.assertFalse(self.storage.create_auth_user(user_id, "hash-b", "salt-b", "customer"))
        row = self.storage.get_auth_user(user_id)
        self.assertEqual(row["password_hash"], "hash-a")
        self.assertEqual(row["role"], "customer")


def _catalog(storage):
    from app.catalog import Catalog

    return Catalog(storage)


@unittest.skipUnless(config.redis_url(), "未配置 REDIS_URL，跳过 Redis 集成测试")
class RedisTurnLockTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        # 两个独立客户端 = 两个进程，锁状态只能通过 Redis 共享。
        self.worker_a = RedisTurnLock(config.redis_url())
        self.worker_b = RedisTurnLock(config.redis_url())
        self.session_id = f"test-{secrets.token_urlsafe(6)}"

    async def asyncTearDown(self) -> None:
        await self.worker_a.close()
        await self.worker_b.close()

    async def test_mutual_exclusion_across_workers(self) -> None:
        token = await self.worker_a.acquire(self.session_id)
        self.assertIsNotNone(token)
        self.assertIsNone(await self.worker_b.acquire(self.session_id))
        # 旧 token 不能释放别人的锁（Lua 比较失败）。
        await self.worker_b.release(self.session_id, "wrong-token")
        self.assertIsNone(await self.worker_b.acquire(self.session_id))
        await self.worker_a.release(self.session_id, token)
        second = await self.worker_b.acquire(self.session_id)
        self.assertIsNotNone(second)
        await self.worker_b.release(self.session_id, second)

    async def test_ttl_bounds_a_crashed_worker(self) -> None:
        # 把 TTL 压到 2 秒，验证崩溃后 Redis 自动解锁、无需人工干预。
        self.worker_a._ttl = 2
        token = await self.worker_a.acquire(self.session_id)
        self.assertIsNotNone(token)
        ttl = await self.worker_a.ttl(self.session_id)
        self.assertIn(ttl, (1, 2))
        self.assertIsNone(await self.worker_b.acquire(self.session_id))
        await asyncio.sleep(2.2)
        recovered = await self.worker_b.acquire(self.session_id)
        self.assertIsNotNone(recovered)
        await self.worker_b.release(self.session_id, recovered)
