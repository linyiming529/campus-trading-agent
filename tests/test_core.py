"""精简版零售助手核心测试（unittest，连 PostgreSQL 隔离 schema）。

覆盖：优惠券凑单引擎、购物车写闸门、会话版本 CAS、记忆清除代次、商家暂存变更审批闭环。
测试连 DATABASE_URL 指向的 PostgreSQL：每个测试类用独立 schema（tests/pg_test_utils.py）建表并
写入内置种子数据，结束时 DROP，不会污染主库；在 app 容器里运行：
    docker compose exec app python -m unittest discover -s tests -v
"""

# 中文导读（核心规则单测，按业务分组阅读）：
# - CouponPlanTest：优惠券与凑单引擎（空车、差一点凑单、最优券、分类范围）。
# - CartGateTest：购物车写闸门（provenance、规格、库存/上限、改数量与移除、cart_update 事件）。
# - SessionStorageTest：会话版本 CAS 冲突、种子只播一次、记忆清除代次。
# - MerchantChangeTest：经营快照/告警、定价护栏、暂存→批准→生效、优惠券生效进 C 端、丢弃不生效。

from __future__ import annotations

import asyncio
import unittest

from app.catalog import Catalog
from app.coupons import build_coupon_plan
from app.gates import (
    add_to_cart,
    current_cart,
    remember_products,
    remove_from_cart,
    update_cart_item,
)
from app.merchant import ChangeError, MerchantExecutor, MerchantService
from app.memory import save_fact
from app.storage import SessionConflictError
from tests.pg_test_utils import drop_isolated_storage, new_isolated_catalog


def line(catalog: Catalog, product_id: str, quantity: int = 1) -> dict:
    product = catalog.by_id[product_id]
    return {
        "product_id": product_id,
        "title": product.title,
        "price": product.price,
        "quantity": quantity,
        "line_total": round(product.price * quantity, 2),
        "option_values": product.option_values,
        "variant_of": product.variant_of,
    }


# 一、券引擎测试：调用纯函数 build_coupon_plan，不需要数据库与模型。
class CouponPlanTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.storage, cls.catalog, cls._schema = new_isolated_catalog()

    @classmethod
    def tearDownClass(cls) -> None:
        drop_isolated_storage(cls.storage, cls._schema)

    def setUp(self) -> None:
        self.catalog = type(self).catalog

    # 空购物车：没有可用券、没有下一张可凑券，options 为空。
    def test_empty_cart_has_no_plan(self) -> None:
        plan = build_coupon_plan([], self.catalog)
        self.assertEqual(plan["cart_subtotal"], 0)
        self.assertIsNone(plan["applied"])
        self.assertIsNone(plan["next"])
        self.assertEqual(plan["options"], [])

    # 差一点够门槛：给出 gap 与最省钱的凑单品推荐（多花最少）。
    def test_almost_coupon_recommends_cheapest_addon(self) -> None:
        # 帐篷 199 元，离户外露营满 200 减 30 只差 1 元，推荐最便宜的户外凑单品收纳袋 39 元
        plan = build_coupon_plan([line(self.catalog, "AR-1001")], self.catalog)
        self.assertIsNone(plan["applied"])
        nxt = plan["next"]
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt["coupon_id"], "CP02")
        self.assertEqual(nxt["gap"], 1.0)
        self.assertEqual(nxt["addons"][0]["product_id"], "AR-1017")
        self.assertEqual(nxt["pay_after"], 208.0)  # 199 + 39 - 30

    # 已满足多张券时：applied 选优惠额最大的那张。
    def test_usable_best_coupon_is_applied(self) -> None:
        # 帐篷 199 + 露营椅 129 = 328：全场满 300 减 40 比户外满 200 减 30 更优
        plan = build_coupon_plan(
            [line(self.catalog, "AR-1001"), line(self.catalog, "AR-1002")], self.catalog
        )
        applied = plan["applied"]
        self.assertIsNotNone(applied)
        self.assertEqual(applied["coupon_id"], "CP01")
        self.assertEqual(applied["discount"], 40.0)
        self.assertEqual(applied["pay_after"], 288.0)

    # 分类券只统计范围内商品金额，范围外商品不计入门槛。
    def test_category_scope_only_counts_matching_items(self) -> None:
        # 家居厨房 119+29=148，差 2 元到 150 门槛；同为厨房的锅铲已加入购物车，推荐厨房毛巾 35
        plan = build_coupon_plan(
            [line(self.catalog, "AR-1008"), line(self.catalog, "AR-1019")], self.catalog
        )
        entry = next(o for o in plan["options"] if o["coupon_id"] == "CP03")
        self.assertEqual(entry["qualifying_subtotal"], 148.0)
        self.assertEqual(entry["gap"], 2.0)
        self.assertEqual(entry["addons"][0]["product_id"], "AR-1020")


# 二、购物车写闸门测试：直接调 gates 里的异步函数（unittest IsolatedAsyncioTestCase）。
class CartGateTest(unittest.TestCase):
    def setUp(self) -> None:
        self.storage, self.catalog, self._schema = new_isolated_catalog()
        self.record = self.storage.start_session("demo-user")
        self.sid = self.record["session_id"]
        self.state = self.record["state"]

    def tearDown(self) -> None:
        drop_isolated_storage(self.storage, self._schema)

    # 没在 seen_products 里的商品 id 加购会被 provenance 闸门拦下（status=held）。
    def test_provenance_blocks_unseen_product(self) -> None:
        result = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1001", 1))
        self.assertEqual(result["status"], "held")
        self.assertEqual(result["reason"], "provenance")
        self.assertEqual(current_cart(self.storage, self.catalog, self.sid)["item_count"], 0)

    # 带规格父商品直接加购被 options 闸门拦下；先查详情拿到变体后可以加购变体。
    def test_family_requires_variant_and_variant_can_be_added(self) -> None:
        family = self.catalog.by_id["AR-1200"]
        variants = [self.catalog.by_id[v.product_id] for v in family.variants]
        remember_products(self.state, [family, *variants])

        blocked = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1200", 1))
        self.assertEqual(blocked["status"], "held")
        self.assertEqual(blocked["reason"], "options")

        ok = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1200-L", 1))
        self.assertEqual(ok["status"], "ok")
        cart = current_cart(self.storage, self.catalog, self.sid)
        self.assertEqual(cart["items"][0]["product_id"], "AR-1200-L")
        self.assertEqual(cart["items"][0]["price"], 349.0)

    # 库存不足或超过单件上限时 quantity 会被截断到允许值。
    def test_stock_and_caps_limit_quantity(self) -> None:
        product = self.catalog.by_id["AR-1001"]
        remember_products(self.state, [product])
        first = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1001", 2))
        self.assertEqual(first["status"], "ok")
        second = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1001", 30))
        self.assertEqual(second["status"], "ok")
        # 库存 18：2 + 截断后的 16 = 18
        cart = current_cart(self.storage, self.catalog, self.sid)
        self.assertEqual(cart["items"][0]["quantity"], 18)
        third = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1001", 1))
        self.assertEqual(third["status"], "error")

    # update 数量 0 等价移除；移除不在车里的商品返回 error 提示。
    def test_update_zero_removes_and_remove_missing_errors(self) -> None:
        product = self.catalog.by_id["AR-1017"]
        remember_products(self.state, [product])
        self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1017", 3))
        updated = self._run(
            update_cart_item(self.storage, self.catalog, self.sid, "AR-1017", 2)
        )
        self.assertEqual(updated["status"], "ok")
        self.assertEqual(current_cart(self.storage, self.catalog, self.sid)["item_count"], 2)
        removed = self._run(update_cart_item(self.storage, self.catalog, self.sid, "AR-1017", 0))
        self.assertEqual(removed["status"], "ok")
        self.assertEqual(current_cart(self.storage, self.catalog, self.sid)["items"], [])
        missing = self._run(remove_from_cart(self.storage, self.catalog, self.sid, "AR-1017"))
        self.assertEqual(missing["status"], "error")

    # 加购成功返回 cart_update 事件，前端据此刷新购物车。
    def test_successful_add_emits_cart_update_event(self) -> None:
        remember_products(self.state, [self.catalog.by_id["AR-1001"]])
        result = self._run(add_to_cart(self.storage, self.catalog, self.sid, self.state, "AR-1001", 1))
        self.assertEqual(result["status"], "ok")
        self.assertTrue(any(e["type"] == "cart_update" for e in result["events"]))

    @staticmethod
    def _run(value):
        if hasattr(value, "__await__"):
            import asyncio

            return asyncio.run(value)
        return value


# 三、会话存储测试：每个用例一个独立 PostgreSQL schema，验证版本 CAS 与记忆清除代次。
class SessionStorageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.storage, self.catalog, self._schema = new_isolated_catalog()

    def tearDown(self) -> None:
        drop_isolated_storage(self.storage, self._schema)

    # 会话创建 version=1；用旧版本保存会抛 SessionConflictError；新版本保存成功并递增。
    def test_session_lifecycle_and_version_cas(self) -> None:
        record = self.storage.start_session("demo-user")
        sid = record["session_id"]
        self.assertEqual(len(sid), 32)
        loaded = self.storage.load_session(sid)
        self.assertEqual(loaded["version"], 1)
        self.assertEqual(loaded["stored_messages"], 0)

        loaded["messages"].append({"role": "user", "content": "你好"})
        self.storage.save_session(loaded)
        self.assertEqual(loaded["version"], 2)

        stale = self.storage.load_session(sid)
        # 另一个请求先写
        loaded["messages"].append({"role": "assistant", "content": "你好呀"})
        self.storage.save_session(loaded)
        stale["messages"].append({"role": "user", "content": "并发写"})
        with self.assertRaises(SessionConflictError):
            self.storage.save_session(stale)

        fresh = self.storage.load_session(sid)
        self.assertEqual(len(fresh["messages"]), 2)
        self.storage.delete_session(sid)
        self.assertIsNone(self.storage.load_session(sid))

    # 种子记忆只播一次；clear_memory 后清除代次递增且事实清空。
    def test_memory_seed_only_once_and_purge_generation(self) -> None:
        catalog = self.catalog
        self.storage.seed_memory(catalog)
        count = len(self.storage.get_facts("demo-user"))
        self.assertGreaterEqual(count, 2)
        self.storage.seed_memory(catalog)
        self.assertEqual(len(self.storage.get_facts("demo-user")), count)

        save_fact(self.storage, "demo-user", "s1", "shoe_size", "42", "preference")
        self.storage.clear_memory("demo-user")
        self.assertEqual(self.storage.get_facts("demo-user"), [])
        self.assertEqual(self.storage.purge_generation("demo-user"), 1)


# 四、商家暂存变更测试：MerchantService 的护栏与审批后应用。
class MerchantChangeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.storage, self.catalog, self._schema = new_isolated_catalog()
        self.storage.seed_memory(self.catalog)
        self.service = MerchantService(self.catalog, self.storage)
        self.record = self.storage.start_session("merchant:acme-retail")
        self.sid = self.record["session_id"]
        self.state = self.record["state"]

    def tearDown(self) -> None:
        drop_isolated_storage(self.storage, self._schema)

    def _executor(self) -> MerchantExecutor:
        return MerchantExecutor(
            self.storage,
            self.catalog,
            self.service,
            self.sid,
            self.record["user_id"],
            "Avery",
            self.state,
            actor="demo-user",
        )

    # 快照字段齐全（含环比）；库存告警功能已移除，概览里不再有 inventory 待办。
    def test_snapshot_fields(self) -> None:
        snap = self.service.snapshot()
        for key in ("sales", "orders", "traffic", "conversion", "aov", "sales_delta_pct"):
            self.assertIn(key, snap)
        self.assertNotIn("inventory", self.service.overview()["needs_attention"])

    # 低于成本×1.15 的调价被拒绝；合法调价先暂存（目录不变），apply 后价格才变。
    def test_price_guardrail_and_staged_approval_flow(self) -> None:
        with self.assertRaises(ChangeError):
            self.service.stage_price_update("AR-1001", 100, actor="demo-user")  # 成本 118 × 1.15 = 135.7，低于护栏

        change = self.service.stage_price_update("AR-1001", 179, actor="demo-user")
        self.assertEqual(change["status"], "pending")
        self.assertEqual(self.catalog.by_id["AR-1001"].price, 199.0)  # 暂存不会立即生效

        import asyncio

        # 聊天里直接 apply 会被宿主审批闸门拦下
        blocked = asyncio.run(self._executor().execute("apply_change", {"change_id": change["change_id"]}))
        self.assertEqual(blocked["status"], "held")
        self.assertEqual(blocked["reason"], "host_approval")

        # 模拟运营在预览卡上点击批准：宿主把 change_id 标进 approved_change_ids 再走同一个执行器
        self.state.setdefault("approved_change_ids", []).append(change["change_id"])
        applied = asyncio.run(self._executor().execute("apply_change", {"change_id": change["change_id"]}))
        self.assertEqual(applied["status"], "ok")
        self.assertEqual(self.catalog.by_id["AR-1001"].price, 179.0)
        self.assertEqual(self.storage.get_change(change["change_id"])["status"], "applied")

    # 暂存满减券 → 批准 → 新券进入 Catalog.coupons，C 端券引擎能算出来。
    def test_promotion_applied_becomes_usable_coupon(self) -> None:
        change = self.service.stage_promotion("周末满减", "all", 100, 15, actor="demo-user")
        applied = self.service.apply_change(change["change_id"], actor="demo-user")
        self.assertEqual(applied["status"], "applied")
        coupon_id = "P-" + change["change_id"]
        self.assertTrue(any(c.coupon_id == coupon_id for c in self.catalog.coupons))

        plan = build_coupon_plan([line(self.catalog, "AR-1001")], self.catalog)
        chosen = plan["applied"]
        self.assertIsNotNone(chosen)
        # 199 元未到 CP02 的 200 门槛，但目前可用的只有新券（满 100 减 15）
        self.assertEqual(chosen["coupon_id"], coupon_id)
        self.assertEqual(chosen["pay_after"], 184.0)
        self.assertTrue(any(o["coupon_id"] == coupon_id for o in plan["options"]))
        self.assertEqual(plan["next"]["coupon_id"], "CP02")  # 再凑 1 元可用户外券减 30

    # 库存调整与文案修改在批准后写入商品数据。
    def test_inventory_and_listing_changes_apply(self) -> None:
        stock_change = self.service.stage_inventory_action("AR-1005", 30, actor="demo-user")
        self.service.apply_change(stock_change["change_id"], actor="demo-user")
        self.assertEqual(self.catalog.by_id["AR-1005"].stock, 30)

        listing_change = self.service.stage_listing_update(
            "AR-1001",
            {"short_description": "一秒速开，轻量好搭的双人帐篷。"},
            actor="demo-user",
        )
        self.service.apply_change(listing_change["change_id"], actor="demo-user")
        self.assertIn("一秒速开", self.catalog.by_id["AR-1001"].short_description)

    # 丢弃的变更只改状态，不修改商品数据。
    def test_discard_does_not_apply(self) -> None:
        change = self.service.stage_inventory_action("AR-1005", 99, actor="demo-user")
        self.service.discard_change(change["change_id"], actor="demo-user")
        self.assertEqual(self.catalog.by_id["AR-1005"].stock, 5)
        self.assertEqual(self.storage.get_change(change["change_id"])["status"], "discarded")

    # 归属隔离：卖家只能改自己名下的商品，只能批准/丢弃自己的变更，列表/详情/定价也按归属过滤。
    def test_ownership_isolation(self) -> None:
        # 没动过的 AR-1005（内置商品默认归 demo-user）
        self.assertEqual(self.catalog.by_id["AR-1005"].stock, 5)
        # 别的账号不能暂存修改 demo-user 的商品
        for call in (
            lambda: self.service.stage_inventory_action("AR-1005", 30, actor="other-user"),
            lambda: self.service.stage_price_update("AR-1005", 99, actor="other-user"),
            lambda: self.service.stage_listing_update("AR-1005", {"short_description": "x"}, actor="other-user"),
        ):
            with self.assertRaises(ChangeError):
                call()
        # 列表、详情、定价上下文按归属过滤
        self.assertEqual(self.service.search_listings("AR-1005", owner_id="other-user"), [])
        self.assertIsNone(self.service.listing_detail("AR-1005", actor="other-user"))
        with self.assertRaises(ChangeError):
            self.service.pricing_context("AR-1005", actor="other-user")

        # demo-user 创建的变更，别人不能预览/批准/丢弃
        change = self.service.stage_inventory_action("AR-1005", 30, actor="demo-user")
        self.assertIn(change["change_id"], [c["change_id"] for c in self.service.pending_changes("demo-user")])
        self.assertNotIn(change["change_id"], [c["change_id"] for c in self.service.pending_changes("other-user")])
        other_executor = MerchantExecutor(
            self.storage, self.catalog, self.service, self.sid, "other-user", "other-user",
            {"approved_change_ids": [change["change_id"]], "host_action_change_ids": [change["change_id"]]},
            actor="other-user",
        )
        preview = asyncio.run(other_executor.execute("present_change_preview", {"change_id": change["change_id"]}))
        self.assertEqual(preview["status"], "error")
        applied = asyncio.run(other_executor.execute("apply_change", {"change_id": change["change_id"]}))
        self.assertEqual(applied["status"], "error")
        discarded = asyncio.run(other_executor.execute("discard_change", {"change_id": change["change_id"]}))
        self.assertEqual(discarded["status"], "error")
        self.assertEqual(self.catalog.by_id["AR-1005"].stock, 5)  # 库存未被改动

        # 归属人自己仍然可以批准
        self.service.apply_change(change["change_id"], actor="demo-user")
        self.assertEqual(self.catalog.by_id["AR-1005"].stock, 30)


if __name__ == "__main__":
    unittest.main()
