"""真实下单（微信扫码支付）测试：预下单 → 确认支付 → 扣库存/写订单/清购物车，幂等与异常分支。

不访问真实模型：请求走真实 HTTP（TestClient），数据落 SQLite 临时库（容器里是 PostgreSQL）。
测试用一个随机 id 的专用商品，避免消耗演示商品的库存；每个用例开始前把它的库存重置为 3。
"""

# 中文导读：
# - POST /api/checkout/pay：按会话购物车 + 最优券算应付金额，生成支付单与二维码内容，不扣库存不写订单。
# - POST /api/checkout/confirm：事务内校验支付单（归属/状态/过期）→ 条件扣库存 → 写订单 → 清购物车。
# - 覆盖：正常支付生成真实订单并可从 /api/me/orders、/api/orders、Catalog.find_order 查到；
#   重复确认幂等；未登录 401 / 空购物车 400；他人支付单 403；过期支付单 409；库存不足回滚且购物车保留。

from __future__ import annotations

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

from app import checkout, main  # noqa: E402
from app.gates import remember_products  # noqa: E402

# 正常确认支付时提交的收货信息（快递配送：校区 + 宿舍楼 + 房间号，服务端拼成 address）。
SHIPPING = {
    "receiver_name": "张同学",
    "receiver_phone": "13800138000",
    "delivery_method": "express",
    "campus": "主校区",
    "building": "松园 8 号楼",
    "room": "302",
}


class CheckoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)
        cls.tag = secrets.token_hex(3)
        # 专用测试商品：30 元（低于最低券门槛 69，不会触发优惠），库存 3。
        cls.product_id = f"TST-{cls.tag}"
        cls.payload = {
            "product_id": cls.product_id,
            "title": "测试二手物品",
            "brand": "郑大二手",
            "category": "办公电子",
            "price": 30.0,
            "cost": 10.0,
            "stock": 3,
            "rating": 4.5,
            "review_count": 1,
            "short_description": "下单测试用商品",
            "long_description": "下单测试用商品，用于验证扣库存与订单生成。",
            "attributes": {"成色": "九成新"},
            "options": [],
            "variants": [],
        }
        main.storage.create_custom_product(cls.product_id, cls.payload, "demo-user")
        cls._reset_stock()

    @classmethod
    def tearDownClass(cls) -> None:
        # 清理测试商品（库存覆盖行留着无影响：随机 id 不会复用）。
        main.catalog.remove_custom_product(cls.product_id)
        main.storage.delete_custom_product(cls.product_id)

    @classmethod
    def _reset_stock(cls) -> None:
        main.storage.set_stock_level(cls.product_id, 3)
        main.catalog.apply_stock_levels({cls.product_id: 3})
        # 确保商品已注册进内存目录（中间件也会刷新，这里让脱离 HTTP 的断言也成立）。
        if cls.product_id not in main.catalog.by_id:
            main.catalog.refresh_custom(main.storage.list_custom_products)

    def setUp(self) -> None:
        self._reset_stock()

    # 注册一个全新买家 → 创建 C 端会话，返回 (user_id, 认证头, session_id, 带会话与认证的请求头)。
    def _new_buyer(self) -> tuple[str, dict, str, dict]:
        user_id = f"buyer-{self.tag}-{secrets.token_hex(3)}"
        reg = self.client.post("/api/auth/register", json={"user_id": user_id, "password": "secret123"})
        self.assertEqual(reg.status_code, 200, reg.text)
        auth = {"Authorization": f"Bearer {reg.json()['token']}"}
        session = self.client.post("/api/session", json={}, headers=auth)
        self.assertEqual(session.status_code, 200, session.text)
        sid = session.json()["session_id"]
        return user_id, auth, sid, {**auth, "X-Session-Id": sid}

    # 把测试商品写入会话 provenance（等价于已在本会话见过它）后按钮加购。
    def _add_item(self, sid: str, headers: dict, quantity: int = 1) -> None:
        record = main.storage.load_session(sid)
        remember_products(record["state"], [main.catalog.by_id[self.product_id]])
        main.storage.save_session(record)
        added = self.client.post(
            "/api/cart/add",
            headers=headers,
            json={"product_id": self.product_id, "quantity": quantity},
        )
        self.assertEqual(added.status_code, 200, added.text)

    # 正常链路：发起支付（不扣库存不建单）→ 确认支付（扣库存、写订单、清购物车）→ 幂等重复确认。
    def test_pay_and_confirm_creates_real_order(self) -> None:
        user_id, auth, sid, headers = self._new_buyer()
        self._add_item(sid, headers, 2)

        pay = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        payment = pay.json()["payment"]
        self.assertTrue(payment["payment_id"].startswith("PAY-"))
        self.assertEqual(payment["status"], "pending")
        self.assertEqual(payment["subtotal"], 60.0)
        self.assertEqual(payment["amount"], round(payment["subtotal"] - payment["discount"], 2))
        self.assertTrue(payment["qr_content"].startswith("weixin://wxpay/bizpayurl?pr="))
        self.assertEqual(payment["items"][0]["quantity"], 2)
        # 预下单只生成支付单：库存没扣、订单还没建。
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 3)
        before_orders = self.client.get("/api/me/orders", headers=auth).json()["orders"]
        self.assertEqual(before_orders, [])

        confirm = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={"payment_id": payment["payment_id"], **SHIPPING},
        )
        self.assertEqual(confirm.status_code, 200, confirm.text)
        data = confirm.json()
        order = data["order"]
        self.assertFalse(data["already_paid"])
        self.assertTrue(order["order_id"].startswith("ORD-"))
        self.assertEqual(order["user_id"], user_id)
        self.assertEqual(order["status"], "processing")
        self.assertEqual(order["total"], payment["amount"])
        self.assertEqual(order["payment_id"], payment["payment_id"])
        self.assertEqual(order["subtotal"], 60.0)
        self.assertEqual(order["shipping"]["receiver_name"], "张同学")
        self.assertEqual(order["shipping"]["delivery_method_label"], "快递配送")
        self.assertEqual(order["shipping"]["campus"], "主校区")
        self.assertEqual(order["shipping"]["building"], "松园 8 号楼")
        self.assertEqual(order["shipping"]["room"], "302")
        self.assertEqual(order["shipping"]["address"], "主校区 松园 8 号楼 302")
        # 确认后：购物车清空、库存扣 2。
        self.assertEqual(data["cart"]["item_count"], 0)
        self.assertEqual(self.client.get("/api/cart", headers=headers).json()["cart"]["item_count"], 0)
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 1)

        # 新订单进入「我的订单」、会话订单列表与对话查单的数据源（Catalog）。
        mine = self.client.get("/api/me/orders", headers=auth).json()["orders"]
        self.assertEqual([o["order_id"] for o in mine], [order["order_id"]])
        session_orders = self.client.get("/api/orders", headers=headers).json()["orders"]
        self.assertIn(order["order_id"], [o["order_id"] for o in session_orders])
        found = main.catalog.find_order(user_id, order["order_id"])
        self.assertIsNotNone(found)
        self.assertEqual(found.total, order["total"])

        # 重复确认同一支付单：幂等返回同一订单，不重复扣库存、不新增订单。
        again = self.client.post(
            "/api/checkout/confirm", headers=headers, json={"payment_id": payment["payment_id"]}
        )
        self.assertEqual(again.status_code, 200, again.text)
        self.assertTrue(again.json()["already_paid"])
        self.assertEqual(again.json()["order"]["order_id"], order["order_id"])
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 1)
        self.assertEqual(len(self.client.get("/api/me/orders", headers=auth).json()["orders"]), 1)

    # 收货信息校验：缺字段 / 手机号非法 / 快递宿舍楼过短或校区非法 → 422 且不扣库存不建单；
    # 自提补固定自提点；快递按 校区 + 宿舍楼 + 房间号 拼接地址。
    def test_confirm_requires_valid_shipping(self) -> None:
        _, _, sid, headers = self._new_buyer()
        self._add_item(sid, headers, 1)
        pay = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        pid = pay.json()["payment"]["payment_id"]
        before_stock = main.catalog.by_id[self.product_id].stock

        # 1) 缺收货信息 → 422；支付单仍 pending、库存未动、购物车仍在。
        missing = self.client.post("/api/checkout/confirm", headers=headers, json={"payment_id": pid})
        self.assertEqual(missing.status_code, 422)
        self.assertIn("收货信息", missing.json()["detail"])
        self.assertEqual(main.catalog.by_id[self.product_id].stock, before_stock)
        self.assertEqual(self.client.get("/api/cart", headers=headers).json()["cart"]["item_count"], 1)
        self.assertEqual(main.storage.get_payment(pid)["status"], "pending")

        # 2) 手机号非法 → 422。
        bad_phone = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={
                "payment_id": pid,
                "receiver_name": "李同学",
                "receiver_phone": "12345",
                "delivery_method": "pickup",
            },
        )
        self.assertEqual(bad_phone.status_code, 422)
        self.assertIn("手机号", bad_phone.json()["detail"])

        # 3) 快递配送：宿舍楼太短 → 422；校区不在枚举里 → 422。
        bad_building = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={
                "payment_id": pid,
                "receiver_name": "李同学",
                "receiver_phone": "13912345678",
                "delivery_method": "express",
                "campus": "主校区",
                "building": "松",
                "room": "302",
            },
        )
        self.assertEqual(bad_building.status_code, 422)
        self.assertIn("宿舍楼", bad_building.json()["detail"])
        bad_campus = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={
                "payment_id": pid,
                "receiver_name": "李同学",
                "receiver_phone": "13912345678",
                "delivery_method": "express",
                "campus": "火星校区",
                "building": "松园 8 号楼",
            },
        )
        self.assertEqual(bad_campus.status_code, 422)
        self.assertIn("校区", bad_campus.json()["detail"])
        # 以上失败均不扣库存、支付单仍 pending
        self.assertEqual(main.catalog.by_id[self.product_id].stock, before_stock)
        self.assertEqual(main.storage.get_payment(pid)["status"], "pending")

        # 4) 校园自提不填地址：服务端补固定自提点，成功下单并保存收货信息。
        picked = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={
                "payment_id": pid,
                "receiver_name": "李同学",
                "receiver_phone": "13912345678",
                "delivery_method": "pickup",
            },
        )
        self.assertEqual(picked.status_code, 200, picked.text)
        order = picked.json()["order"]
        self.assertEqual(order["shipping"]["delivery_method"], "pickup")
        self.assertEqual(order["shipping"]["delivery_method_label"], "校园自提")
        self.assertIn("自提点", order["shipping"]["address"])
        self.assertEqual(order["shipping"]["receiver_name"], "李同学")
        self.assertEqual(order["shipping"]["receiver_phone"], "13912345678")

        # 5) 快递配送：订单保存结构化的校区/宿舍楼/房间号，address 由服务端拼接（另一笔订单）。
        self.assertEqual(main.catalog.by_id[self.product_id].stock, before_stock - 1)
        self._add_item(sid, headers, 1)
        pay2 = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay2.status_code, 200, pay2.text)
        express = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={
                "payment_id": pay2.json()["payment"]["payment_id"],
                "receiver_name": "王同学",
                "receiver_phone": "13800138000",
                "delivery_method": "express",
                "campus": "主校区",
                "building": "松园 8 号楼",
                "room": "302",
            },
        )
        self.assertEqual(express.status_code, 200, express.text)
        ship = express.json()["order"]["shipping"]
        self.assertEqual(ship["delivery_method"], "express")
        self.assertEqual(ship["delivery_method_label"], "快递配送")
        self.assertEqual(ship["campus"], "主校区")
        self.assertEqual(ship["building"], "松园 8 号楼")
        self.assertEqual(ship["room"], "302")
        self.assertEqual(ship["address"], "主校区 松园 8 号楼 302")

    # 入口校验：未登录 401；空购物车 400；未登录确认 401。
    def test_pay_requires_login_and_nonempty_cart(self) -> None:
        anonymous = TestClient(main.app)
        self.assertEqual(anonymous.post("/api/checkout/pay", json={}).status_code, 401)
        self.assertEqual(
            anonymous.post("/api/checkout/confirm", json={"payment_id": "PAY-NOPE"}).status_code, 401
        )
        _, _, _, headers = self._new_buyer()
        empty = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(empty.status_code, 400)
        self.assertIn("购物车", empty.json()["detail"])

    # 归属与过期：别人不能确认我的支付单（403）；过期支付单确认返回 409 且不扣库存。
    def test_confirm_rejects_other_user_and_expired(self) -> None:
        user_id, _, sid, headers = self._new_buyer()
        self._add_item(sid, headers, 1)
        pay = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        payment_id = pay.json()["payment"]["payment_id"]

        _, _, _, other_headers = self._new_buyer()
        stolen = self.client.post(
            "/api/checkout/confirm", headers=other_headers, json={"payment_id": payment_id}
        )
        self.assertEqual(stolen.status_code, 403)
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 3)

        # 直接构造一个已过期的支付单（ttl 为负）验证过期分支。
        expired = checkout.create_payment(main.storage, main.catalog, sid, user_id, ttl_seconds=-1)
        late = self.client.post(
            "/api/checkout/confirm", headers=headers, json={"payment_id": expired["payment_id"]}
        )
        self.assertEqual(late.status_code, 409)
        self.assertIn("过期", late.json()["detail"])
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 3)
        self.assertEqual(main.storage.get_payment(expired["payment_id"])["status"], "pending")

    # 库存不足：并发/先后买走库存后，确认支付返回 409；回滚不扣库存、不建订单、购物车保留。
    def test_out_of_stock_rolls_back(self) -> None:
        _, auth_a, sid_a, headers_a = self._new_buyer()
        self._add_item(sid_a, headers_a, 3)
        pay = self.client.post("/api/checkout/pay", headers=headers_a, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        payment_id = pay.json()["payment"]["payment_id"]

        # 另一个买家先买走全部 3 件库存。
        _, _, sid_b, headers_b = self._new_buyer()
        self._add_item(sid_b, headers_b, 3)
        pay_b = self.client.post("/api/checkout/pay", headers=headers_b, json={})
        self.assertEqual(pay_b.status_code, 200, pay_b.text)
        done = self.client.post(
            "/api/checkout/confirm",
            headers=headers_b,
            json={"payment_id": pay_b.json()["payment"]["payment_id"], **SHIPPING},
        )
        self.assertEqual(done.status_code, 200, done.text)
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 0)

        # A 再确认：库存不足 → 409；订单未创建、购物车还在、支付单仍 pending。
        failed = self.client.post(
            "/api/checkout/confirm", headers=headers_a, json={"payment_id": payment_id, **SHIPPING}
        )
        self.assertEqual(failed.status_code, 409)
        self.assertIn("库存不足", failed.json()["detail"])
        self.assertEqual(self.client.get("/api/me/orders", headers=auth_a).json()["orders"], [])
        self.assertEqual(self.client.get("/api/cart", headers=headers_a).json()["cart"]["item_count"], 3)
        self.assertEqual(main.storage.get_payment(payment_id)["status"], "pending")
        self.assertEqual(main.catalog.by_id[self.product_id].stock, 0)


if __name__ == "__main__":
    unittest.main()
