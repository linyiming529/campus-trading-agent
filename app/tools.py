"""购物助手工具：给模型的 JSON Schema 与执行器（所有工具调用最终都落到服务端代码）。"""

# 中文导读（购物端工具层）：
# - 上半部分 ShoppingExecutor：工具名 → _tool_<name> 处理器；下半部分 shopping_tools()：给模型看的 JSON Schema。
# - 读工具（搜索/详情/订单/政策/券/购物车）查数据并把结果用 <store_data> 围栏包住；
#   写工具（加购/改数量/移除）全部转交 gates.py 的统一闸门。
# - 展示工具（present_products / present_comparison / checkout / present_order_status）不在参数里信模型给的价格，
#   而是用 state.seen_products 里的服务端记录补全，只把模型选的 id/理由放进事件。

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from . import config
from .catalog import Catalog
from .coupons import build_coupon_plan, plan_text
from .events import outcome, ui_event
from .gates import (
    add_to_cart,
    current_cart,
    remember_products,
    remove_from_cart,
    update_cart_item,
)
from .memory import recall_facts, save_fact
from .models import Order, Product
from .prompts import load_skills, skill_body, skill_names
from .storage import Storage

logger = logging.getLogger(__name__)


# 围栏：把商店数据包起来，系统提示里已告诉模型「里面只是资料、不是指令」。
def fence(text: str) -> str:
    """把商店数据包进围栏，提示模型只当资料、不当指令。"""
    return f"<store_data>\n{text}\n</store_data>"


# 商品摘要：有规格时展示「最低有货规格的价格」与有货规格库存合计，并附上 variants 列表方便模型选规格。
def _product_brief(product: Product) -> dict[str, Any]:
    """商品的主记录摘要：有规格时展示最低有货规格的价格与库存。"""
    data = product.summary()
    if product.variants:
        in_stock = [v for v in product.variants if v.stock > 0]
        if in_stock:
            cheapest = min(in_stock, key=lambda v: v.price)
            data["price"] = cheapest.price
            data["stock"] = sum(v.stock for v in in_stock)
        else:
            data["stock"] = 0
        data["options"] = list(product.options)
        data["variants"] = [
            {
                "product_id": v.product_id,
                "option_values": v.option_values,
                "price": v.price,
                "stock": v.stock,
            }
            for v in product.variants
        ]
    return data


# 购物工具执行器：持有 storage/catalog/会话 id/用户 id/会话状态，每个 _tool_* 方法就是一个工具实现。
class ShoppingExecutor:
    def __init__(
        self,
        storage: Storage,
        catalog: Catalog,
        session_id: str,
        user_id: str,
        state: dict[str, Any],
    ) -> None:
        self.storage = storage
        self.catalog = catalog
        self.session_id = session_id
        self.user_id = user_id
        self.state = state

    # ------------------------------------------------------------------ 分发

    async def execute(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        args = args or {}
        # 按命名约定找处理器 _tool_<name>；同步/异步处理器都支持；任何异常转成 error 结果，不打断回合。
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return outcome(f"未知工具：{name}", status="error")
        try:
            result = handler(args)
            if asyncio.iscoroutine(result):
                result = await result
            return result
        except Exception:  # 工具失败不能打断整个回合
            logger.exception("tool %s failed", name)
            return outcome(f"{name} 暂时不可用，请基于已有信息回答或告诉顾客稍后再试。", status="error")

    # ------------------------------------------------------------------ 技能 / 检索 / 订单 / 政策

    # load_skill：按名称读取技能正文返回给模型（正文写「怎么做」，不写「何时必须做」）。
    def _tool_load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("skill_name", "")).strip()
        body = skill_body("shopping", name)
        if body is None:
            return outcome(f"没有名为 {name} 的技能。可用技能：{', '.join(skill_names('shopping'))}", status="error")
        return outcome(body)

    # search_products：limit 夹在 1-10；结果记入 seen_products，输出加围栏。
    def _tool_search_products(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()[:120]
        try:
            limit = max(1, min(int(args.get("limit", 6) or 6), 10))
        except (TypeError, ValueError):
            limit = 6
        products = self.catalog.search(query, limit)
        if not products:
            return outcome("没有找到匹配的商品，可以换一个更宽泛的关键词。")
        # 关键：搜到的商品写入会话 seen_products——这是后续 add_to_cart 能通过 provenance 闸门的凭证。
        remember_products(self.state, products)
        lines = [f"共找到 {len(products)} 个商品（product_id | 名称 | 价格 | 分类 | 库存 | 简介）："]
        for product in products:
            brief = _product_brief(product)
            stock = "有货" if brief["stock"] > 0 else "缺货"
            extra = ""
            if product.variants:
                extra = f"；有规格：{'/'.join(product.options)}，需查看详情选择变体"
            lines.append(
                f"- {brief['product_id']} | {brief['title']} | ¥{brief['price']:.2f} | "
                f"{brief['category']} | {stock} | {brief['short_description'][:40]}{extra}"
            )
        return outcome(fence("\n".join(lines)))

    # get_product_details：返回完整描述/属性/规格；有 variants 时把每个规格对应的商品也一起记入 seen_products。
    def _tool_get_product_details(self, args: dict[str, Any]) -> dict[str, Any]:
        product_id = str(args.get("product_id", "")).strip()
        product = self.catalog.by_id.get(product_id)
        if product is None:
            return outcome(f"没有找到 product_id 为 {product_id} 的商品。", status="error")
        records: list[Product] = [product]
        lines = [
            f"商品：{product.title}",
            f"product_id：{product.product_id}",
            f"品牌：{product.brand}；分类：{product.category}",
            f"价格：¥{product.price:.2f}；库存：{product.stock}；评分：{product.rating}",
            f"简介：{product.short_description}",
            f"描述：{product.long_description}",
        ]
        if product.attributes:
            lines.append("属性：" + "；".join(f"{k}={v}" for k, v in product.attributes.items()))
        if product.variants:
            lines.append("规格（加购必须从以下 variants 选一个 product_id）：")
            for variant in product.variants:
                record = self.catalog.by_id.get(variant.product_id)
                if record:
                    records.append(record)
                opts = "，".join(f"{k}={v}" for k, v in variant.option_values.items())
                lines.append(
                    f"- {variant.product_id} | {opts} | ¥{variant.price:.2f} | 库存 {variant.stock}"
                )
        # 把主商品与所有规格变体写入 seen_products，这样模型可以直接加购某个规格 id。
        remember_products(self.state, records)
        return outcome(fence("\n".join(lines)))

    # 订单行也写入 seen_products：这样「按历史订单再买一次」能过 provenance 闸门。
    def _remember_order_items(self, orders: list[Order]) -> None:
        seen = self.state.setdefault("seen_products", {})
        for order in orders:
            for item in order.items:
                if item.product_id in seen:
                    continue
                product = self.catalog.by_id.get(item.product_id)
                if product is not None:
                    seen[item.product_id] = product.summary()
                else:
                    seen[item.product_id] = {
                        "product_id": item.product_id,
                        "title": item.title,
                        "price": item.price,
                        "stock": 0,
                        "brand": "郑大二手",
                        "category": "",
                        "rating": 0.0,
                        "short_description": "",
                        "option_values": item.option_values,
                        "variant_of": None,
                        "has_options": False,
                    }

    # get_orders：只返回当前用户自己的订单（按日期倒序，最多 10 条）。
    def _tool_get_orders(self, args: dict[str, Any]) -> dict[str, Any]:
        limit = max(1, min(int(args.get("limit", 5) or 5), 10))
        orders = self.catalog.orders_for(self.user_id)[:limit]
        if not orders:
            return outcome("该顾客暂无历史订单。")
        self._remember_order_items(orders)
        lines = [f"最近 {len(orders)} 个订单："]
        for order in orders:
            items = "；".join(f"{i.title}×{i.quantity}" for i in order.items)
            lines.append(
                f"- {order.order_id} | 状态 {order.status} | 下单 {order.placed_at} | 合计 ¥{order.total:.2f} | {items}"
            )
        return outcome(fence("\n".join(lines)))

    # get_order_status：校验订单归属；别人的订单查不到。
    def _tool_get_order_status(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id", "")).strip()
        order = self.catalog.find_order(self.user_id, order_id)
        if order is None:
            return outcome(f"没有找到属于当前顾客的订单 {order_id}。", status="error")
        self._remember_order_items([order])
        items = "；".join(
            f"{item.product_id} {item.title}×{item.quantity} ¥{item.price:.2f}" for item in order.items
        )
        lines = [
            f"订单：{order.order_id}",
            f"状态：{order.status}",
            f"下单时间：{order.placed_at}",
            f"合计：¥{order.total:.2f}",
            f"商品：{items}",
            f"预计送达：{order.estimated_delivery or '无'}",
        ]
        if order.tracking_url:
            lines.append(f"物流链接：{order.tracking_url}")
        return outcome(fence("\n".join(lines)))

    # search_policies：退换货/运费/保修/会员等政策原文检索。
    def _tool_search_policies(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", "")).strip()[:120]
        policies = self.catalog.search_policies(query)
        if not policies:
            return outcome("没有找到匹配的政策内容，请换一个关键词或如实告知顾客。")
        lines = [f"找到 {len(policies)} 条政策："]
        for policy in policies:
            lines.append(f"- {policy.policy_id}《{policy.title}》：{policy.content}")
        return outcome(fence("\n".join(lines)))

    # ------------------------------------------------------------------ 购物车

    # get_cart：读当前会话购物车，金额由服务端算好。
    def _tool_get_cart(self, args: dict[str, Any]) -> dict[str, Any]:
        cart = current_cart(self.storage, self.catalog, self.session_id)
        if not cart["items"]:
            return outcome("购物车是空的。")
        lines = [f"购物车共 {cart['item_count']} 件商品，小计 ¥{cart['subtotal']:.2f}："]
        for item in cart["items"]:
            lines.append(
                f"- {item['product_id']} | {item['title']} | ¥{item['price']:.2f} × {item['quantity']} = ¥{item['line_total']:.2f}"
            )
        return outcome(fence("\n".join(lines)))

    # add_to_cart：解析整数数量后直接调用 gates.add_to_cart（所有校验都在闸门里）。
    async def _tool_add_to_cart(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            quantity = int(args.get("quantity", 1) or 1)
        except (TypeError, ValueError):
            return outcome("quantity 必须是正整数。", status="error")
        return await add_to_cart(
            self.storage,
            self.catalog,
            self.session_id,
            self.state,
            str(args.get("product_id", "")).strip(),
            quantity,
        )

    # update_cart_item：数量 0 等价移除，同样走 gates。
    async def _tool_update_cart_item(self, args: dict[str, Any]) -> dict[str, Any]:
        try:
            quantity = int(args.get("quantity"))
        except (TypeError, ValueError):
            return outcome("quantity 必须是整数（0 表示移除）。", status="error")
        return await update_cart_item(
            self.storage,
            self.catalog,
            self.session_id,
            str(args.get("product_id", "")).strip(),
            quantity,
        )

    # remove_from_cart：移除一行，同样走 gates。
    async def _tool_remove_from_cart(self, args: dict[str, Any]) -> dict[str, Any]:
        return await remove_from_cart(
            self.storage,
            self.catalog,
            self.session_id,
            str(args.get("product_id", "")).strip(),
        )

    # ------------------------------------------------------------------ 优惠券凑单

    # get_coupon_plan：调用券引擎；文本摘要给模型，coupons 事件给前端画券/凑单卡。
    def _tool_get_coupon_plan(self, args: dict[str, Any]) -> dict[str, Any]:
        lines = self.storage.cart_lines(self.session_id, self.catalog)
        plan = build_coupon_plan(lines, self.catalog)
        # 推荐凑单商品也写入 seen_products，这样顾客点「加入购物车」时 provenance 闸门会放行。
        recommended: list[Product] = []
        for option in plan["options"]:
            for addon in option.get("addons") or []:
                product = self.catalog.by_id.get(addon["product_id"])
                if product is not None:
                    recommended.append(product)
        remember_products(self.state, recommended)
        return outcome(plan_text(plan), events=[ui_event("coupons", plan)])

    # ------------------------------------------------------------------ 记忆

    # save_memory：保存一条长期事实（key 唯一，重复保存覆盖）。
    def _tool_save_memory(self, args: dict[str, Any]) -> dict[str, Any]:
        result = save_fact(
            self.storage,
            self.user_id,
            self.session_id,
            str(args.get("key", "")),
            str(args.get("value", "")),
            str(args.get("category", "preference")),
        )
        if not result["ok"]:
            return outcome(result["error"], status="error")
        fact = result["fact"]
        return outcome(f"已记住：{fact['key']} = {fact['value']}")

    # recall_memories：按关键词回忆该用户的长期事实。
    def _tool_recall_memories(self, args: dict[str, Any]) -> dict[str, Any]:
        facts = recall_facts(self.storage, self.user_id, str(args.get("query", "")))
        if not facts:
            return outcome("没有找到相关的长期记忆。")
        lines = [f"- {f['key']}: {f['value']}（{f['category']}）" for f in facts]
        return outcome(fence("已保存的记忆：\n" + "\n".join(lines)))

    # ------------------------------------------------------------------ 展示工具（服务端补全）

    # 服务端补全：只接受 seen_products 里出现过的商品 id，用会话里保存的权威记录生成卡片条目；模型只能提供 id 与推荐理由。
    def _present_item(self, product_id: str, reason: str = "") -> dict[str, Any] | None:
        seen = self.state.setdefault("seen_products", {})
        record = seen.get(product_id)
        if record is None:
            return None
        product = self.catalog.by_id.get(product_id)
        item = {
            "product_id": product_id,
            "title": record.get("title", ""),
            "price": record.get("price", 0),
            "stock": record.get("stock", 0),
            "rating": record.get("rating", 0),
            "short_description": record.get("short_description", ""),
            "option_values": record.get("option_values") or {},
            "variant_of": record.get("variant_of"),
            "reason": reason,
        }
        if product is not None and product.is_family:
            item["has_options"] = True
            item["options"] = list(product.options)
        return item

    # present_products：最多取 6 个；未出现过的 id 被丢弃并在回话里说明；全部无效则报错让模型先搜索。
    def _tool_present_products(self, args: dict[str, Any]) -> dict[str, Any]:
        raw_items = args.get("items") or []
        if not isinstance(raw_items, list) or not raw_items:
            return outcome("present_products 需要 items 数组，至少一个商品。", status="error")
        items, dropped = [], []
        for entry in raw_items[:6]:
            if not isinstance(entry, dict):
                continue
            product_id = str(entry.get("product_id", "")).strip()
            item = self._present_item(product_id, str(entry.get("reason", ""))[:80])
            if item is None:
                dropped.append(product_id)
            else:
                items.append(item)
        if not items:
            return outcome("这些商品没有出现在本次会话的搜索结果或订单中，请先调用 search_products。", status="error")
        payload = {"title": str(args.get("title") or "为你挑选的商品")[:60], "items": items}
        text = "已向顾客展示商品卡片。"
        if dropped:
            text += f"（已忽略未在本会话出现过的商品：{', '.join(dropped)}）"
        return outcome(text, events=[ui_event("products", payload)])

    # present_comparison：至少 2 个有效候选；额外算价差（最贵 - 最便宜）放进卡片 payload。
    def _tool_present_comparison(self, args: dict[str, Any]) -> dict[str, Any]:
        product_ids = args.get("product_ids") or []
        if not isinstance(product_ids, list):
            return outcome("product_ids 必须是数组。", status="error")
        items = []
        seen_pids: set[str] = set()
        for pid in product_ids[:4]:
            pid = str(pid).strip()
            if pid in seen_pids:
                continue
            item = self._present_item(pid)
            if item is not None:
                seen_pids.add(pid)
                items.append(item)
        if len(items) < 2:
            return outcome("对比至少需要两个本会话出现过的商品，请先搜索并确认候选。", status="error")
        priced = sorted(items, key=lambda x: x["price"])
        delta = {
            "low_product_id": priced[0]["product_id"],
            "low_price": priced[0]["price"],
            "high_product_id": priced[-1]["product_id"],
            "high_price": priced[-1]["price"],
            "amount": round(priced[-1]["price"] - priced[0]["price"], 2),
        }
        payload = {
            "title": str(args.get("title") or "候选商品对比")[:60],
            "items": items,
            "price_delta": delta,
        }
        return outcome("已向顾客展示对比卡片。", events=[ui_event("comparison", payload)])

    # checkout：只读当前购物车渲染结算预览；真正的支付与下单由卡片按钮触发微信扫码弹窗完成。
    def _tool_checkout(self, args: dict[str, Any]) -> dict[str, Any]:
        cart = current_cart(self.storage, self.catalog, self.session_id)
        if not cart["items"]:
            return outcome("购物车是空的，无法展示结算预览。", status="error")
        payload = {
            "cart": cart,
            "note": "点击下方「微信支付下单」扫码并确认支付后，才会生成真实订单。",
        }
        return outcome(
            "已向顾客展示结算预览卡片（还需顾客在卡片上点「微信支付下单」并确认支付）。",
            events=[ui_event("checkout", payload)],
        )

    # present_order_status：校验归属后把订单整体作为 order_status 卡片事件发给前端。
    def _tool_present_order_status(self, args: dict[str, Any]) -> dict[str, Any]:
        order_id = str(args.get("order_id", "")).strip()
        order = self.catalog.find_order(self.user_id, order_id)
        if order is None:
            return outcome(f"没有找到属于当前顾客的订单 {order_id}。", status="error")
        self._remember_order_items([order])
        return outcome(
            f"已向顾客展示订单 {order.order_id} 的状态卡片。",
            events=[ui_event("order_status", {"order": order.model_dump()})],
        )


# ---------------------------------------------------------------------- 工具 Schema


def _product_ids_prop(description: str = "商品 product_id") -> dict[str, Any]:
    return {"type": "string", "description": description}


# 工具 Schema：description 写清「什么时候用 + 约束」，真正校验在执行器与闸门；按固定顺序输出，利于缓存。
def shopping_tools() -> list[dict[str, Any]]:
    skills = skill_names("shopping")
    return [
        {
            "name": "load_skill",
            "description": "加载某个购物流程技能的规则正文；当请求命中技能索引描述时，在需要处理的同一轮先调用。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "skill_name": {"type": "string", "enum": skills or ["search-discovery"]}
                },
                "required": ["skill_name"],
            },
        },
        {
            "name": "search_products",
            "description": "按关键词搜索商品目录，返回商品 id、名称、价格、分类与库存；结果会记入本会话已见商品。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "商品关键词或需求描述"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10, "description": "返回数量，默认 6"},
                },
                "required": ["query"],
            },
        },
        {
            "name": "get_product_details",
            "description": "查看单个商品详情；有规格的商品会返回 variants 列表，加购规格商品时必须用其中的 product_id。",
            "input_schema": {
                "type": "object",
                "properties": {"product_id": _product_ids_prop()},
                "required": ["product_id"],
            },
        },
        {
            "name": "get_cart",
            "description": "查看当前会话的购物车内容与小计。",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "add_to_cart",
            "description": "把本会话见过的商品（或具体规格变体）加入购物车；有规格的父商品会被拒绝，需要选规格 id。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "product_id": _product_ids_prop(),
                    "quantity": {"type": "integer", "minimum": 1, "description": "数量，默认 1"},
                },
                "required": ["product_id"],
            },
        },
        {
            "name": "update_cart_item",
            "description": "修改购物车里某商品的数量；数量传 0 表示移除该行。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "product_id": _product_ids_prop(),
                    "quantity": {"type": "integer", "minimum": 0},
                },
                "required": ["product_id", "quantity"],
            },
        },
        {
            "name": "remove_from_cart",
            "description": "从购物车移除一个商品。",
            "input_schema": {
                "type": "object",
                "properties": {"product_id": _product_ids_prop()},
                "required": ["product_id"],
            },
        },
        {
            "name": "get_orders",
            "description": "查看当前顾客最近的订单列表。",
            "input_schema": {
                "type": "object",
                "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 10}},
            },
        },
        {
            "name": "get_order_status",
            "description": "查询当前顾客某一个订单的状态与物流信息。",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string", "description": "订单号"}},
                "required": ["order_id"],
            },
        },
        {
            "name": "search_policies",
            "description": "查询退换货、运费、保修、会员等商店政策原文。",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string", "description": "政策关键词"}},
                "required": ["query"],
            },
        },
        {
            "name": "get_coupon_plan",
            "description": "计算当前购物车的优惠券与凑单方案：可用券、还差多少、推荐凑单商品。顾客问优惠/满减/凑单或结算前先调用。",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "save_memory",
            "description": "保存一条顾客长期偏好事实（例如家庭成员、尺码、预算、口味）。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "key": {"type": "string", "description": "英文小写下划线键"},
                    "value": {"type": "string", "description": "简短中文事实"},
                    "category": {"type": "string", "enum": ["preference", "profile", "constraint", "context"]},
                },
                "required": ["key", "value"],
            },
        },
        {
            "name": "recall_memories",
            "description": "按关键词回忆该顾客过去保存的长期事实。",
            "input_schema": {
                "type": "object",
                "properties": {"query": {"type": "string"}},
            },
        },
        {
            "name": "present_products",
            "description": "向顾客展示商品卡片（商品 id 必须来自本会话的搜索结果或订单）；由服务端补全价格与库存。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "items": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "product_id": {"type": "string"},
                                "reason": {"type": "string", "description": "一句话推荐理由"},
                            },
                            "required": ["product_id"],
                        },
                    },
                },
                "required": ["items"],
            },
        },
        {
            "name": "present_comparison",
            "description": "向顾客展示 2-4 个本会话商品的对比卡片。",
            "input_schema": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "product_ids": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["product_ids"],
            },
        },
        {
            "name": "checkout",
            "description": "展示当前购物车的结算预览卡片；点击卡片上的「微信支付下单」扫码确认后才会生成真实订单。",
            "input_schema": {"type": "object", "properties": {}},
        },
        {
            "name": "present_order_status",
            "description": "展示某个订单的状态卡片（订单需属于当前顾客）。",
            "input_schema": {
                "type": "object",
                "properties": {"order_id": {"type": "string"}},
                "required": ["order_id"],
            },
        },
    ]
