"""FastAPI 路由冒烟测试：不调用真实模型，验证会话/购物车/券/商家审批/记忆接口。"""

# 中文导读（FastAPI 路由冒烟测试）：
# - 用 TestClient 直接调路由，不调用真实模型；模型聊天接口只验证没有 Key 时返回 SSE error 事件而不是 500。
# - 覆盖：健康检查与会话、按钮加购的 provenance 闸门、记忆查改删与订单、商家概览与批准生效流程。

from __future__ import annotations

import os
import pathlib
import tempfile
import unittest
from unittest.mock import patch

# 测试套件关闭限流（限流单独由 test_rate_limit.py 用内存限流器覆盖），避免多次登录/注册触发 429。
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault("APP_DB_PATH", str(pathlib.Path(tempfile.gettempdir()) / "campus_trading_test_api.db"))
try:
    os.unlink(os.environ["APP_DB_PATH"])
except OSError:
    pass

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.gates import remember_products  # noqa: E402


# 注意：测试库路径在导入 app.main 之前就设好（APP_DB_PATH 指向临时文件），避免污染项目数据库。
class ApiSmokeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)

    # 登录预置演示账号（默认 demo-user/priya123），返回带 Authorization 的请求头。
    def _login(self, user_id: str = "demo-user", password: str = "priya123") -> dict[str, str]:
        response = self.client.post("/api/auth/login", json={"user_id": user_id, "password": password})
        self.assertEqual(response.status_code, 200, response.text)
        return {"Authorization": f"Bearer {response.json()['token']}"}

    # C 端请求现在同时需要登录令牌（身份）与会话 id（会话），返回的 headers 两者都带。
    def _storefront_session(self) -> tuple[dict, dict]:
        auth_headers = self._login()
        response = self.client.post("/api/session", json={}, headers=auth_headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        return data, {"X-Session-Id": data["session_id"], **auth_headers}

    # 商家端与 C 端共用同一套登录：先登录 demo-user，再创建商家会话（kind=merchant）。
    def _merchant_session(self) -> tuple[dict, dict]:
        auth_headers = self._login()
        response = self.client.post("/api/merchant/session", headers=auth_headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        return data, {"X-Session-Id": data["session_id"], **auth_headers}

    # 健康检查返回模型/商品数；POST /api/session 返回 session_id 与用户画像。
    def test_health_and_session_start(self) -> None:
        health = self.client.get("/api/health").json()
        self.assertTrue(health["ok"])
        # 健康检查是未认证接口，不能回传数据库连接串等敏感信息
        self.assertNotIn("database", health)
        # 统一安全响应头（CSP 禁止内联脚本、frame-ancestors 防嵌套）
        csp = self.client.get("/api/health").headers.get("content-security-policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        # 内置 21 件；AI 新增商品会持久化到库里，所以断言下限而不是写死 21。
        self.assertGreaterEqual(health["products"], 21)
        self.assertEqual(health["coupons"], 5)
        data, headers = self._storefront_session()
        self.assertEqual(len(data["session_id"]), 32)
        self.assertEqual(data["name"], "Priya")
        self.assertEqual(data["tier"], "校园认证会员")
        missing = self.client.get("/api/cart")
        self.assertEqual(missing.status_code, 401)

    # 未在会话里见过的商品点按钮加购返回 400；先 GET /api/products 搜索后（或用 seen 状态）才能加购成功。
    def test_cart_provenance_gate_and_add_after_seen(self) -> None:
        _, headers = self._storefront_session()
        blocked = self.client.post("/api/cart/add", headers=headers, json={"product_id": "AR-1001", "quantity": 1})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("没有出现在本次会话", blocked.json()["detail"])

        session_id = headers["X-Session-Id"]
        record = main.storage.load_session(session_id)
        remember_products(record["state"], [main.catalog.by_id["AR-1001"]])
        main.storage.save_session(record)

        added = self.client.post(
            "/api/cart/add", headers=headers, json={"product_id": "AR-1001", "quantity": 1}
        )
        self.assertEqual(added.status_code, 200)
        body = added.json()
        self.assertEqual(body["cart"]["item_count"], 1)
        nxt = body["coupons"]["next"]
        self.assertEqual(nxt["coupon_id"], "CP02")
        self.assertEqual(nxt["addons"][0]["product_id"], "AR-1017")

        cart = self.client.get("/api/cart", headers=headers).json()
        self.assertEqual(cart["cart"]["subtotal"], 199.0)
        updated = self.client.post(
            "/api/cart/update", headers=headers, json={"product_id": "AR-1001", "quantity": 2}
        )
        self.assertEqual(updated.json()["cart"]["item_count"], 2)
        removed = self.client.post(
            "/api/cart/remove", headers=headers, json={"product_id": "AR-1001"}
        )
        self.assertEqual(removed.json()["cart"]["item_count"], 0)

    # 记忆列表/PATCH 修改/DELETE 删除；订单列表只返回当前用户的订单。
    def test_memory_routes_and_orders(self) -> None:
        # PostgreSQL 是持久卷、且与服务进程共享，不能像 SQLite 那样靠「每次删临时库」重置：
        # 显式补齐前置事实，保证重复运行/两个后端下都成立。
        seed = {"key": "camping_party", "value": "社团露营装备按两大一小准备，偏爱轻量好搭的帐篷"}
        main.storage.upsert_fact("demo-user", seed)
        _, headers = self._storefront_session()
        facts = self.client.get("/api/memory", headers=headers).json()["facts"]
        self.assertTrue(any(f["key"] == "camping_party" for f in facts))

        edited = self.client.patch(
            "/api/memory", headers=headers, json={"key": "camping_party", "value": "两大一小轻量露营"}
        )
        self.assertEqual(edited.status_code, 200)
        deleted = self.client.request(
            "DELETE", "/api/memory", headers=headers, json={"key": "camping_party"}
        )
        self.assertEqual(deleted.status_code, 200)
        # 测试跑完把种子事实补回去，避免污染共享库里 demo-user 的演示数据。
        main.storage.upsert_fact("demo-user", seed)
        orders = self.client.get("/api/orders", headers=headers).json()["orders"]
        self.assertTrue(any(o["order_id"] == "ORD-1002" and o["status"] == "delayed" for o in orders))

    # 商家概览可读；助手聊天里直接 apply_change 被审批闸门拦下，走预览按钮接口 /changes/{id}/apply 才改库存。
    def test_merchant_overview_and_approval_flow(self) -> None:
        _, headers = self._merchant_session()
        overview = self.client.get("/api/merchant/overview", headers=headers).json()
        self.assertIn("snapshot", overview)
        self.assertNotIn("inventory", overview["needs_attention"])
        self.assertIn("order_issues", overview["needs_attention"])
        # 运营人就是当前登录账号（demo-user 的显示名 Priya），不再写死固定操作员。
        self.assertEqual(overview["merchant"]["operator"], "Priya")

        # 真实下单/此前的商家库存变更会把库存覆盖写进 stock_levels（持久卷共享），
        # 这里先显式把 AR-1005 置回 5，保证断言不依赖历史状态（测试跑完会经审批改成 30）。
        main.storage.set_stock_level("AR-1005", 5)
        main.catalog.apply_stock_levels({"AR-1005": 5})
        # 在服务端暂存一个库存变更（等价于助手调用 stage_inventory_action）
        change = main.merchant_service.stage_inventory_action("AR-1005", 30, actor="demo-user")
        # 未点批准前不变
        self.assertEqual(main.catalog.by_id["AR-1005"].stock, 5)
        response = self.client.post(
            f"/api/merchant/changes/{change['change_id']}/apply", headers=headers
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.assertEqual(main.catalog.by_id["AR-1005"].stock, 30)

    # 把全局模型客户端 patch 成 None 后聊天：HTTP 200，事件流里是 error + turn_complete。
    def test_merchant_chat_requires_key_but_streams_error_event(self) -> None:
        _, headers = self._merchant_session()
        # 不管环境里有没有配模型 Key，这里强制模拟「没有客户端」，验证返回的是 SSE error 事件而不是 500
        with patch.object(main, "client", None):
            response = self.client.post("/api/merchant/chat", headers=headers, json={"message": "今天经营怎么样"})
        self.assertEqual(response.status_code, 200)
        self.assertIn("event: error", response.text)
        self.assertIn("turn_complete", response.text)


if __name__ == "__main__":
    unittest.main()
