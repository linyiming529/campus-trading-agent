"""卖家被拍下的订单与发货测试：归属过滤、确认发货、整单状态聚合、暂存发货审批闸门。

不访问真实模型：请求走真实 HTTP（TestClient），数据落 SQLite 临时库（容器里是 PostgreSQL）。
两个随机卖家各有一个自定义测试商品；买家下单后验证：
- 只有商品所属卖家能在 /api/merchant/orders 看到订单，且只看到自己的商品行；
- 其他卖家尝试发货 400；卖家确认发货后买家订单状态变 shipped 并带运单号；重复发货幂等；
- 一个订单含两个卖家的商品时，各自发货后整单才变 shipped（部分发货时仍 processing）；
- stage_shipment 走暂存变更（不立刻生效），批准后才发货；归属不符/重复暂存报错。
"""

from __future__ import annotations

import asyncio
import os
import pathlib
import secrets
import tempfile
import unittest

# 与 test_api.py 共用同一个临时库路径；单独运行时也兜底指向临时文件。
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault(
    "APP_DB_PATH",
    str(pathlib.Path(tempfile.gettempdir()) / "campus_trading_test_api.db"),
)

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402
from app.gates import remember_products  # noqa: E402
from app.merchant import ChangeError, MerchantExecutor  # noqa: E402

# 下单时填写的收货信息（快递配送：校区 + 宿舍楼 + 房间号）。
SHIPPING = {
    "receiver_name": "张同学",
    "receiver_phone": "13800138000",
    "delivery_method": "express",
    "campus": "主校区",
    "building": "松园 8 号楼",
    "room": "302",
}


class ShippingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)
        cls.tag = secrets.token_hex(3)
        # 两个卖家账号（各自创建一个归自己名下的自定义测试商品）。
        cls.seller1 = f"seller1-{cls.tag}"
        cls.seller2 = f"seller2-{cls.tag}"
        cls.auth1 = cls._register(cls.seller1)
        cls.auth2 = cls._register(cls.seller2)
        cls.pid1 = f"TST-{cls.tag}-A"
        cls.pid2 = f"TST-{cls.tag}-B"
        cls._create_product(cls.pid1, "测试卖家的二手台灯", 30.0, 8, cls.seller1)
        cls._create_product(cls.pid2, "测试卖家的二手键盘", 40.0, 8, cls.seller2)
        main.catalog.refresh_custom(main.storage.list_custom_products)
        # 两个卖家的商家会话（每个用例复用，只需登录后的会话头）。
        cls.m1 = cls._merchant_headers(cls.auth1)
        cls.m2 = cls._merchant_headers(cls.auth2)

    @classmethod
    def tearDownClass(cls) -> None:
        main.catalog.remove_custom_product(cls.pid1)
        main.catalog.remove_custom_product(cls.pid2)
        main.storage.delete_custom_product(cls.pid1)
        main.storage.delete_custom_product(cls.pid2)

    @classmethod
    def _register(cls, user_id: str) -> dict:
        resp = cls.client.post("/api/auth/register", json={"user_id": user_id, "password": "secret123"})
        assert resp.status_code == 200, resp.text
        return {"Authorization": f"Bearer {resp.json()['token']}"}

    @classmethod
    def _create_product(cls, pid: str, title: str, price: float, stock: int, owner: str) -> None:
        payload = {
            "product_id": pid,
            "title": title,
            "brand": "郑大二手",
            "category": "办公电子",
            "price": price,
            "cost": price * 0.4,
            "stock": stock,
            "rating": 4.5,
            "review_count": 1,
            "short_description": "发货测试用商品",
            "long_description": "发货测试用商品，验证卖家订单与发货流程。",
            "attributes": {"成色": "九成新"},
            "options": [],
            "variants": [],
            "owner_id": owner,
        }
        assert main.storage.create_custom_product(pid, payload, owner)

    @classmethod
    def _merchant_headers(cls, auth: dict) -> dict:
        session = cls.client.post("/api/merchant/session", headers=auth)
        assert session.status_code == 200, session.text
        return {**auth, "X-Session-Id": session.json()["session_id"]}

    # 注册随机买家 + 创建买家会话，返回 (买家认证头, 会话头)。
    def _buyer(self) -> tuple[dict, dict]:
        user_id = f"buyer-{self.tag}-{secrets.token_hex(3)}"
        auth = self._register(user_id)
        session = self.client.post("/api/session", json={}, headers=auth)
        self.assertEqual(session.status_code, 200, session.text)
        sid = session.json()["session_id"]
        return auth, {**auth, "X-Session-Id": sid}

    # 写入会话 provenance 后通过页面按钮加购（商品已在会话见过）。
    def _add(self, headers: dict, product_id: str, quantity: int = 1) -> None:
        record = main.storage.load_session(headers["X-Session-Id"])
        remember_products(record["state"], [main.catalog.by_id[product_id]])
        main.storage.save_session(record)
        resp = self.client.post(
            "/api/cart/add", headers=headers, json={"product_id": product_id, "quantity": quantity}
        )
        self.assertEqual(resp.status_code, 200, resp.text)

    # 加购 → 微信支付 → 确认支付，返回订单 dict。
    def _place_order(self, headers: dict, product_id: str, quantity: int = 1) -> dict:
        self._add(headers, product_id, quantity)
        pay = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        confirm = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={"payment_id": pay.json()["payment"]["payment_id"], **SHIPPING},
        )
        self.assertEqual(confirm.status_code, 200, confirm.text)
        return confirm.json()["order"]

    # 某个商家看到的某订单条目（没有则 None）。
    def _seller_order(self, m_headers: dict, order_id: str) -> dict | None:
        resp = self.client.get("/api/merchant/orders", headers=m_headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        return next((o for o in resp.json()["orders"] if o["order_id"] == order_id), None)

    # 单卖家订单：卖家看得到且只含自己的商品；别人看不到也发不了货；发货后买家订单变 shipped；重复发货幂等。
    def test_seller_sees_paid_order_and_ships(self) -> None:
        buyer_auth, buyer_headers = self._buyer()
        order = self._place_order(buyer_headers, self.pid1, 2)
        order_id = order["order_id"]
        self.assertEqual(order["status"], "processing")

        # 卖家 1 看得到；只含自己的商品行，本店小计 60；待发货计数 >= 1。
        listed = self.client.get("/api/merchant/orders", headers=self.m1)
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertGreaterEqual(listed.json()["to_ship_count"], 1)
        mine = self._seller_order(self.m1, order_id)
        self.assertIsNotNone(mine)
        self.assertFalse(mine["my_shipped"])
        self.assertTrue(all(item["product_id"] == self.pid1 for item in mine["my_items"]))
        self.assertEqual(mine["my_subtotal"], 60.0)
        self.assertEqual(mine["status"], "processing")
        # 商家能看到买家下单时填写的收货信息（地址 / 收货人 / 手机号 / 配送方式）。
        self.assertEqual(mine["shipping"]["receiver_name"], "张同学")
        self.assertEqual(mine["shipping"]["receiver_phone"], "13800138000")
        self.assertEqual(mine["shipping"]["delivery_method_label"], "快递配送")
        self.assertEqual(mine["shipping"]["campus"], "主校区")
        self.assertEqual(mine["shipping"]["building"], "松园 8 号楼")
        self.assertEqual(mine["shipping"]["room"], "302")
        self.assertEqual(mine["shipping"]["address"], "主校区 松园 8 号楼 302")

        # 卖家 2 的商品不在这单里：列表看不到，尝试发货被拒（400）。
        self.assertIsNone(self._seller_order(self.m2, order_id))
        denied = self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=self.m2, json={})
        self.assertEqual(denied.status_code, 400)
        self.assertIn("没有属于当前登录账号的商品", denied.json()["detail"])

        # 未登录 / 非商家会话不能发货。
        anonymous = TestClient(main.app)
        self.assertEqual(anonymous.post(f"/api/merchant/orders/{order_id}/ship", json={}).status_code, 401)
        # 买家会话（kind=storefront）调用商家接口被会话类型校验拦下 → 403。
        self.assertEqual(
            self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=buyer_headers, json={}).status_code,
            403,
        )

        # 卖家 1 确认发货：整单只有他一个卖家 → 订单直接 shipped，自动生成运单号。
        shipped = self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=self.m1, json={})
        self.assertEqual(shipped.status_code, 200, shipped.text)
        body = shipped.json()
        self.assertTrue(body["ok"])
        self.assertFalse(body["already_shipped"])
        self.assertEqual(body["status"], "shipped")
        tracking_no = body["tracking_no"]
        self.assertTrue(tracking_no.startswith("ZZU"))

        # 卖家订单列表：已发货 + 运单号；待发货计数不再包含它。
        mine = self._seller_order(self.m1, order_id)
        self.assertTrue(mine["my_shipped"])
        self.assertEqual(mine["shipment"]["tracking_no"], tracking_no)

        # 买家订单：状态 shipped、配送文案带运单号、发货记录一条。
        my_orders = self.client.get("/api/me/orders", headers=buyer_auth).json()["orders"]
        buyer_order = next(o for o in my_orders if o["order_id"] == order_id)
        self.assertEqual(buyer_order["status"], "shipped")
        self.assertIn(tracking_no, buyer_order["estimated_delivery"])
        self.assertEqual(len(buyer_order["shipments"]), 1)
        self.assertEqual(buyer_order["shipments"][0]["owner_id"], self.seller1)

        # 重复发货幂等：返回同一运单号，不追加发货记录。
        again = self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=self.m1, json={})
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["already_shipped"])
        self.assertEqual(again.json()["tracking_no"], tracking_no)
        my_orders = self.client.get("/api/me/orders", headers=buyer_auth).json()["orders"]
        buyer_order = next(o for o in my_orders if o["order_id"] == order_id)
        self.assertEqual(len(buyer_order["shipments"]), 1)

    # 多卖家订单：各自只看到自己的商品行与金额；一方发货后整单仍 processing，双方都发货后才 shipped。
    def test_multi_seller_order_aggregates_status(self) -> None:
        buyer_auth, buyer_headers = self._buyer()
        self._add(buyer_headers, self.pid1, 1)
        self._add(buyer_headers, self.pid2, 1)
        pay = self.client.post("/api/checkout/pay", headers=buyer_headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        confirm = self.client.post(
            "/api/checkout/confirm",
            headers=buyer_headers,
            json={"payment_id": pay.json()["payment"]["payment_id"], **SHIPPING},
        )
        self.assertEqual(confirm.status_code, 200, confirm.text)
        order = confirm.json()["order"]
        order_id = order["order_id"]
        self.assertEqual(order["total"], 70.0)  # 30 + 40，无券可用

        # 两个卖家各自只看到自己的商品行与本店小计，整单 total 相同。
        s1_view = self._seller_order(self.m1, order_id)
        s2_view = self._seller_order(self.m2, order_id)
        self.assertEqual([i["product_id"] for i in s1_view["my_items"]], [self.pid1])
        self.assertEqual(s1_view["my_subtotal"], 30.0)
        self.assertEqual([i["product_id"] for i in s2_view["my_items"]], [self.pid2])
        self.assertEqual(s2_view["my_subtotal"], 40.0)
        self.assertEqual(s1_view["total"], 70.0)

        # 卖家 1 先发货：整单仍 processing（还有卖家 2 未发），配送文案提示部分已发货。
        first = self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=self.m1, json={})
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()["status"], "processing")
        buyer_order = next(
            o
            for o in self.client.get("/api/me/orders", headers=buyer_auth).json()["orders"]
            if o["order_id"] == order_id
        )
        self.assertEqual(buyer_order["status"], "processing")
        self.assertIn("部分商品已发货", buyer_order["estimated_delivery"])
        self.assertEqual(len(buyer_order["shipments"]), 1)
        self.assertTrue(self._seller_order(self.m1, order_id)["my_shipped"])
        self.assertFalse(self._seller_order(self.m2, order_id)["my_shipped"])

        # 卖家 2 再发货：所有卖家都发完 → 整单 shipped，两条发货记录。
        second = self.client.post(f"/api/merchant/orders/{order_id}/ship", headers=self.m2, json={})
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()["status"], "shipped")
        buyer_order = next(
            o
            for o in self.client.get("/api/me/orders", headers=buyer_auth).json()["orders"]
            if o["order_id"] == order_id
        )
        self.assertEqual(buyer_order["status"], "shipped")
        self.assertEqual(len(buyer_order["shipments"]), 2)
        self.assertEqual(
            {s["owner_id"] for s in buyer_order["shipments"]}, {self.seller1, self.seller2}
        )
        self.assertIn(second.json()["tracking_no"], buyer_order["estimated_delivery"])

    # 聊天发货走暂存变更：stage_shipment 不立刻生效，批准后才发货；归属不符/重复暂存报错；工具可查被拍下的订单。
    def test_stage_shipment_requires_approval_and_actor(self) -> None:
        _, buyer_headers = self._buyer()
        order = self._place_order(buyer_headers, self.pid1, 1)
        order_id = order["order_id"]

        # 不相关卖家不能暂存发货。
        with self.assertRaises(ChangeError):
            main.merchant_service.stage_shipment(order_id, actor=self.seller2)

        change = main.merchant_service.stage_shipment(
            order_id, tracking_no="SF123456", actor=self.seller1
        )
        self.assertEqual(change["kind"], "shipment")
        self.assertEqual(change["kind_label"], "订单发货")
        self.assertEqual(change["status"], "pending")
        # 暂存阶段尚未生效：订单仍未发货。
        self.assertFalse(self._seller_order(self.m1, order_id)["my_shipped"])
        self.assertEqual(main.catalog.find_order(order["user_id"], order_id).status, "processing")

        # 运营在预览卡点「批准」→ 宿主把 change_id 放进白名单再走执行器 → 真正发货。
        applied = self.client.post(
            f"/api/merchant/changes/{change['change_id']}/apply", headers=self.m1, json={}
        )
        self.assertEqual(applied.status_code, 200, applied.text)
        self.assertTrue(applied.json()["ok"])
        mine = self._seller_order(self.m1, order_id)
        self.assertTrue(mine["my_shipped"])
        self.assertEqual(mine["shipment"]["tracking_no"], "SF123456")
        self.assertEqual(main.catalog.find_order(order["user_id"], order_id).status, "shipped")

        # 已经发过货后不能再暂存发货。
        with self.assertRaises(ChangeError):
            main.merchant_service.stage_shipment(order_id, actor=self.seller1)
        # 历史演示订单（ORD-1001 已送达）不允许发货，也不出现在「被拍下的订单」里。
        with self.assertRaises(ChangeError):
            main.merchant_service.ship_order("ORD-1001", actor="demo-user")
        demo_orders = main.merchant_service.seller_orders("demo-user")
        self.assertFalse(any(o["order_id"] == "ORD-1001" for o in demo_orders))

        # 工具层：get_seller_orders 文本里能查到这笔订单与运单号。
        executor = MerchantExecutor(
            main.storage,
            main.catalog,
            main.merchant_service,
            "test-session",
            self.seller1,
            self.seller1,
            {},
            actor=self.seller1,
        )
        result = asyncio.run(executor.execute("get_seller_orders", {}))
        self.assertIn(order_id, result["text"])
        self.assertIn("SF123456", result["text"])


if __name__ == "__main__":
    unittest.main()
