"""默认收货地址测试：演示账号预置、查看/修改默认地址、下单自动保存、校园自提不覆盖校区楼栋。

不访问真实模型：请求走真实 HTTP（TestClient），数据落 SQLite 临时库（容器里是 PostgreSQL）。
测试用一个随机 id 的自定义商品（归 demo-user），每个用例用随机新用户，互不干扰。
"""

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

from app import main  # noqa: E402
from app.gates import remember_products  # noqa: E402


class UserAddressTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)
        cls.tag = secrets.token_hex(3)
        cls.pid = f"ADDR-{cls.tag}"
        payload = {
            "product_id": cls.pid,
            "title": "地址测试二手台灯",
            "brand": "郑大二手",
            "category": "家居厨房",
            "price": 25.0,
            "cost": 10.0,
            "stock": 8,
            "rating": 4.5,
            "review_count": 1,
            "short_description": "地址测试用商品",
            "long_description": "默认收货地址与下单自动保存测试用商品。",
            "attributes": {"成色": "九成新"},
            "options": [],
            "variants": [],
            "owner_id": "demo-user",
        }
        assert main.storage.create_custom_product(cls.pid, payload, "demo-user")
        main.catalog.refresh_custom(main.storage.list_custom_products)

    @classmethod
    def tearDownClass(cls) -> None:
        main.catalog.remove_custom_product(cls.pid)
        main.storage.delete_custom_product(cls.pid)

    def _register(self, user_id: str) -> tuple[dict, str]:
        resp = self.client.post(
            "/api/auth/register", json={"user_id": user_id, "password": "secret123"}
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        return {"Authorization": f"Bearer {resp.json()['token']}"}, resp.json()["token"]

    def _session(self, auth: dict) -> tuple[str, dict]:
        resp = self.client.post("/api/session", json={}, headers=auth)
        self.assertEqual(resp.status_code, 200, resp.text)
        sid = resp.json()["session_id"]
        return sid, {**auth, "X-Session-Id": sid}

    # 加购 → 微信支付 → 确认支付；返回订单 dict。
    def _place_order(self, sid: str, headers: dict, shipping: dict) -> dict:
        record = main.storage.load_session(sid)
        remember_products(record["state"], [main.catalog.by_id[self.pid]])
        main.storage.save_session(record)
        added = self.client.post(
            "/api/cart/add", headers=headers, json={"product_id": self.pid, "quantity": 1}
        )
        self.assertEqual(added.status_code, 200, added.text)
        pay = self.client.post("/api/checkout/pay", headers=headers, json={})
        self.assertEqual(pay.status_code, 200, pay.text)
        confirm = self.client.post(
            "/api/checkout/confirm",
            headers=headers,
            json={"payment_id": pay.json()["payment"]["payment_id"], **shipping},
        )
        self.assertEqual(confirm.status_code, 200, confirm.text)
        return confirm.json()["order"]

    # 演示账号启动时预置默认地址；GET 返回完整字段与拼接好的 address；未登录 401。
    def test_demo_account_has_seeded_default_address(self) -> None:
        login = self.client.post(
            "/api/auth/login", json={"user_id": "demo-user", "password": "priya123"}
        )
        self.assertEqual(login.status_code, 200, login.text)
        auth = {"Authorization": f"Bearer {login.json()['token']}"}
        data = self.client.get("/api/me/address", headers=auth).json()["address"]
        self.assertEqual(data["receiver_name"], "Priya")
        self.assertEqual(data["receiver_phone"], "13800138001")
        self.assertEqual(data["campus"], "主校区")
        self.assertEqual(data["building"], "松园 8 号楼")
        self.assertEqual(data["room"], "302")
        self.assertEqual(data["address"], "主校区 松园 8 号楼 302")
        # 未登录拿不到默认地址
        self.assertEqual(TestClient(main.app).get("/api/me/address").status_code, 401)

    # 新用户没有默认地址；PUT 校验失败 422（手机号 / 校区 / 宿舍楼）；合法保存后 GET 一致且可修改。
    def test_get_and_update_default_address(self) -> None:
        user_id = f"addr-{self.tag}-{secrets.token_hex(3)}"
        auth, _ = self._register(user_id)
        self.assertIsNone(self.client.get("/api/me/address", headers=auth).json()["address"])

        good = {
            "receiver_name": "赵同学",
            "receiver_phone": "13712345678",
            "campus": "南校区",
            "building": "菊园 3 号楼",
            "room": "A102",
        }
        bad_phone = self.client.put(
            "/api/me/address", headers=auth, json={**good, "receiver_phone": "12345"}
        )
        self.assertEqual(bad_phone.status_code, 422)
        self.assertIn("手机号", bad_phone.json()["detail"])
        bad_campus = self.client.put(
            "/api/me/address", headers=auth, json={**good, "campus": "火星校区"}
        )
        self.assertEqual(bad_campus.status_code, 422)
        self.assertIn("校区", bad_campus.json()["detail"])
        bad_building = self.client.put(
            "/api/me/address", headers=auth, json={**good, "building": "楼"}
        )
        self.assertEqual(bad_building.status_code, 422)
        self.assertIn("宿舍楼", bad_building.json()["detail"])

        saved = self.client.put("/api/me/address", headers=auth, json=good)
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["address"]["address"], "南校区 菊园 3 号楼 A102")
        fetched = self.client.get("/api/me/address", headers=auth).json()["address"]
        for key, value in good.items():
            self.assertEqual(fetched[key], value)
        self.assertEqual(fetched["address"], "南校区 菊园 3 号楼 A102")

        # 修改：换校区与房间号
        updated = self.client.put(
            "/api/me/address", headers=auth, json={**good, "campus": "北校区", "room": "506"}
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        fetched = self.client.get("/api/me/address", headers=auth).json()["address"]
        self.assertEqual(fetched["campus"], "北校区")
        self.assertEqual(fetched["room"], "506")
        self.assertEqual(fetched["address"], "北校区 菊园 3 号楼 506")

    # 下单成功自动把本次收货信息保存为默认地址；校园自提只更新姓名手机号、保留原校区楼栋房间。
    def test_confirm_saves_default_address_and_pickup_keeps_location(self) -> None:
        user_id = f"addrbuy-{self.tag}-{secrets.token_hex(3)}"
        auth, _ = self._register(user_id)
        sid, headers = self._session(auth)

        express = {
            "receiver_name": "刘同学",
            "receiver_phone": "13612345678",
            "delivery_method": "express",
            "campus": "东校区",
            "building": "柳园 2 号楼",
            "room": "405",
        }
        order = self._place_order(sid, headers, express)
        self.assertEqual(order["shipping"]["address"], "东校区 柳园 2 号楼 405")
        default = self.client.get("/api/me/address", headers=auth).json()["address"]
        self.assertEqual(default["receiver_name"], "刘同学")
        self.assertEqual(default["receiver_phone"], "13612345678")
        self.assertEqual(default["campus"], "东校区")
        self.assertEqual(default["building"], "柳园 2 号楼")
        self.assertEqual(default["room"], "405")
        self.assertEqual(default["address"], "东校区 柳园 2 号楼 405")

        # 第二单用校园自提（换姓名手机号）：订单地址是自提点，默认地址保留校区 / 楼栋 / 房间。
        pickup = {"receiver_name": "陈同学", "receiver_phone": "13512345678", "delivery_method": "pickup"}
        order2 = self._place_order(sid, headers, pickup)
        self.assertEqual(order2["shipping"]["delivery_method"], "pickup")
        self.assertIn("自提点", order2["shipping"]["address"])
        default2 = self.client.get("/api/me/address", headers=auth).json()["address"]
        self.assertEqual(default2["receiver_name"], "陈同学")
        self.assertEqual(default2["receiver_phone"], "13512345678")
        self.assertEqual(default2["campus"], "东校区")
        self.assertEqual(default2["building"], "柳园 2 号楼")
        self.assertEqual(default2["room"], "405")


if __name__ == "__main__":
    unittest.main()
