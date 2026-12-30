"""商家端（B 端）：经营数据、商品/库存/定价护栏、活动与优惠券，以及「暂存 → 预览 → 审批」变更闭环。

商家助手的所有写操作都只创建 pending 的暂存变更；只有运营在预览卡上点击批准后，
宿主路由才会把 change_id 标记进 approved_change_ids，并调用 apply_change 真正落库到内存目录。
"""

# 中文导读（商家端 B 端）：
# - 上半部分 MerchantService：只读分析（快照/指标/活动/订单异常/被拍下的订单/商品/定价上下文）
#   + 六类暂存变更（库存/调价/文案/满减券/营销活动/订单发货）+ 审批应用/丢弃。
# - 下半部分 MerchantExecutor：商家工具实现。读工具直接查 service；写工具只调用 stage_* 创建 pending 变更；
#   apply_change / discard_change 有宿主审批闸门：只有运营在预览卡按钮触发（main.py 把 change_id 放进白名单）才放行。
# - 目录数据在内存 Catalog 里，apply_change 是唯一真正修改商品/券/活动数据的地方；因此 C 端会立刻看到生效结果。
# - 商品归属：Product.owner_id 记录卖家（内置商品默认 demo-user，AI 新增归创建者）；
#   所有读商品档案/写操作/审批都带 actor=登录 user_id，只能看和改自己名下的商品与变更。
# - 定价护栏：最低售价 = 成本 × 1.15，stage_price_update 与 apply_change 两处都会复查。
# - 订单与发货：真实下单的订单按商品归属落到对应卖家；每个卖家只能看到含自己商品的订单、
#   只发自己名下商品行（shipments 按 owner_id 记录），全部卖家都发完整单状态才会变 shipped。

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

from . import config
from .catalog import DEFAULT_OWNER_ID, Catalog, tokenize
from .events import change_event, outcome, ui_event
from .memory import recall_facts, save_fact
from .models import Coupon, Order
from .prompts import skill_body, skill_names
from .storage import Storage
from .tools import fence

logger = logging.getLogger(__name__)

# 六类暂存变更的中文显示名（前端预览卡与工具回话使用）。
KIND_LABELS = {
    "inventory": "库存调整",
    "price": "调价",
    "listing": "商品文案",
    "promotion": "优惠券活动",
    "campaign": "营销活动",
    "shipment": "订单发货",
}
# 文案修改白名单：只允许改标题与卖点简介两个字段。
LISTING_FIELDS = {"title": "商品标题", "short_description": "卖点简介"}
# 定价护栏系数：最低售价 = 成本 × 1.15。
FLOOR_MULTIPLIER = 1.15


# 业务校验错误：消息直接给运营/模型看（如低于限价、库存为负），执行器会转成 error 结果。
class ChangeError(ValueError):
    """暂存变更不合法或无法应用（消息直接给运营/模型看）。"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _num(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ChangeError(f"{field} 必须是数字。") from exc
    if number != number or number in (float("inf"), float("-inf")):
        raise ChangeError(f"{field} 不是有效数字。")
    return number


def _pct(current: float, previous: float) -> float:
    if previous == 0:
        return 0.0
    return round((current - previous) / previous * 100, 1)


# 商家业务核心：不调用 LLM，全部可用单测覆盖。
class MerchantService:
    """商家业务逻辑：所有读取与变更应用都在这里，不依赖 LLM，方便单测。"""

    def __init__(self, catalog: Catalog, storage: Storage) -> None:
        self.catalog = catalog
        self.storage = storage

    # ------------------------------------------------------------------ 指标与看板

    # 今日快照：取指标序列最后一天对比前一天，算销售额/订单/访客/转化率/客单价及各自环比。
    def snapshot(self) -> dict[str, Any]:
        daily = self.catalog.metrics
        last = daily[-1]
        prev = daily[-2] if len(daily) > 1 else last

        # 转化率 = 订单数 / 访客数（访客为 0 时返回 0）。
        def conv(row: dict[str, Any]) -> float:
            return round(row["orders"] / row["traffic"], 4) if row["traffic"] else 0.0

        # 客单价 = 销售额 / 订单数。
        def aov(row: dict[str, Any]) -> float:
            return round(row["sales"] / row["orders"], 2) if row["orders"] else 0.0

        return {
            "date": last["date"],
            "sales": round(float(last["sales"]), 2),
            "orders": int(last["orders"]),
            "traffic": int(last["traffic"]),
            "conversion": conv(last),
            "aov": aov(last),
            "sales_delta_pct": _pct(last["sales"], prev["sales"]),
            "orders_delta_pct": _pct(last["orders"], prev["orders"]),
            "traffic_delta_pct": _pct(last["traffic"], prev["traffic"]),
            "conversion_delta_pct": _pct(conv(last), conv(prev)),
            "aov_delta_pct": _pct(aov(last), aov(prev)),
            "previous_date": prev["date"],
        }

    # 查询最近 days 天的指标时间序列（sales/orders/traffic），返回逐日数据、合计与日均。
    def query_metrics(self, metric: str = "sales", days: int = 7) -> dict[str, Any]:
        if metric not in ("sales", "orders", "traffic"):
            raise ChangeError("metric 只支持 sales / orders / traffic。")
        days = max(1, min(int(days or 7), len(self.catalog.metrics)))
        rows = self.catalog.metrics[-days:]
        series = [{"date": row["date"], "value": row[metric]} for row in rows]
        values = [row[metric] for row in rows]
        return {
            "metric": metric,
            "days": days,
            "series": series,
            "total": round(float(sum(values)), 2),
            "average": round(float(sum(values)) / len(values), 2),
        }

    # 活动表现列表：补上 ROAS（收入/花费）与净收益；query 可按活动 id/名称过滤。
    def campaign_performance(self, query: str = "") -> list[dict[str, Any]]:
        query = (query or "").strip().lower()
        result = []
        for campaign in self.catalog.campaigns:
            if query and query not in f"{campaign.get('campaign_id', '')} {campaign['name']}".lower():
                continue
            spend = float(campaign.get("spend", 0) or 0)
            revenue = float(campaign.get("revenue", 0) or 0)
            result.append(
                {
                    **campaign,
                    "roas": round(revenue / spend, 2) if spend else None,
                    "net": round(revenue - spend, 2),
                }
            )
        return result

    # ------------------------------------------------------------------ 订单异常与商品

    # 订单异常：演示环境只把 status=delayed 的订单列为配送延误。
    def order_issues(self, owner_id: str | None = None) -> list[dict[str, Any]]:
        issues = []
        for order in self.catalog.orders:
            if order.status == "delayed":
                # 按卖家过滤：订单里至少有一件商品属于该卖家才展示。
                if owner_id is not None and not any(
                    (p := self.catalog.by_id.get(item.product_id)) is not None
                    and p.owner_id == owner_id
                    for item in order.items
                ):
                    continue
                issues.append(
                    {
                        "order_id": order.order_id,
                        "user_id": order.user_id,
                        "status": order.status,
                        "placed_at": order.placed_at,
                        "total": order.total,
                        "estimated_delivery": order.estimated_delivery,
                        "reason": "配送延误",
                    }
                )
        return issues

    # ------------------------------------------------------------------ 被拍下的订单与发货

    # 订单里属于某卖家的商品行：按当前目录的 owner_id 判断归属（商品已被删除则忽略该行）。
    def _seller_lines(self, order: Order, owner_id: str) -> list[dict[str, Any]]:
        lines: list[dict[str, Any]] = []
        for item in order.items:
            product = self.catalog.by_id.get(item.product_id)
            if product is None or product.owner_id != owner_id:
                continue
            lines.append(
                {
                    "product_id": item.product_id,
                    "title": item.title,
                    "price": item.price,
                    "quantity": item.quantity,
                    "line_total": round(float(item.price) * int(item.quantity), 2),
                    "option_values": item.option_values or {},
                }
            )
        return lines

    # 订单里找得到的卖家集合（用来判断整单是否所有卖家都已发货）。
    def _order_owners(self, order: Order) -> set[str]:
        owners: set[str] = set()
        for item in order.items:
            product = self.catalog.by_id.get(item.product_id)
            if product is not None and product.owner_id:
                owners.add(product.owner_id)
        return owners

    # 找不到订单时统一抛 ChangeError。
    def _find_order_any(self, order_id: str) -> Order:
        order = next((o for o in self.catalog.orders if o.order_id == order_id), None)
        if order is None:
            raise ChangeError(f"没有找到订单 {order_id}。")
        return order

    # 某卖家被拍下的订单（只含本店商品行）：只看待发货/已发货状态（processing / shipped），
    # 已送达或配送延误的旧订单不混进来；待发货在前、其余按日期倒序。
    def seller_orders(self, owner_id: str, *, limit: int = 20) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for order in self.catalog.orders:
            if order.status not in ("processing", "shipped"):
                continue
            lines = self._seller_lines(order, owner_id)
            if not lines:
                continue
            shipment = next(
                (s for s in order.shipments if s.get("owner_id") == owner_id), None
            )
            profile = self.catalog.profile(order.user_id)
            rows.append(
                {
                    "order_id": order.order_id,
                    "buyer": profile.display_name,
                    "buyer_id": order.user_id,
                    "placed_at": order.placed_at,
                    "status": order.status,
                    "total": order.total,
                    "my_items": lines,
                    "my_subtotal": round(sum(line["line_total"] for line in lines), 2),
                    "my_shipped": shipment is not None,
                    "shipment": shipment,
                    # 收货信息（旧订单为空 dict，前端显示「未填写收货信息」）。
                    "shipping": dict(order.shipping or {}),
                }
            )
        # 先按日期倒序，再按是否已发货稳定排序（未发货的排前面）。
        rows.sort(key=lambda row: row["placed_at"], reverse=True)
        rows.sort(key=lambda row: row["my_shipped"])
        return rows[: max(1, limit)]

    # 发货结果视图：订单状态 + 当前卖家的运单号与全部发货记录。
    def _shipped_view(self, order: Order, actor: str, *, already_shipped: bool) -> dict[str, Any]:
        shipment = next((s for s in order.shipments if s.get("owner_id") == actor), {})
        return {
            "order_id": order.order_id,
            "status": order.status,
            "estimated_delivery": order.estimated_delivery,
            "tracking_no": shipment.get("tracking_no", ""),
            "shipments": list(order.shipments),
            "already_shipped": already_shipped,
        }

    # 卖家发货：只能发自己名下的商品行；按卖家记录 shipments，全部卖家都发完整单才变 shipped。
    # 重复发货幂等返回（already_shipped=True，不再写库）。
    def ship_order(
        self, order_id: str, *, actor: str, tracking_no: str | None = None
    ) -> dict[str, Any]:
        order = self._find_order_any(str(order_id or "").strip())
        lines = self._seller_lines(order, actor)
        if not lines:
            raise ChangeError(f"订单 {order.order_id} 中没有属于当前登录账号的商品，无权发货。")
        if any(s.get("owner_id") == actor for s in order.shipments):
            return self._shipped_view(order, actor, already_shipped=True)
        if order.status != "processing":
            raise ChangeError(
                f"订单 {order.order_id} 当前状态为 {order.status}，不能发货（只有处理中的订单可以发货）。"
            )
        number = str(tracking_no or "").strip()[:40]
        if not number:
            # 校园自提不需要快递单号：生成「自提-订单尾号」凭证；快递配送自动生成 ZZU 随机运单号。
            delivery_method = (order.shipping or {}).get("delivery_method")
            if delivery_method == "pickup":
                number = "自提-" + order.order_id[-4:]
            else:
                number = "ZZU" + secrets.token_hex(3).upper()
        shipment = {
            "owner_id": actor,
            "status": "shipped",
            "shipped_at": _now(),
            "tracking_no": number,
            "items": [line["product_id"] for line in lines],
        }
        order.shipments = [*order.shipments, shipment]
        # 整单状态聚合：所有能找到的卖家都发完 → shipped；否则仍 processing（部分已发货）。
        owners = self._order_owners(order)
        shipped_owners = {s.get("owner_id") for s in order.shipments if s.get("status") == "shipped"}
        if owners and owners.issubset(shipped_owners):
            order.status = "shipped"
            order.estimated_delivery = f"卖家已发货（运单号 {number}），预计 2-3 天送达"
        else:
            order.estimated_delivery = f"部分商品已发货（运单号 {number}），其余商品等待卖家发货"
        # 订单 payload 写回数据库：其它 worker 下一次请求的中间件会重新载入动态订单。
        self.storage.update_order(order.order_id, order.model_dump())
        return self._shipped_view(order, actor, already_shipped=False)

    # 暂存发货变更：不直接发货，等运营在预览卡上点批准后才调用 ship_order。
    def stage_shipment(
        self, order_id: str, tracking_no: str | None = None, *, actor: str
    ) -> dict[str, Any]:
        order = self._find_order_any(str(order_id or "").strip())
        lines = self._seller_lines(order, actor)
        if not lines:
            raise ChangeError(f"订单 {order.order_id} 中没有属于当前登录账号的商品，无权发货。")
        if any(s.get("owner_id") == actor for s in order.shipments):
            raise ChangeError(f"订单 {order.order_id} 中属于你的商品已经发过货了，无需重复发货。")
        if order.status != "processing":
            raise ChangeError(
                f"订单 {order.order_id} 当前状态为 {order.status}，不能发货（只有处理中的订单可以发货）。"
            )
        number = str(tracking_no or "").strip()[:40]
        items_text = "、".join(f"{line['title']}×{line['quantity']}" for line in lines)
        summary = f"订单 {order.order_id} 发货：{items_text}" + (
            f"（运单号 {number}）" if number else "（运单号自动生成）"
        )
        return self._create_change(
            "shipment",
            f"订单发货：{order.order_id}",
            summary,
            {"order_id": order.order_id, "tracking_no": number},
            {"order_status": order.status, "my_shipped": False},
            {"order_status": "shipped", "my_shipped": True},
            owner_id=actor,
        )

    # 商家商品搜索：按标题/分类/品牌过滤，返回库存（变体汇总）与是否有规格。
    def search_listings(
        self, query: str = "", limit: int = 20, *, owner_id: str | None = None
    ) -> list[dict[str, Any]]:
        query = (query or "").strip().lower()
        tokens = tokenize(query)
        rows: list[dict[str, Any]] = []
        for product in self.catalog.listings.values():
            # 商家后台只列自己名下的商品（owner_id 为空时不过滤，仅内部/测试使用）。
            if owner_id is not None and product.owner_id != owner_id:
                continue
            haystack = f"{product.title} {product.category} {product.brand}".lower()
            if query and not (query in haystack or any(token in haystack for token in tokens)):
                continue
            stock = sum(v.stock for v in product.variants) if product.variants else product.stock
            rows.append(
                {
                    "product_id": product.product_id,
                    "title": product.title,
                    "category": product.category,
                    "price": product.price,
                    "stock": stock,
                    "has_options": product.is_family,
                }
            )
        return rows[: max(1, min(limit, 50))]

    # 单个商品档案：商品字段 + 定价上下文。
    def listing_detail(self, product_id: str, *, actor: str | None = None) -> dict[str, Any] | None:
        product = self.catalog.listings.get(product_id)
        if product is None:
            return None
        # 只允许卖家查看自己的商品；不属于自己时与不存在一样返回 None（不暴露商品是否存在）。
        if actor is not None and product.owner_id != actor:
            return None
        data = product.model_dump()
        if product.variants:
            data["stock"] = sum(v.stock for v in product.variants)
        return {
            "product": data,
            "pricing": self.pricing_context(product_id),
        }

    # 定价上下文：成本缺省按售价 60% 估算；最低限价 = 成本 × 1.15；毛利率 =（售价-成本）/售价。
    def pricing_context(self, product_id: str, *, actor: str | None = None) -> dict[str, Any]:
        product = self.catalog.listings.get(product_id)
        if product is None:
            raise ChangeError(f"没有找到商品 {product_id}。")
        if actor is not None and product.owner_id != actor:
            raise ChangeError(f"无权查看商品 {product_id} 的定价信息：它不属于当前登录账号。")
        cost = float(product.cost or round(product.price * 0.6, 2))
        floor_price = round(cost * FLOOR_MULTIPLIER, 2)
        margin = round((product.price - cost) / product.price * 100, 1) if product.price else 0.0
        stock = sum(v.stock for v in product.variants) if product.variants else product.stock
        return {
            "product_id": product.product_id,
            "title": product.title,
            "current_price": product.price,
            "cost": cost,
            "floor_price": floor_price,
            "floor_rule": f"最低售价 = 成本 × {FLOOR_MULTIPLIER}",
            "margin_pct": margin,
            "stock": stock,
        }

    # ------------------------------------------------------------------ 暂存变更

    # 创建一条暂存变更：生成 CH-xxxxxx 编号，status=pending，写入 merchant_changes 台账并返回。
    def _create_change(
        self,
        kind: str,
        title: str,
        summary: str,
        payload: dict[str, Any],
        before: dict[str, Any],
        after: dict[str, Any],
        owner_id: str,
    ) -> dict[str, Any]:
        change = {
            "change_id": "CH-" + uuid.uuid4().hex[:6].upper(),
            # 变更归属：只有 owner_id 本人能批准/丢弃/预览（旧台账无此字段时按默认卖家兼容）。
            "owner_id": owner_id,
            "kind": kind,
            "kind_label": KIND_LABELS[kind],
            "title": title,
            "summary": summary,
            "payload": payload,
            "before": before,
            "after": after,
            "status": "pending",
            "created_at": _now(),
            "resolved_at": None,
            "result_note": "",
        }
        self.storage.save_change(change)
        return change

    # 取商品主记录（只允许操作 listings 里的主商品，规格商品需单独处理所以这里拒绝）。
    def _listing(self, product_id: str, actor: str) -> Any:
        product = self.catalog.listings.get(str(product_id or "").strip())
        if product is None:
            raise ChangeError(f"没有找到商品 {product_id}，只能操作商品主记录。")
        # 归属校验：卖家只能操作自己名下的商品（内置商品默认归 demo-user）。
        if product.owner_id != actor:
            raise ChangeError(f"无权操作商品 {product.product_id}：它不属于当前登录账号。")
        return product

    # 暂存库存调整：只支持无规格主商品；目标库存不能为负、也不能与现值相同。
    def stage_inventory_action(self, product_id: str, stock: Any, *, actor: str) -> dict[str, Any]:
        product = self._listing(product_id, actor)
        if product.variants:
            raise ChangeError("该商品有规格变体，精简版只支持对无规格商品调整库存；请改为按规格管理库存。")
        target = int(_num(stock, "stock"))
        if target < 0:
            raise ChangeError("库存不能小于 0。")
        if target == product.stock:
            raise ChangeError(f"{product.product_id} 的库存已经是 {target}，无需调整。")
        return self._create_change(
            "inventory",
            f"调整库存：{product.title}",
            f"库存 {product.stock} → {target}",
            {"product_id": product.product_id, "stock": target},
            {"stock": product.stock},
            {"stock": target},
            owner_id=actor,
        )

    # 暂存调价：必须 >0 且不低于最低限价（成本 × 1.15），并且与现价不同。
    def stage_price_update(self, product_id: str, price: Any, *, actor: str) -> dict[str, Any]:
        product = self._listing(product_id, actor)
        if product.variants:
            raise ChangeError("该商品有规格变体，精简版只支持对无规格商品调价；请按具体规格分别定价。")
        new_price = round(_num(price, "price"), 2)
        if new_price <= 0:
            raise ChangeError("价格必须大于 0。")
        floor = round(float(product.cost or product.price * 0.6) * FLOOR_MULTIPLIER, 2)
        if new_price < floor:
            raise ChangeError(
                f"新价格 ¥{new_price:.2f} 低于最低限价 ¥{floor:.2f}（成本 × {FLOOR_MULTIPLIER}），被定价护栏拒绝。"
            )
        if abs(new_price - product.price) < 0.005:
            raise ChangeError(f"{product.product_id} 当前价格已经是 ¥{new_price:.2f}。")
        return self._create_change(
            "price",
            f"调价：{product.title}",
            f"售价 ¥{product.price:.2f} → ¥{new_price:.2f}（最低限价 ¥{floor:.2f}）",
            {"product_id": product.product_id, "new_price": new_price},
            {"price": product.price},
            {"price": new_price},
            owner_id=actor,
        )

    # 暂存文案修改：只允许 title / short_description，非空且不超过 200 字；与现值相同则拒绝。
    def stage_listing_update(
        self, product_id: str, fields: dict[str, Any], *, actor: str
    ) -> dict[str, Any]:
        product = self._listing(product_id, actor)
        if not isinstance(fields, dict) or not fields:
            raise ChangeError("fields 必须是包含要修改字段的对象，例如 {\"short_description\": \"...\"}。")
        clean: dict[str, str] = {}
        for key, value in fields.items():
            if key not in LISTING_FIELDS:
                raise ChangeError(f"不支持修改字段 {key}；只支持 {', '.join(LISTING_FIELDS)}。")
            text = str(value or "").strip()
            if not text:
                raise ChangeError(f"{LISTING_FIELDS[key]} 不能为空。")
            clean[key] = text[:200]
        before = {key: getattr(product, key) for key in clean}
        if all(before[key] == clean[key] for key in clean):
            raise ChangeError("新文案与当前内容一致，无需修改。")
        return self._create_change(
            "listing",
            f"修改文案：{product.title}",
            "；".join(f"{LISTING_FIELDS[key]}：{before[key][:30]} → {clean[key][:30]}" for key in clean),
            {"product_id": product.product_id, "fields": clean},
            before,
            clean,
            owner_id=actor,
        )

    # 暂存一张满减券：名称/范围合法、门槛与优惠 >0、优惠 < 门槛；分类范围需真实存在。
    def stage_promotion(
        self, name: str, scope: str, threshold: Any, discount: Any, *, actor: str
    ) -> dict[str, Any]:
        name = str(name or "").strip()[:40]
        scope = str(scope or "all").strip()
        if not name:
            raise ChangeError("活动名称不能为空。")
        if not (scope == "all" or scope.startswith(("category:", "product:"))):
            raise ChangeError("scope 只能是 all、category:分类名 或 product:商品 id。")
        threshold_value = round(_num(threshold, "threshold"), 2)
        discount_value = round(_num(discount, "discount"), 2)
        if threshold_value <= 0 or discount_value <= 0:
            raise ChangeError("门槛与优惠金额都必须大于 0。")
        if discount_value >= threshold_value:
            raise ChangeError("优惠金额必须小于门槛金额。")
        if scope.startswith("category:") and not any(
            p.category == scope.split(":", 1)[1] for p in self.catalog.listings.values()
        ):
            raise ChangeError(f"找不到分类 {scope.split(':', 1)[1]}。")
        return self._create_change(
            "promotion",
            f"新建满减券：{name}",
            f"满 ¥{threshold_value:.2f} 减 ¥{discount_value:.2f}（适用范围 {scope}）",
            {
                "name": name,
                "scope": scope,
                "threshold": threshold_value,
                "discount": discount_value,
            },
            {},
            {"coupon": f"满{threshold_value:.0f}减{discount_value:.0f}"},
            owner_id=actor,
        )

    # 暂存营销活动草稿：名称、目标人群、预算（>0）。
    def stage_campaign(
        self, name: str, audience: str, budget: Any, *, actor: str
    ) -> dict[str, Any]:
        name = str(name or "").strip()[:40]
        audience = str(audience or "").strip()[:60]
        if not name or not audience:
            raise ChangeError("活动名称和目标人群都不能为空。")
        budget_value = round(_num(budget, "budget"), 2)
        if budget_value <= 0:
            raise ChangeError("预算必须大于 0。")
        return self._create_change(
            "campaign",
            f"新建营销活动：{name}",
            f"目标人群：{audience}，预算 ¥{budget_value:.2f}",
            {"name": name, "audience": audience, "budget": budget_value},
            {},
            {"campaign": f"{name} / 预算 ¥{budget_value:.0f}"},
            owner_id=actor,
        )

    # 当前所有待审批变更。
    def pending_changes(self, owner_id: str | None = None) -> list[dict[str, Any]]:
        changes = self.storage.list_changes("pending")
        if owner_id is None:
            return changes
        # 旧台账没有 owner_id 字段：历史变更都是内置演示卖家创建，按默认归属兼容。
        return [c for c in changes if (c.get("owner_id") or DEFAULT_OWNER_ID) == owner_id]

    # 应用变更（唯一真正改目录数据的地方）：按 kind 分别落地，最终状态改为 applied 并存台账。
    def apply_change(self, change_id: str, *, actor: str) -> dict[str, Any]:
        change = self.storage.get_change(change_id)
        if change is None:
            raise ChangeError(f"没有找到变更 {change_id}。")
        # 归属校验：只能批准自己创建的暂存变更（旧台账无 owner_id 时按默认卖家兼容）。
        if (change.get("owner_id") or DEFAULT_OWNER_ID) != actor:
            raise ChangeError("无权处理他人的变更：只能批准或丢弃自己创建的暂存变更。")
        if change["status"] != "pending":
            raise ChangeError(f"变更 {change_id} 已经是 {change['status']} 状态，不能再次处理。")
        # 按变更类型分支：inventory 改库存、price 改售价（再次校验护栏）、listing 改文案、promotion 新增优惠券、campaign 新增活动。
        kind = change["kind"]
        payload = change["payload"]
        if kind == "inventory":
            product = self.catalog.listings.get(payload["product_id"])
            if product is None:
                raise ChangeError("商品已不存在，无法应用库存变更。")
            product.stock = int(payload["stock"])
            # 同步写入库存覆盖表：重启/多 worker 刷新目录后这个库存仍然保持（也与下单扣减同源）。
            self.storage.set_stock_level(product.product_id, product.stock)
            change["result_note"] = f"库存已更新为 {product.stock}"
        elif kind == "price":
            product = self.catalog.listings.get(payload["product_id"])
            if product is None:
                raise ChangeError("商品已不存在，无法应用调价。")
            floor = round(float(product.cost or product.price * 0.6) * FLOOR_MULTIPLIER, 2)
            if payload["new_price"] < floor:
                raise ChangeError(f"调价低于最低限价 ¥{floor:.2f}，护栏拒绝应用。")
            product.price = float(payload["new_price"])
            # 写回 PostgreSQL 的 products 表，重启/其它 worker 下一次 reload 后价格保持。
            self.storage.save_product(product.product_id, product.model_dump())
            change["result_note"] = f"售价已更新为 ¥{product.price:.2f}"
        elif kind == "listing":
            product = self.catalog.listings.get(payload["product_id"])
            if product is None:
                raise ChangeError("商品已不存在，无法应用文案修改。")
            for key, value in payload["fields"].items():
                setattr(product, key, value)
            # 文案同样写回 products 表持久化。
            self.storage.save_product(product.product_id, product.model_dump())
            change["result_note"] = "商品文案已更新"
        elif kind == "promotion":
            coupon_id = "P-" + change_id
            if not any(c.coupon_id == coupon_id for c in self.catalog.coupons):
                coupon = Coupon(
                    coupon_id=coupon_id,
                    name=payload["name"],
                    threshold=float(payload["threshold"]),
                    discount=float(payload["discount"]),
                    scope=payload["scope"],
                )
                self.catalog.coupons.append(coupon)
                # 新券写入 PostgreSQL 的 coupons 表：重启/多 worker 都能看到（C 端券引擎与凑单）。
                self.storage.save_coupon(coupon.model_dump())
            change["result_note"] = f"优惠券 {coupon_id} 已生效，C 端券与凑单引擎立即可见"
        elif kind == "campaign":
            campaign_id = "CMP-" + change_id
            if not any(c.get("campaign_id") == campaign_id for c in self.catalog.campaigns):
                today = self.snapshot()["date"]
                campaign = {
                    "campaign_id": campaign_id,
                    "name": payload["name"],
                    "channel": "站内",
                    "status": "进行中",
                    "audience": payload["audience"],
                    "spend": 0.0,
                    "revenue": 0.0,
                    "budget": float(payload["budget"]),
                    "start_date": today,
                    "end_date": "",
                }
                self.catalog.campaigns.append(campaign)
                # 新活动写入 PostgreSQL 的 merchant_campaigns 表持久化。
                self.storage.save_campaign(campaign)
            change["result_note"] = f"营销活动 {campaign_id} 已创建"
        elif kind == "shipment":
            # 发货变更：只推进当前卖家名下商品行；全部卖家发完整单状态才变 shipped。
            shipped = self.ship_order(
                str(payload.get("order_id", "")),
                actor=actor,
                tracking_no=payload.get("tracking_no"),
            )
            change["result_note"] = (
                f"订单 {shipped['order_id']} 已发货，运单号 {shipped['tracking_no']}"
                f"（整单状态：{shipped['status']}）"
            )
        else:
            raise ChangeError(f"未知的变更类型：{kind}")
        # 标记已应用并写回台账（以后重复 apply 会被拒绝）。
        change["status"] = "applied"
        change["resolved_at"] = _now()
        self.storage.save_change(change)
        return change

    # 丢弃暂存变更：只改状态为 discarded，不做任何数据修改。
    def discard_change(self, change_id: str, *, actor: str) -> dict[str, Any]:
        change = self.storage.get_change(change_id)
        if change is None:
            raise ChangeError(f"没有找到变更 {change_id}。")
        # 归属校验：只能丢弃自己创建的暂存变更。
        if (change.get("owner_id") or DEFAULT_OWNER_ID) != actor:
            raise ChangeError("无权处理他人的变更：只能批准或丢弃自己创建的暂存变更。")
        if change["status"] != "pending":
            raise ChangeError(f"变更 {change_id} 已经是 {change['status']} 状态。")
        change["status"] = "discarded"
        change["resolved_at"] = _now()
        change["result_note"] = "运营已丢弃，未发生任何改动"
        self.storage.save_change(change)
        return change

    # ------------------------------------------------------------------ 页面概览

    # 后台首页聚合数据：快照 + 需要关注的两类待办 + 待审批变更 + 最近已处理 + 活动表现。
    def overview(self, owner_id: str | None = None) -> dict[str, Any]:
        snapshot = self.snapshot()
        pending = self.pending_changes(owner_id)
        resolved = [
            c
            for c in self.storage.list_changes()
            if c["status"] in ("applied", "discarded")
            and (owner_id is None or (c.get("owner_id") or DEFAULT_OWNER_ID) == owner_id)
        ][:8]
        # 被拍下待发货的订单（只算当前卖家名下的商品行）。
        to_ship = (
            [o for o in self.seller_orders(owner_id) if not o["my_shipped"]]
            if owner_id is not None
            else []
        )
        return {
            "snapshot": snapshot,
            "needs_attention": {
                "order_issues": self.order_issues(owner_id)[:6],
                "orders_to_ship": to_ship[:6],
                "pending_changes": pending[:6],
            },
            "orders_to_ship_count": len(to_ship),
            "pending_changes": pending,
            "recent_changes": resolved,
            "campaigns": self.campaign_performance(),
        }


# ====================================================================== 商家工具执行器


# 商家工具执行器：与 ShoppingExecutor 同构，但多了 ChangeError 业务错误映射。
class MerchantExecutor:
    def __init__(
        self,
        storage: Storage,
        catalog: Catalog,
        service: MerchantService,
        session_id: str,
        user_id: str,
        operator: str,
        state: dict[str, Any],
        actor: str | None = None,
    ) -> None:
        self.storage = storage
        self.catalog = catalog
        self.service = service
        self.session_id = session_id
        self.user_id = user_id
        # operator 是展示给模型/用户看的名字；actor 是归属校验用的唯一 login user_id（默认回退到 operator）。
        self.operator = operator
        self.actor = actor or operator
        self.state = state

    async def execute(self, name: str, args: dict[str, Any] | None) -> dict[str, Any]:
        # 按命名约定找 _tool_<name>；ChangeError 转 error 文本，其余异常记日志并提示稍后再试。
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return outcome(f"未知工具：{name}", status="error")
        try:
            result = handler(args or {})
            if hasattr(result, "__await__"):
                result = await result
            return result
        except ChangeError as error:
            return outcome(str(error), status="error")
        except Exception:
            logger.exception("merchant tool %s failed", name)
            return outcome(f"{name} 暂时不可用，请稍后再试或如实告知运营。", status="error")

    # 记录本会话见过的变更编号（state.seen_changes）。
    def _remember_change(self, change: dict[str, Any]) -> None:
        seen = self.state.setdefault("seen_changes", [])
        if change["change_id"] not in seen:
            seen.append(change["change_id"])

    # ---------------------------------------------------------------- 只读工具

    # load_skill：加载商家流程技能正文。
    def _tool_load_skill(self, args: dict[str, Any]) -> dict[str, Any]:
        name = str(args.get("skill_name", "")).strip()
        body = skill_body("merchant", name)
        if body is None:
            return outcome(f"没有名为 {name} 的技能。可用：{', '.join(skill_names('merchant'))}", status="error")
        return outcome(body)

    # get_business_snapshot：把快照转成围栏文本给模型。
    def _tool_get_business_snapshot(self, args: dict[str, Any]) -> dict[str, Any]:
        snap = self.service.snapshot()
        text = (
            f"经营快照（{snap['date']}，对比 {snap['previous_date']}）：\n"
            f"- 销售额 ¥{snap['sales']:.2f}（环比 {snap['sales_delta_pct']:+.1f}%）\n"
            f"- 订单数 {snap['orders']}（环比 {snap['orders_delta_pct']:+.1f}%）\n"
            f"- 访客数 {snap['traffic']}（环比 {snap['traffic_delta_pct']:+.1f}%）\n"
            f"- 转化率 {snap['conversion']:.2%}（环比 {snap['conversion_delta_pct']:+.1f}%）\n"
            f"- 客单价 ¥{snap['aov']:.2f}（环比 {snap['aov_delta_pct']:+.1f}%）"
        )
        return outcome(fence(text))

    # query_metrics：返回时间序列逐日值与合计/日均。
    def _tool_query_metrics(self, args: dict[str, Any]) -> dict[str, Any]:
        metric = str(args.get("metric", "sales"))
        days = args.get("days", 7)
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 7
        data = self.service.query_metrics(metric, days)
        label = {"sales": "销售额", "orders": "订单数", "traffic": "访客数"}[data["metric"]]
        lines = [f"{label}最近 {data['days']} 天：合计 {data['total']:.2f}，日均 {data['average']:.2f}"]
        lines.extend(f"- {row['date']}：{row['value']}" for row in data["series"])
        return outcome(fence("\n".join(lines)))

    # get_campaign_performance：列出活动花费/收入/ROAS，并提示这是演示归因口径。
    def _tool_get_campaign_performance(self, args: dict[str, Any]) -> dict[str, Any]:
        campaigns = self.service.campaign_performance(str(args.get("query", "")))
        if not campaigns:
            return outcome("没有找到匹配的活动。")
        lines = ["活动表现："]
        for c in campaigns:
            roas = "—" if c["roas"] is None else f"{c['roas']:.2f}"
            lines.append(
                f"- {c.get('campaign_id', '')} {c['name']} | 渠道 {c.get('channel', '')} | 状态 {c.get('status', '')} | "
                f"花费 ¥{c.get('spend', 0):.2f} | 收入 ¥{c.get('revenue', 0):.2f} | ROAS {roas} | 预算 ¥{c.get('budget', 0):.2f}"
            )
        lines.append("注意：这是演示归因口径，收入只按活动标记统计，可能存在归因遗漏。")
        return outcome(fence("\n".join(lines)))

    # search_listings：商品列表文本。
    def _tool_search_listings(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query", ""))
        rows = self.service.search_listings(
            query, limit=int(args.get("limit", 10) or 10), owner_id=self.actor
        )
        if not rows:
            return outcome("没有找到匹配的商品。")
        lines = [f"共 {len(rows)} 个商品："]
        for r in rows:
            lines.append(
                f"- {r['product_id']} | {r['title']} | ¥{r['price']:.2f} | 库存 {r['stock']} | {r['category']}"
            )
        return outcome(fence("\n".join(lines)))

    # get_listing：商品详情 + 定价上下文（成本/最低限价/毛利率）。
    def _tool_get_listing(self, args: dict[str, Any]) -> dict[str, Any]:
        detail = self.service.listing_detail(str(args.get("product_id", "")), actor=self.actor)
        if detail is None:
            return outcome(f"没有找到商品 {args.get('product_id')}。", status="error")
        product = detail["product"]
        pricing = detail["pricing"]
        lines = [
            f"{product['product_id']} | {product['title']}",
            f"分类：{product['category']}；品牌：{product['brand']}",
            f"售价 ¥{pricing['current_price']:.2f}；成本 ¥{pricing['cost']:.2f}；最低限价 ¥{pricing['floor_price']:.2f}；毛利率 {pricing['margin_pct']:.1f}%",
            f"库存 {product['stock']}",
            f"卖点：{product['short_description']}",
            f"描述：{product.get('long_description', '')}",
        ]
        return outcome(fence("\n".join(lines)))

    # get_order_issues：订单异常列表。
    def _tool_get_order_issues(self, args: dict[str, Any]) -> dict[str, Any]:
        issues = self.service.order_issues(self.actor)
        if not issues:
            return outcome("当前没有订单异常。")
        lines = ["订单异常："]
        for i in issues:
            lines.append(
                f"- {i['order_id']} | 用户 {i['user_id']} | {i['reason']} | {i['estimated_delivery']} | 金额 ¥{i['total']:.2f}"
            )
        return outcome(fence("\n".join(lines)))

    # get_seller_orders：被买家拍下的订单（只列当前卖家名下商品；待发货在前）。
    def _tool_get_seller_orders(self, args: dict[str, Any]) -> dict[str, Any]:
        orders = self.service.seller_orders(self.actor, limit=10)
        if not orders:
            return outcome("当前还没有买家拍下你的商品。")
        lines = ["被拍下的订单（只含本店商品）："]
        for o in orders:
            items_text = "、".join(f"{i['title']}×{i['quantity']}" for i in o["my_items"])
            if o["my_shipped"]:
                state_text = f"已发货（运单号 {o['shipment']['tracking_no']}）"
            else:
                state_text = "待发货"
            ship = o.get("shipping") or {}
            ship_text = (
                f"收货 {ship.get('receiver_name')} {ship.get('receiver_phone')} · "
                f"{ship.get('delivery_method_label', '')} · {ship.get('address', '')}"
                if ship.get("receiver_name")
                else "未填写收货信息"
            )
            lines.append(
                f"- {o['order_id']} | 买家 {o['buyer']}（{o['buyer_id']}） | {o['placed_at']} | "
                f"{ship_text} | {items_text} | 本店小计 ¥{o['my_subtotal']:.2f} | {state_text}"
            )
        return outcome(fence("\n".join(lines)))

    # stage_shipment：暂存发货（不直接发货，等运营在预览卡点击批准）。
    def _tool_stage_shipment(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_shipment(
            str(args.get("order_id", "")), args.get("tracking_no"), actor=self.actor
        )
        return self._staged(change)

    # get_pricing_context：调价前必查的成本/最低限价/毛利率。
    def _tool_get_pricing_context(self, args: dict[str, Any]) -> dict[str, Any]:
        ctx = self.service.pricing_context(str(args.get("product_id", "")), actor=self.actor)
        text = (
            f"定价上下文：{ctx['product_id']} {ctx['title']}\n"
            f"- 当前售价 ¥{ctx['current_price']:.2f}，成本 ¥{ctx['cost']:.2f}\n"
            f"- 最低限价 ¥{ctx['floor_price']:.2f}（{ctx['floor_rule']}），当前毛利率 {ctx['margin_pct']:.1f}%\n"
            f"- 库存 {ctx['stock']}"
        )
        return outcome(fence(text))

    # get_pending_changes：待审批变更列表（同时记住这些 change_id）。
    def _tool_get_pending_changes(self, args: dict[str, Any]) -> dict[str, Any]:
        changes = self.service.pending_changes(self.actor)
        if not changes:
            return outcome("当前没有待审批的暂存变更。")
        lines = ["待审批变更："]
        for c in changes:
            self._remember_change(c)
            lines.append(f"- {c['change_id']} | {c['kind_label']} | {c['title']} | {c['summary']} | 状态：待审批")
        return outcome(fence("\n".join(lines)))

    # ---------------------------------------------------------------- 暂存写工具

    # stage_inventory_action：暂存库存变更（不生效，等运营批准）。
    def _tool_stage_inventory_action(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_inventory_action(
            str(args.get("product_id", "")), args.get("stock"), actor=self.actor
        )
        return self._staged(change)

    # stage_price_update：暂存调价（护栏在 service 里校验）。
    def _tool_stage_price_update(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_price_update(
            str(args.get("product_id", "")), args.get("price"), actor=self.actor
        )
        return self._staged(change)

    # stage_listing_update：暂存文案修改。
    def _tool_stage_listing_update(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_listing_update(
            str(args.get("product_id", "")), args.get("fields") or {}, actor=self.actor
        )
        return self._staged(change)

    # stage_promotion：暂存满减券，批准后立刻进入 C 端券引擎。
    def _tool_stage_promotion(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_promotion(
            str(args.get("name", "")),
            str(args.get("scope", "all")),
            args.get("threshold"),
            args.get("discount"),
            actor=self.actor,
        )
        return self._staged(change)

    # stage_campaign：暂存营销活动草稿。
    def _tool_stage_campaign(self, args: dict[str, Any]) -> dict[str, Any]:
        change = self.service.stage_campaign(
            str(args.get("name", "")), str(args.get("audience", "")), args.get("budget"),
            actor=self.actor,
        )
        return self._staged(change)

    # 暂存成功回话：强调「尚未生效」，要求模型下一步调用 present_change_preview 展示预览卡。
    def _staged(self, change: dict[str, Any]) -> dict[str, Any]:
        self._remember_change(change)
        return outcome(
            f"已暂存变更 {change['change_id']}（{change['kind_label']}）：{change['summary']}。"
            "该变更尚未生效，请调用 present_change_preview 展示预览卡给运营，等运营点击批准。"
        )

    # 审批闸门：change_id 不在 approved_change_ids 白名单时返回 held（host_approval），聊天里直接调用无法生效。
    def _tool_apply_change(self, args: dict[str, Any]) -> dict[str, Any]:
        change_id = str(args.get("change_id", "")).strip()
        if change_id not in self.state.get("approved_change_ids", []):
            return outcome(
                "暂存变更必须由运营在预览卡上点击「批准」才会生效，助手不能在聊天里直接应用。"
                "请调用 present_change_preview 展示预览卡。",
                status="held",
                reason="host_approval",
            )
        change = self.service.apply_change(change_id, actor=self.actor)
        self.state.get("approved_change_ids", []).remove(change_id)
        return outcome(f"已应用变更 {change_id}：{change['result_note']}", events=[change_event(change)])

    # 丢弃同样需要运营在预览卡点击（host_action_change_ids 白名单）。
    def _tool_discard_change(self, args: dict[str, Any]) -> dict[str, Any]:
        change_id = str(args.get("change_id", "")).strip()
        if change_id not in self.state.get("host_action_change_ids", []):
            return outcome(
                "丢弃操作同样需要运营在预览卡上点击「丢弃」。",
                status="held",
                reason="host_action",
            )
        change = self.service.discard_change(change_id, actor=self.actor)
        self.state.get("host_action_change_ids", []).remove(change_id)
        return outcome(f"已丢弃变更 {change_id}，未做任何修改。", events=[change_event(change)])

    # ---------------------------------------------------------------- 展示工具

    # 展示变更预览卡：从台账读最新变更对象，发 ui 事件 change_preview 给前端渲染批准/丢弃按钮。
    def _tool_present_change_preview(self, args: dict[str, Any]) -> dict[str, Any]:
        change_id = str(args.get("change_id", "")).strip()
        change = self.storage.get_change(change_id)
        # 只有变更归属人（或历史无 owner_id 的默认卖家）可以预览自己的变更。
        if change is None or (change.get("owner_id") or DEFAULT_OWNER_ID) != self.actor:
            return outcome(f"没有找到变更 {change_id}。", status="error")
        self._remember_change(change)
        return outcome(
            f"已展示变更 {change_id} 的预览卡，等待运营在卡片上点击批准或丢弃。",
            events=[ui_event("change_preview", {"change": change})],
        )

    # 展示指标卡：从快照取指定指标，格式化数值与环比后发 ui 事件。
    def _tool_present_metrics(self, args: dict[str, Any]) -> dict[str, Any]:
        snap = self.service.snapshot()
        names = args.get("metric_names") or ["sales", "orders", "conversion", "aov"]
        specs = {
            "sales": ("销售额", lambda v: f"¥{v:,.2f}", snap["sales"], snap["sales_delta_pct"]),
            "orders": ("订单数", lambda v: f"{int(v)}", snap["orders"], snap["orders_delta_pct"]),
            "traffic": ("访客数", lambda v: f"{int(v)}", snap["traffic"], snap["traffic_delta_pct"]),
            "conversion": ("转化率", lambda v: f"{v:.2%}", snap["conversion"], snap["conversion_delta_pct"]),
            "aov": ("客单价", lambda v: f"¥{v:,.2f}", snap["aov"], snap["aov_delta_pct"]),
        }
        cards = []
        for name in names:
            if name not in specs:
                continue
            label, formatter, value, delta = specs[name]
            cards.append(
                {
                    "key": name,
                    "label": label,
                    "value": value,
                    "display": formatter(value),
                    "delta_pct": delta,
                }
            )
        if not cards:
            return outcome("metric_names 里没有可识别的指标（sales/orders/traffic/conversion/aov）。", status="error")
        return outcome(
            "已展示经营指标卡。",
            events=[ui_event("metrics", {"title": "经营指标", "date": snap["date"], "cards": cards})],
        )

    # 展示今日简报卡：汇总待发货订单、订单异常与待审批变更。
    def _tool_present_digest(self, args: dict[str, Any]) -> dict[str, Any]:
        snap = self.service.snapshot()
        items: list[dict[str, Any]] = []
        for i in self.service.order_issues(self.actor)[:3]:
            items.append(
                {
                    "kind": "order",
                    "label": "订单异常",
                    "title": f"订单 {i['order_id']} 配送延误",
                    "detail": i["estimated_delivery"],
                    "ref_id": i["order_id"],
                }
            )
        for o in [x for x in self.service.seller_orders(self.actor, limit=10) if not x["my_shipped"]][:3]:
            items.append(
                {
                    "kind": "shipment",
                    "label": "待发货",
                    "title": f"订单 {o['order_id']} 等你发货（{len(o['my_items'])} 件）",
                    "detail": f"买家 {o['buyer']} · {o['placed_at']} · 本店小计 ¥{o['my_subtotal']:.2f}",
                    "ref_id": o["order_id"],
                }
            )
        for c in self.service.pending_changes(self.actor)[:3]:
            items.append(
                {
                    "kind": "change",
                    "label": "待审批",
                    "title": c["title"],
                    "detail": f"{c['change_id']} · {c['summary']}",
                    "ref_id": c["change_id"],
                }
            )
        payload = {"title": f"{snap['date']} 经营简报", "date": snap["date"], "items": items}
        return outcome("已展示今日经营简报卡。", events=[ui_event("digest", payload)])

    # ---------------------------------------------------------------- 记忆

    # save_memory：保存运营长期记忆（运营习惯、门店约定）。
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

    # recall_memories：回忆运营记忆。
    def _tool_recall_memories(self, args: dict[str, Any]) -> dict[str, Any]:
        facts = recall_facts(self.storage, self.user_id, str(args.get("query", "")))
        if not facts:
            return outcome("没有找到相关的运营记忆。")
        lines = [f"- {f['key']}: {f['value']}（{f['category']}）" for f in facts]
        return outcome(fence("已保存的运营记忆：\n" + "\n".join(lines)))


# ====================================================================== 商家工具 Schema


# 商家工具 Schema 列表（读 11 个 + stage 6 个 + apply/discard + 记忆 2 个 + 展示 3 个）。
def merchant_tools() -> list[dict[str, Any]]:
    skills = skill_names("merchant")

    def tool(name: str, description: str, properties: dict[str, Any] | None = None, required: list[str] | None = None) -> dict[str, Any]:
        schema: dict[str, Any] = {"type": "object", "properties": properties or {}}
        if required:
            schema["required"] = required
        return {"name": name, "description": description, "input_schema": schema}

    return [
        tool(
            "load_skill",
            "加载某个商家运营技能的规则正文；命中技能索引时在本轮调用。",
            {"skill_name": {"type": "string", "enum": skills or ["performance-insights"]}},
            ["skill_name"],
        ),
        tool("get_business_snapshot", "获取今日经营快照（销售额、订单、访客、转化率、客单价及环比）。"),
        tool(
            "query_metrics",
            "查询最近若干天的指标时间序列。",
            {
                "metric": {"type": "string", "enum": ["sales", "orders", "traffic"]},
                "days": {"type": "integer", "minimum": 1, "maximum": 30},
            },
            ["metric"],
        ),
        tool("get_campaign_performance", "查看营销活动花费、收入、预算与 ROAS。", {"query": {"type": "string"}}),
        tool("search_listings", "搜索/浏览商品列表（含价格、库存）。", {"query": {"type": "string"}}, []),
        tool("get_listing", "查看单个商品详情与成本/最低限价。", {"product_id": {"type": "string"}}, ["product_id"]),
        tool("get_order_issues", "查看订单异常（如配送延误）。"),
        tool("get_seller_orders", "查看被买家拍下的订单（只含本店商品，待发货在前）。"),
        tool("get_pricing_context", "查看某商品的成本、最低限价与毛利率，调价前必须先查。", {"product_id": {"type": "string"}}, ["product_id"]),
        tool("get_pending_changes", "查看当前待审批的暂存变更列表。"),
        tool(
            "stage_inventory_action",
            "暂存一个库存调整（不会立即生效，批准后才写入）。",
            {"product_id": {"type": "string"}, "stock": {"type": "integer", "minimum": 0}},
            ["product_id", "stock"],
        ),
        tool(
            "stage_price_update",
            "暂存一个调价（必须不低于最低限价，批准后才生效）。",
            {"product_id": {"type": "string"}, "price": {"type": "number", "minimum": 0}},
            ["product_id", "price"],
        ),
        tool(
            "stage_listing_update",
            "暂存商品标题或卖点简介修改（fields 支持的键：title / short_description）。",
            {"product_id": {"type": "string"}, "fields": {"type": "object"}},
            ["product_id", "fields"],
        ),
        tool(
            "stage_promotion",
            "暂存一张满减优惠券（批准后立即出现在 C 端券与凑单引擎）。",
            {
                "name": {"type": "string"},
                "scope": {"type": "string", "description": "all / category:分类名 / product:商品 id"},
                "threshold": {"type": "number"},
                "discount": {"type": "number"},
            },
            ["name", "scope", "threshold", "discount"],
        ),
        tool(
            "stage_campaign",
            "暂存一个营销活动草稿。",
            {"name": {"type": "string"}, "audience": {"type": "string"}, "budget": {"type": "number"}},
            ["name", "audience", "budget"],
        ),
        tool(
            "stage_shipment",
            "暂存一个订单发货（不会立即生效，运营在预览卡点批准后才发货；运单号可留空自动生成）。",
            {"order_id": {"type": "string"}, "tracking_no": {"type": "string"}},
            ["order_id"],
        ),
        tool("apply_change", "审批通过后应用暂存变更（聊天里直接调用会被宿主审批闸门拦下）。", {"change_id": {"type": "string"}}, ["change_id"]),
        tool("discard_change", "丢弃暂存变更（同样需要运营在预览卡点击丢弃）。", {"change_id": {"type": "string"}}, ["change_id"]),
        tool(
            "save_memory",
            "保存一条运营长期记忆（运营习惯、门店约定等）。",
            {"key": {"type": "string"}, "value": {"type": "string"}, "category": {"type": "string"}},
            ["key", "value"],
        ),
        tool("recall_memories", "按关键词回忆已保存的运营记忆。", {"query": {"type": "string"}}),
        tool(
            "present_metrics",
            "展示经营指标卡（指标名可选 sales / orders / traffic / conversion / aov）。",
            {"metric_names": {"type": "array", "items": {"type": "string"}}},
        ),
        tool("present_digest", "展示今日经营简报卡（待发货订单、订单异常、待审批变更汇总）。"),
        tool("present_change_preview", "展示暂存变更的预览卡，供运营点击批准或丢弃。", {"change_id": {"type": "string"}}, ["change_id"]),
    ]
