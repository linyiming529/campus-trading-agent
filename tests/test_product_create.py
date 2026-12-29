"""新增商品接口测试（两步流程）：AI 生成草稿（不落库）→ 用户编辑 → 确认上架（Pydantic 再校验并保存）。

不访问真实模型：patch main.client 为返回固定 tool_use 结果的假客户端，请求走真实 HTTP（TestClient），
数据落 SQLite 临时库（容器里是 PostgreSQL）；每个用例结束后清理自己创建的商品。
"""

# 中文导读：
# - /api/merchant/products/draft：上传图片 + 描述 → ProductDraft 校验 → 返回可编辑草稿，不保存任何数据。
# - /api/merchant/products：提交用户确认/编辑后的字段 JSON（+ 可选图片）→ ProductPublish 再校验 → 落库上架。
# - 覆盖：草稿成功但不落库；vision 模型收图；校验失败重试与两次失败 422；用户编辑后的字段原样保存且图片可读；
#   未登录 401、非法 JSON/字段 422、非图片 400。

from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

# 与 test_api.py 共用同一个临时库路径；单独运行时也兜底指向临时文件。
# 测试套件关闭限流（限流单独由 test_rate_limit.py 用内存限流器覆盖），避免多次登录/注册触发 429。
os.environ.setdefault("RATE_LIMIT_ENABLED", "0")
os.environ.setdefault(
    "APP_DB_PATH",
    str(pathlib.Path(tempfile.gettempdir()) / "campus_trading_test_api.db"),
)

from fastapi.testclient import TestClient  # noqa: E402

from app import main  # noqa: E402

PNG_BYTES = bytes.fromhex(
    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
    "0000000a49444154789c6360000002000154a24f5f0000000049454e44ae426082"
)

VALID_DRAFT = {
    "title": "九成新 山地自行车",
    "price": 260,
    "category": "运动健身",
    "condition": "九成新",
    "short_description": "毕业出清，校内可看车自提。",
    "long_description": "21 速山地车，刹车与变速正常，送车锁，支持校内看车自提。",
    "attributes": {"变速": "21 速", "交易方式": "校内自提"},
}


class _FakeMessages:
    """按顺序返回预设 input；记录每次请求参数供断言。"""

    def __init__(self, inputs: list[dict]) -> None:
        self.inputs = list(inputs)
        self.calls = 0
        self.requests: list[dict] = []

    async def create(self, **kwargs):
        self.calls += 1
        self.requests.append(kwargs)
        payload = self.inputs[min(self.calls - 1, len(self.inputs) - 1)]
        return SimpleNamespace(
            content=[SimpleNamespace(type="tool_use", name="propose_product", input=payload)],
            usage=SimpleNamespace(input_tokens=120, output_tokens=80),
        )


class _FakeClient:
    def __init__(self, inputs: list[dict]) -> None:
        self.messages = _FakeMessages(inputs)


class CreateProductTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.client = TestClient(main.app)
        login = cls.client.post(
            "/api/auth/login", json={"user_id": "demo-user", "password": "priya123"}
        )
        assert login.status_code == 200, login.text
        cls.headers = {"Authorization": f"Bearer {login.json()['token']}"}

    def _cleanup(self, product_id: str) -> None:
        main.storage.delete_custom_product(product_id)
        main.catalog.remove_custom_product(product_id)

    # 第一步：草稿生成成功返回可编辑字段，但不落库、不分配编号、不改目录。
    def test_draft_returns_validated_fields_without_saving(self) -> None:
        fake = _FakeClient([VALID_DRAFT])
        before_listings = len(main.catalog.listings)
        before_custom = len(main.storage.list_custom_products())
        with (
            patch.object(main, "client", fake),
            patch.object(main.config, "using_deepseek", return_value=True),
        ):
            response = self.client.post(
                "/api/merchant/products/draft",
                headers=self.headers,
                data={"description": "毕业出清山地自行车，九成新，21 速，送车锁，校内自提"},
                files={"image": ("bike.png", PNG_BYTES, "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["draft"]["title"], "九成新 山地自行车")
        self.assertEqual(data["draft"]["price"], 260)
        self.assertEqual(data["draft"]["attributes"]["变速"], "21 速")
        self.assertFalse(data["ai"]["image_used"])  # 测试强制 DeepSeek：不送图
        self.assertEqual(data["ai"]["attempts"], 1)
        # 强制工具调用：tool_choice=propose_product，schema 来自 ProductDraft
        request = fake.messages.requests[0]
        self.assertEqual(request["tool_choice"], {"type": "tool", "name": "propose_product"})
        self.assertEqual(request["tools"][0]["name"], "propose_product")
        self.assertIn("price", request["tools"][0]["input_schema"]["properties"])
        # 草稿阶段不保存
        self.assertEqual(len(main.catalog.listings), before_listings)
        self.assertEqual(len(main.storage.list_custom_products()), before_custom)

    # 走 Anthropic 官方模型时图片会作为 base64 image block 送给模型。
    def test_draft_sends_image_to_vision_model(self) -> None:
        fake = _FakeClient([VALID_DRAFT])
        with (
            patch.object(main, "client", fake),
            patch.object(main.config, "using_deepseek", return_value=False),
        ):
            response = self.client.post(
                "/api/merchant/products/draft",
                headers=self.headers,
                data={"description": "毕业出清山地自行车，九成新，21 速"},
                files={"image": ("bike.png", PNG_BYTES, "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()["ai"]["image_used"])
        content = fake.messages.requests[0]["messages"][0]["content"]
        self.assertEqual(content[0]["type"], "image")
        self.assertEqual(content[0]["source"]["media_type"], "image/png")

    # 第一次非法（price 为负）→ Pydantic 拒绝并带错误重试，第二次通过；两次都非法 → 422。
    def test_invalid_draft_retried_then_422(self) -> None:
        bad = {**VALID_DRAFT, "price": -5}
        fake = _FakeClient([bad, VALID_DRAFT])
        with patch.object(main, "client", fake):
            response = self.client.post(
                "/api/merchant/products/draft",
                headers=self.headers,
                data={"description": "毕业出清山地自行车，九成新，21 速，送车锁"},
            )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["ai"]["attempts"], 2)
        self.assertEqual(fake.messages.calls, 2)
        # 第二次请求带上了校验失败的修正提示
        second_content = fake.messages.requests[1]["messages"][0]["content"]
        self.assertTrue(
            any("未通过 Pydantic 校验" in block["text"] for block in second_content if block["type"] == "text")
        )

        # 两次都不合法 → 422，且不产生任何数据
        bad_both = {**VALID_DRAFT, "price": -5, "category": "不存在的分类"}
        fake_bad = _FakeClient([bad_both, bad_both])
        before = len(main.catalog.listings)
        with patch.object(main, "client", fake_bad):
            failed = self.client.post(
                "/api/merchant/products/draft",
                headers=self.headers,
                data={"description": "毕业出清山地自行车，九成新，21 速"},
            )
        self.assertEqual(failed.status_code, 422)
        self.assertIn("Pydantic", failed.json()["detail"])
        self.assertEqual(fake_bad.messages.calls, 2)
        self.assertEqual(len(main.catalog.listings), before)

    # 第二步：用户编辑后的字段原样保存（不经过模型），图片随确认请求上传并可读。
    def test_confirm_saves_edited_fields_and_image(self) -> None:
        edited = {
            "title": "用户改过的标题 九成新山地车",
            "price": 888,
            "category": "户外露营",
            "condition": "八成新",
            "stock": 2,
            "short_description": "我手动改过的短描述，校内自提。",
            "long_description": "我手动改过的长描述：车况良好，送车锁，支持校内试骑后自提。",
            "attributes": {"变速": "21 速", "备注": "可小刀"},
        }
        with patch.object(main, "client", None):  # 确认接口不应调用模型
            response = self.client.post(
                "/api/merchant/products",
                headers=self.headers,
                data={"product": json.dumps(edited, ensure_ascii=False)},
                files={"image": ("bike.png", PNG_BYTES, "image/png")},
            )
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        product_id = data["product_id"]
        self.addCleanup(self._cleanup, product_id)
        self.assertRegex(product_id, r"^AR-\d+$")
        product = data["product"]
        self.assertEqual(product["title"], "用户改过的标题 九成新山地车")
        self.assertEqual(product["price"], 888)
        self.assertEqual(product["category"], "户外露营")
        self.assertEqual(product["stock"], 2)
        self.assertEqual(product["short_description"], "我手动改过的短描述，校内自提。")
        # 成色注入属性（来自用户编辑的 condition），其余属性保留
        self.assertEqual(product["attributes"]["成色"], "八成新")
        self.assertEqual(product["attributes"]["备注"], "可小刀")
        self.assertEqual(product["image_url"], f"/api/products/{product_id}/image")

        # 新商品立刻可被 C 端搜索、详情、图片接口读到
        found = self.client.get("/api/products", params={"query": "山地车"}).json()["products"]
        self.assertIn(product_id, [item["product_id"] for item in found])
        detail = self.client.get(f"/api/products/{product_id}")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.json()["title"], "用户改过的标题 九成新山地车")
        image = self.client.get(f"/api/products/{product_id}/image")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image.headers["content-type"], "image/png")
        self.assertEqual(image.headers["x-content-type-options"], "nosniff")
        self.assertEqual(image.content, PNG_BYTES)

    # 确认接口的鉴权与校验：未登录 401；非法 JSON / 非法字段 / 缺字段 422；非图片 400。
    def test_confirm_auth_and_validation(self) -> None:
        # 清掉 setUpClass 登录留下的 Cookie，才能验证未带凭证时返回 401。
        self.client.cookies.clear()
        payload = json.dumps({**VALID_DRAFT, "stock": 1}, ensure_ascii=False)
        unauth = self.client.post("/api/merchant/products", data={"product": payload})
        self.assertEqual(unauth.status_code, 401)
        bad_json = self.client.post(
            "/api/merchant/products", headers=self.headers, data={"product": "not-json"}
        )
        self.assertEqual(bad_json.status_code, 422)
        bad_field = self.client.post(
            "/api/merchant/products",
            headers=self.headers,
            data={"product": json.dumps({**VALID_DRAFT, "price": -1}, ensure_ascii=False)},
        )
        self.assertEqual(bad_field.status_code, 422)
        self.assertIn("商品字段校验失败", bad_field.json()["detail"])
        missing = self.client.post("/api/merchant/products", headers=self.headers, data={})
        self.assertEqual(missing.status_code, 422)
        bad_file = self.client.post(
            "/api/merchant/products",
            headers=self.headers,
            data={"product": payload},
            files={"image": ("note.txt", b"hello", "text/plain")},
        )
        self.assertEqual(bad_file.status_code, 400)
        # 伪装成 PNG 的 HTML 文件：MIME 合法但文件头魔数不对 → 400 拒绝
        fake_image = self.client.post(
            "/api/merchant/products",
            headers=self.headers,
            data={"product": payload},
            files={"image": ("fake.png", b"<html>not an image</html>", "image/png")},
        )
        self.assertEqual(fake_image.status_code, 400)
        self.assertIn("图片内容与格式不符", fake_image.json()["detail"])
        # 草稿接口未登录同样 401
        self.assertEqual(
            self.client.post("/api/merchant/products/draft", data={"description": "一段足够长的描述"}).status_code,
            401,
        )


if __name__ == "__main__":
    unittest.main()
