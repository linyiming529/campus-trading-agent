"""认证与数据隔离测试：注册/登录/退出、令牌过期、会话归属校验、订单只属于自己。

本地跑用 SQLite 临时库（与 test_api.py 同一个 APP_DB_PATH），容器里跑自动切到
PostgreSQL；测试不依赖真实模型。
"""

# 中文导读：
# - 用 TestClient 走真实 HTTP：先注册/登录拿 Bearer 令牌，再验证 C 端接口的认证与归属。
# - 重点覆盖越权场景：请求体伪造 user_id 无效；拿别人的 session_id 访问返回 403；
#   两个演示账号各自只能看到自己的订单；令牌过期/注销后立即 401。

from __future__ import annotations

import os
import pathlib
import secrets
import tempfile
import unittest
from datetime import UTC, datetime, timedelta

# 与 test_api.py 共用同一个临时库路径（它先导入并重建库）；这里不 unlink，只兜底路径。
# 测试套件关闭限流（限流单独由 test_rate_limit.py 用内存限流器覆盖），避免多次登录/注册触发 429。
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault(
    "APP_DB_PATH",
    str(pathlib.Path(tempfile.gettempdir()) / "campus_trading_test_api.db"),
)

from fastapi.testclient import TestClient  # noqa: E402

from app import auth, main  # noqa: E402


class AuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)
        # 随机后缀：PostgreSQL 是持久卷，固定用户名重复运行会触发 409。
        cls.tag = secrets.token_hex(3)

    def _bearer(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    def _register(self, user_id: str, password: str = "secret123") -> dict:
        response = self.client.post(
            "/api/auth/register", json={"user_id": user_id, "password": password}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _login(self, user_id: str, password: str) -> dict[str, str]:
        response = self.client.post(
            "/api/auth/login", json={"user_id": user_id, "password": password}
        )
        self.assertEqual(response.status_code, 200, response.text)
        return self._bearer(response.json()["token"])

    # 注册即登录 → 重复注册 409 → 错密码 401 → 正确密码 200 → me → 退出后令牌失效。
    def test_register_login_logout_and_me(self) -> None:
        user_id = f"alice-{self.tag}"
        data = self._register(user_id)
        self.assertEqual(data["user_id"], user_id)
        self.assertEqual(data["role"], "customer")
        self.assertGreaterEqual(len(data["token"]), 32)
        # 库里存的不是明文令牌，而是它的 SHA-256 摘要
        self.assertIsNone(main.storage.get_auth_token(data["token"]))
        self.assertIsNotNone(main.storage.get_auth_token(auth.hash_token(data["token"])))

        duplicate = self.client.post(
            "/api/auth/register", json={"user_id": user_id, "password": "secret123"}
        )
        self.assertEqual(duplicate.status_code, 409)

        bad = self.client.post(
            "/api/auth/login", json={"user_id": user_id, "password": "wrong-pass"}
        )
        self.assertEqual(bad.status_code, 401)
        # 不存在的用户与密码错误返回同一提示，避免枚举账号
        missing = self.client.post(
            "/api/auth/login", json={"user_id": f"ghost-{self.tag}", "password": "secret123"}
        )
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.json()["detail"], bad.json()["detail"])

        headers = self._login(user_id, "secret123")
        me = self.client.get("/api/auth/me", headers=headers)
        self.assertEqual(me.status_code, 200)
        self.assertEqual(me.json()["user_id"], user_id)

        out = self.client.post("/api/auth/logout", headers=headers)
        self.assertEqual(out.status_code, 200)
        self.assertEqual(self.client.get("/api/auth/me", headers=headers).status_code, 401)

    # 用户名/密码格式校验。
    def test_register_validation(self) -> None:
        short = self.client.post("/api/auth/register", json={"user_id": "ab", "password": "secret123"})
        self.assertEqual(short.status_code, 400)
        bad_chars = self.client.post(
            "/api/auth/register", json={"user_id": "bad name!", "password": "secret123"}
        )
        self.assertEqual(bad_chars.status_code, 400)
        weak = self.client.post(
            "/api/auth/register", json={"user_id": f"bob-{self.tag}", "password": "123"}
        )
        self.assertEqual(weak.status_code, 400)

    # 未登录或伪造令牌访问受保护接口 → 401。
    def test_protected_routes_require_login(self) -> None:
        # 前面用例登录过，TestClient 共享 cookie jar；这里先清掉 Cookie 才能验证「未登录」。
        self.client.cookies.clear()
        self.assertEqual(self.client.post("/api/session").status_code, 401)
        self.assertEqual(self.client.get("/api/orders").status_code, 401)
        self.assertEqual(self.client.get("/api/me/orders").status_code, 401)
        self.assertEqual(self.client.get("/api/cart").status_code, 401)
        forged = self._bearer("not-a-real-token")
        self.assertEqual(self.client.get("/api/me/orders", headers=forged).status_code, 401)
        self.assertEqual(self.client.post("/api/session", headers=forged).status_code, 401)

    # 身份只认令牌：请求体里伪造 user_id 无效；拿别人的 session_id 访问返回 403。
    def test_identity_comes_from_token_and_session_ownership_is_checked(self) -> None:
        user_id = f"carol-{self.tag}"
        carol = self._register(user_id)
        headers = self._bearer(carol["token"])

        # 请求体里写 demo-user 也没用，会话仍属于令牌里的 carol
        session = self.client.post(
            "/api/session", json={"user_id": "demo-user"}, headers=headers
        ).json()
        self.assertEqual(session["user_id"], user_id)
        # 新注册用户没有预置订单，/api/me/orders 返回空列表
        mine = self.client.get("/api/me/orders", headers=headers)
        self.assertEqual(mine.status_code, 200)
        self.assertEqual(mine.json()["orders"], [])

        # Priya 的会话 + Carol 的令牌 → 403（会话归属校验）
        priya = self._login("demo-user", "priya123")
        priya_session = self.client.post("/api/session", json={}, headers=priya).json()
        stolen = self.client.get(
            "/api/cart",
            headers={**headers, "X-Session-Id": priya_session["session_id"]},
        )
        self.assertEqual(stolen.status_code, 403)

    # 两个演示账号只能看到自己的订单。
    def test_orders_are_scoped_to_user(self) -> None:
        priya = self._login("demo-user", "priya123")
        sam = self._login("demo-user-2", "sam123")
        priya_orders = self.client.get("/api/me/orders", headers=priya).json()["orders"]
        sam_orders = self.client.get("/api/me/orders", headers=sam).json()["orders"]
        # 演示账号也可能有真实下单的新订单（持久库），所以断言「包含演示订单 + 只属于自己的订单 + 不含对方订单」。
        priya_ids = {o["order_id"] for o in priya_orders}
        sam_ids = {o["order_id"] for o in sam_orders}
        self.assertTrue({"ORD-1001", "ORD-1002"} <= priya_ids)
        self.assertTrue({"ORD-1003", "ORD-1004"} <= sam_ids)
        self.assertFalse(priya_ids & {"ORD-1003", "ORD-1004"})
        self.assertFalse(sam_ids & {"ORD-1001", "ORD-1002"})
        self.assertTrue(all(o["user_id"] == "demo-user" for o in priya_orders))
        self.assertTrue(all(o["user_id"] == "demo-user-2" for o in sam_orders))
        # 会话内订单接口同样按登录用户过滤
        session = self.client.post("/api/session", json={}, headers=priya).json()
        in_session = self.client.get(
            "/api/orders", headers={**priya, "X-Session-Id": session["session_id"]}
        ).json()["orders"]
        in_session_ids = {o["order_id"] for o in in_session}
        self.assertTrue({"ORD-1001", "ORD-1002"} <= in_session_ids)
        self.assertFalse(in_session_ids & {"ORD-1003", "ORD-1004"})
        self.assertTrue(all(o["user_id"] == "demo-user" for o in in_session))

    # Cookie 认证：登录/注册写 HttpOnly + SameSite=Lax Cookie；revoke-all 吊销该账号全部令牌并清 Cookie。
    def test_cookie_auth_revoke_all_and_short_ttl(self) -> None:
        from datetime import UTC, datetime

        user_id = f"cookie-{self.tag}"
        reg = self.client.post("/api/auth/register", json={"user_id": user_id, "password": "secret123"})
        self.assertEqual(reg.status_code, 200, reg.text)
        set_cookie = reg.headers.get("set-cookie", "")
        self.assertIn("campus_session=", set_cookie)
        self.assertIn("HttpOnly", set_cookie)
        self.assertIn("SameSite=lax", set_cookie)
        # 令牌有效期已缩短到 config.TOKEN_TTL_HOURS（默认 12 小时）
        expires_at = datetime.fromisoformat(reg.json()["expires_at"])
        delta = (expires_at - datetime.now(UTC)).total_seconds()
        self.assertGreater(delta, 0)
        self.assertLessEqual(delta, main.config.TOKEN_TTL_HOURS * 3600 + 60)

        # 另一台设备（独立客户端 + Bearer）再登录拿一枚令牌
        other = TestClient(main.app)
        login_b = other.post("/api/auth/login", json={"user_id": user_id, "password": "secret123"})
        self.assertEqual(login_b.status_code, 200, login_b.text)
        token_b = login_b.json()["token"]

        # 当前客户端不传 Authorization，只靠注册时写入的 Cookie 就能通过认证
        me = self.client.get("/api/auth/me")
        self.assertEqual(me.status_code, 200, me.text)
        self.assertEqual(me.json()["user_id"], user_id)

        # 吊销全部令牌：两枚都给吊销，Cookie 也被清除
        revoked = self.client.post("/api/auth/revoke-all")
        self.assertEqual(revoked.status_code, 200)
        self.assertGreaterEqual(revoked.json()["revoked"], 2)
        self.assertEqual(self.client.get("/api/auth/me").status_code, 401)
        self.assertEqual(other.get("/api/auth/me", headers=self._bearer(token_b)).status_code, 401)
        self.client.cookies.clear()

    # 归属隔离（HTTP 层）：新卖家看不到 demo-user 的商品，也不能批准 demo-user 的变更。
    def test_seller_cannot_touch_others_listings_or_changes(self) -> None:
        user_id = f"seller2-{self.tag}"
        account = self._register(user_id)
        headers = self._bearer(account["token"])
        merchant = self.client.post("/api/merchant/session", headers=headers).json()
        m_headers = {**headers, "X-Session-Id": merchant["session_id"]}

        listings = self.client.get("/api/merchant/listings", headers=m_headers).json()["listings"]
        self.assertFalse(any(item["product_id"] == "AR-1005" for item in listings))
        self.assertEqual(self.client.get("/api/merchant/listings/AR-1005", headers=m_headers).status_code, 404)

        # demo-user 暂存一个库存变更，新卖家尝试批准 → 400 且库存不变
        before_stock = main.catalog.by_id["AR-1005"].stock
        change = main.merchant_service.stage_inventory_action(
            "AR-1005", before_stock + 7, actor="demo-user"
        )
        denied = self.client.post(
            f"/api/merchant/changes/{change['change_id']}/apply", headers=m_headers
        )
        self.assertEqual(denied.status_code, 400)
        self.assertIn("无权", denied.json()["detail"])
        self.assertEqual(main.catalog.by_id["AR-1005"].stock, before_stock)
        # 清理：demo-user 自己丢弃该变更，避免挂在待审批里
        main.merchant_service.discard_change(change["change_id"], actor="demo-user")


    # 过期令牌：401，且解析时顺手把过期行从库里删掉。
    def test_expired_token_is_rejected_and_cleaned(self) -> None:
        user_id = f"dave-{self.tag}"
        data = self._register(user_id)
        token_hash = auth.hash_token(data["token"])
        expired_at = (datetime.now(UTC) - timedelta(seconds=1)).isoformat(timespec="seconds")
        main.storage.save_auth_token(token_hash, user_id, expired_at)
        response = self.client.get("/api/auth/me", headers=self._bearer(data["token"]))
        self.assertEqual(response.status_code, 401)
        self.assertIsNone(main.storage.get_auth_token(token_hash))


    # 商家端与 C 端共用登录：未登录 401；任何登录账号都可开卖家会话，运营人显示自己的名字。
    def test_merchant_session_requires_login_and_binds_to_user(self) -> None:
        # TestClient 共享 cookie jar，前面的用例登录过；先清 Cookie 才能验证「未登录」。
        self.client.cookies.clear()
        self.assertEqual(self.client.post("/api/merchant/session").status_code, 401)
        user_id = f"seller-{self.tag}"
        account = self._register(user_id)
        headers = self._bearer(account["token"])
        session = self.client.post("/api/merchant/session", headers=headers)
        self.assertEqual(session.status_code, 200)
        data = session.json()
        # 新注册用户没有画像，显示名默认「访客」
        self.assertEqual(data["operator"], "访客")
        self.assertEqual(data["store"], "郑大二手集市")
        merchant_headers = {**headers, "X-Session-Id": data["session_id"]}
        self.assertEqual(self.client.get("/api/merchant/overview", headers=merchant_headers).status_code, 200)

        # 会话类型隔离：商家会话不能调 C 端接口，C 端会话也不能调商家接口
        self.assertEqual(self.client.get("/api/cart", headers=merchant_headers).status_code, 403)
        c_session = self.client.post("/api/session", json={}, headers=headers).json()
        c_headers = {**headers, "X-Session-Id": c_session["session_id"]}
        self.assertEqual(self.client.get("/api/merchant/overview", headers=c_headers).status_code, 403)

        # 别人的商家会话：Priya 的令牌 + seller 的商家会话 → 403
        priya = self._login("demo-user", "priya123")
        stolen = self.client.get(
            "/api/merchant/overview", headers={**priya, "X-Session-Id": data["session_id"]}
        )
        self.assertEqual(stolen.status_code, 403)

    # 同一账号既是买家也是卖家：C 端与商家端共享同一份长期记忆（同一个 user_id）。
    def test_same_account_shares_memory_between_buyer_and_seller(self) -> None:
        user_id = f"both-{self.tag}"
        account = self._register(user_id)
        headers = self._bearer(account["token"])
        # 先在 C 端会话里有一份长期记忆（直接写库，等价于 C 端 save_memory 工具写入）
        main.storage.upsert_fact(user_id, {"key": "campus_tip", "value": "周三下午在图书馆摆摊"})
        c_session = self.client.post("/api/session", json={}, headers=headers).json()
        c_headers = {**headers, "X-Session-Id": c_session["session_id"]}
        facts = self.client.get("/api/memory", headers=c_headers).json()["facts"]
        self.assertTrue(any(f["key"] == "campus_tip" for f in facts))

        # 同一账号进入商家后台：商家端记忆接口看到的是同一份记忆
        merchant = self.client.post("/api/merchant/session", headers=headers).json()
        m_headers = {**headers, "X-Session-Id": merchant["session_id"]}
        m_facts = self.client.get("/api/merchant/memory", headers=m_headers).json()["facts"]
        self.assertTrue(any(f["key"] == "campus_tip" for f in m_facts))
        # 商家端改一条记忆，C 端立刻能看到（同一个 subject_id）
        edited = self.client.patch(
            "/api/merchant/memory",
            headers=m_headers,
            json={"key": "campus_tip", "value": "周四傍晚在宿舍楼下摆摊"},
        )
        self.assertEqual(edited.status_code, 200)
        c_facts = self.client.get("/api/memory", headers=c_headers).json()["facts"]
        self.assertEqual(
            next(f["value"] for f in c_facts if f["key"] == "campus_tip"),
            "周四傍晚在宿舍楼下摆摊",
        )

    # 演示账号 demo-user：C 端能看到自己的订单，商家端订单异常里也能看到同一单（同一份数据）。
    def test_demo_account_both_buyer_and_seller_shares_orders(self) -> None:
        headers = self._login("demo-user", "priya123")
        merchant = self.client.post("/api/merchant/session", headers=headers).json()
        self.assertEqual(merchant["operator"], "Priya")
        m_headers = {**headers, "X-Session-Id": merchant["session_id"]}
        overview = self.client.get("/api/merchant/overview", headers=m_headers).json()
        self.assertEqual(overview["merchant"]["operator"], "Priya")
        issue_ids = {item.get("order_id") for item in overview["needs_attention"]["order_issues"]}
        self.assertIn("ORD-1002", issue_ids)  # 买家 Priya 的延误订单出现在商家端订单异常里


if __name__ == "__main__":
    unittest.main()
