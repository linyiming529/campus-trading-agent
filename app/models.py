"""领域模型：商品（含变体）、购物车、优惠券、订单、政策、用户与记忆事实。"""

# 中文导读：
# - 只有 Pydantic 数据模型（字段、默认值、少量计算属性），不包含业务逻辑。
# - Product 是主商品：variants 非空表示带规格的 family 商品，父商品本身不能直接加购；
#   每个 Variant 会在 catalog.py 里被展开成一份独立 Product（variant_of 指回父商品）。
# - cart_payload() 统一购物车形状：前端右侧购物车、工具文本、券引擎都用这一份结构。

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


# 规格变体：有自己的 product_id、价格与库存，是真正能被加购的条目。
class Variant(BaseModel):
    """带规格商品的某个具体规格（可以单独加购的 product_id）。"""

    product_id: str
    option_values: dict[str, str] = Field(default_factory=dict)
    price: float
    stock: int = 0


# 主商品记录。price 是默认展示价；有 variants 时前端展示最低有货规格价（见 tools._product_brief）。
class Product(BaseModel):
    product_id: str
    title: str
    brand: str = "郑大二手"
    category: str = ""
    price: float
    # 成本只给商家端定价护栏用（floor_price = cost × 1.15），不会出现在 C 端商品数据里。
    cost: float = 0.0
    stock: int = 0
    rating: float = 0.0
    review_count: int = 0
    short_description: str = ""
    long_description: str = ""
    attributes: dict[str, str] = Field(default_factory=dict)
    options: list[str] = Field(default_factory=list)
    variants: list[Variant] = Field(default_factory=list)
    # 变体商品记录会用这两个字段指向父商品；列表主记录为 None / 空。
    variant_of: str | None = None
    option_values: dict[str, str] = Field(default_factory=dict)
    # 商品图地址：内置商品没有图（None）；AI 新增商品指向 /api/products/{id}/image。
    image_url: str | None = None
    # 卖家归属：内置商品默认 demo-user；AI 新增商品归创建者，商家后台只能看/改自己的商品。
    owner_id: str | None = None

    @property
    # 是否带规格：有 variants 的父商品在加购闸门里会被要求先选具体规格。
    def is_family(self) -> bool:
        return bool(self.variants)

    @property
    def has_options(self) -> bool:
        return bool(self.variants)

    # 给前端卡片与会话 seen_products 的轻量摘要（不含长描述、成本）。
    def summary(self) -> dict[str, Any]:
        """给前端卡片与会话 seen_products 使用的轻量摘要。"""
        data = {
            "product_id": self.product_id,
            "title": self.title,
            "brand": self.brand,
            "category": self.category,
            "price": self.price,
            "stock": self.stock,
            "rating": self.rating,
            "short_description": self.short_description,
            "option_values": self.option_values,
            "variant_of": self.variant_of,
            "has_options": self.is_family,
        }
        # 只有带图的商品（AI 新增）才输出 image_url，保持内置商品摘要结构不变。
        if self.image_url:
            data["image_url"] = self.image_url
        return data


# 满减券：threshold 是门槛，discount 是立减额，scope 决定适用商品范围。
class Coupon(BaseModel):
    """满减券。scope 支持 all / category:类目名 / product:商品 id。"""

    coupon_id: str
    name: str
    threshold: float
    discount: float
    scope: str = "all"


class OrderItem(BaseModel):
    product_id: str
    title: str
    price: float
    quantity: int
    option_values: dict[str, str] = Field(default_factory=dict)


# 订单：全部存放在 PostgreSQL 的 orders 表（内置演示订单由种子数据写入，真实下单在此新增）；
# 两者都经 Catalog.orders 统一供查单、售后与「我的订单」页面使用。
class Order(BaseModel):
    order_id: str
    user_id: str
    status: str
    placed_at: str
    total: float
    items: list[OrderItem] = Field(default_factory=list)
    estimated_delivery: str = ""
    tracking_url: str = ""
    # 真实下单订单的补充字段（演示 fixtures 没有）：商品小计、优惠金额、券名与支付单号。
    subtotal: float | None = None
    discount: float = 0.0
    coupon_name: str = ""
    payment_id: str = ""
    # 收货信息（真实下单时填写）：{receiver_name, receiver_phone, delivery_method,
    # delivery_method_label, address}；演示 fixtures / 早期订单没有这一项，默认空 dict。
    shipping: dict[str, Any] = Field(default_factory=dict)
    # 发货记录（按卖家维度）：[{owner_id, status, shipped_at, tracking_no, items}]；
    # 订单可能包含多个卖家的商品，各自发自己那部分，全部发完整单状态才变 shipped。
    shipments: list[dict[str, Any]] = Field(default_factory=list)


class Policy(BaseModel):
    policy_id: str
    title: str
    category: str = ""
    content: str


# 用户画像：display_name/loyalty_tier 展示用，preferences 供系统提示拼动态上下文。
class UserProfile(BaseModel):
    user_id: str
    display_name: str = "访客"
    loyalty_tier: str | None = None
    preferences: dict[str, str] = Field(default_factory=dict)


# 长期记忆事实：按 key 唯一（upsert），category 限定在四种之一。
class MemoryFact(BaseModel):
    key: str
    value: str
    category: str = "preference"
    updated_at: str = ""
    source_session_id: str | None = None


# 把购物车行列表整理成统一 payload：每行带 line_total，顶层给件数与小计。
def cart_payload(lines: list[dict[str, Any]]) -> dict[str, Any]:
    """把购物车行整理成前端与工具结果共用的形状。"""
    items = []
    for line in lines:
        # 行小计 = 单价 × 数量，保留两位小数；所有金额都由服务端计算，不交给模型心算。
        line_total = round(float(line["price"]) * int(line["quantity"]), 2)
        item = {
            "product_id": line["product_id"],
            "title": line["title"],
            "price": float(line["price"]),
            "quantity": int(line["quantity"]),
            "line_total": line_total,
            "option_values": line.get("option_values") or {},
        }
        # 变体行附带 variant_of，前端可显示「属于某父商品」；普通商品不输出这个键。
        if line.get("variant_of"):
            item["variant_of"] = line["variant_of"]
        items.append(item)
    return {
        "items": items,
        "item_count": sum(item["quantity"] for item in items),
        "subtotal": round(sum(item["line_total"] for item in items), 2),
        "currency": "CNY",
    }
