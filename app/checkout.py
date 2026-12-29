"""真实下单（模拟微信支付）：预下单生成支付码 → 扫码确认 → 原子扣库存、写订单、清购物车。

# 中文导读（微信扫码支付下单）：
# - 两步流程：
#   1) create_payment：按当前会话购物车 + 最优优惠券算应付金额，生成支付单（PAY-xxxx）与二维码内容，
#      写入 payments 表，默认 10 分钟有效；此时只检查库存、不扣库存，也不写订单。
#   2) confirm_payment：用户点「我已完成支付」后调用；在数据库事务里校验支付单（归属 / 状态 / 过期）→
#      条件扣库存（stock_levels：stock >= qty 才扣，防超卖）→ 写 orders 表 → 支付单置 paid →
#      清空该会话购物车。任何一步失败整体回滚；同一支付单重复确认幂等返回同一订单。
# - 收货信息：confirm 时随支付确认一起提交（收货人、手机号、配送方式 pickup/express；
#   快递配送再填结构化地址：校区 campus + 宿舍楼 building + 房间号 room），Pydantic 严格校验后
#   写入订单 payload["shipping"]；校园自提不需要地址，服务端补固定自提点。
# - 默认地址：每个用户在 user_addresses 表有一份（收货人/手机号/校区/宿舍楼/房间）；
#   确认支付成功后按本次收货信息自动保存（快递更新校区楼栋，自提只更新姓名手机号），
#   用户也可在「我的订单」页通过 GET/PUT /api/me/address 查看修改；演示账号启动时预置。
# - 支付是演示模拟（不接真实微信商户）：二维码内容只是 weixin:// 伪链接，前端用 canvas 画成扫码图形。
# - 金额只由服务端算（购物车价格 + 券引擎），前端无法指定价格；库存扣减后的权威值在 stock_levels，
#   由目录中间件/本模块刷新回内存 Catalog，重启和多 worker 下都一致。
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .catalog import Catalog
from .coupons import build_coupon_plan

# 支付码有效期（秒）：超时后 confirm 返回 409「支付码已过期」，需重新发起支付。
PAYMENT_TTL_SECONDS = 600
# 新订单状态：处理中（待发货）；前端会显示「处理中」徽标。
NEW_ORDER_STATUS = "processing"
# 新订单的配送文案（演示环境，真实履约由卖家线下完成）。
NEW_ORDER_DELIVERY = "支付成功，预计 2-3 个工作日发货；也支持联系卖家校内自提"
# 配送方式：pickup 校园自提（免运费，固定自提点）；express 快递配送（必须选校区 + 填宿舍楼）。
PICKUP_POINT = "郑大二手集市校内自提点（菜鸟驿站旁）"
DELIVERY_LABELS = {"pickup": "校园自提", "express": "快递配送"}
# 校区枚举：默认地址与快递配送都用它校验（郑州大学各校区）。
CAMPUSES = ("主校区", "南校区", "北校区", "东校区")


# 把结构化地址拼成一行展示文案：校区 + 宿舍楼 + 房间号（房间号可空）。
def format_address(campus: str, building: str, room: str = "") -> str:
    return " ".join(part for part in (campus, building, room) if part)


# 收货信息模型：字段严格校验（extra=forbid），姓名/手机号/配送方式/校区/宿舍楼/房间全部由服务端复核。
class ShippingInfo(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    receiver_name: str = Field(default="")
    receiver_phone: str = Field(default="")
    delivery_method: str = Field(default="pickup")
    campus: str = Field(default="")
    building: str = Field(default="")
    room: str = Field(default="")
    # 服务端按配送方式生成：快递 = 校区 宿舍楼 房间号；自提 = 固定自提点。
    address: str = Field(default="")

    @field_validator("receiver_name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not (2 <= len(v) <= 20):
            raise ValueError("收货人姓名需为 2~20 个字")
        return v

    @field_validator("receiver_phone")
    @classmethod
    def _check_phone(cls, v: str) -> str:
        if not re.fullmatch(r"1[3-9]\d{9}", v):
            raise ValueError("手机号需为 11 位大陆手机号")
        return v

    @field_validator("delivery_method")
    @classmethod
    def _check_method(cls, v: str) -> str:
        if v not in DELIVERY_LABELS:
            raise ValueError("配送方式仅支持校园自提（pickup）或快递配送（express）")
        return v

    @field_validator("campus")
    @classmethod
    def _check_campus(cls, v: str) -> str:
        if v and v not in CAMPUSES:
            raise ValueError("校区需为：" + " / ".join(CAMPUSES))
        return v

    @field_validator("building")
    @classmethod
    def _check_building(cls, v: str) -> str:
        if len(v) > 30:
            raise ValueError("宿舍楼/楼栋不能超过 30 个字")
        return v

    @field_validator("room")
    @classmethod
    def _check_room(cls, v: str) -> str:
        if len(v) > 10:
            raise ValueError("房间号不能超过 10 个字")
        return v

    @model_validator(mode="after")
    def _check_address(self) -> "ShippingInfo":
        if self.delivery_method == "express":
            if self.campus not in CAMPUSES:
                raise ValueError("快递配送需要选择校区（" + " / ".join(CAMPUSES) + "）")
            if len(self.building) < 2:
                raise ValueError("快递配送需要填写宿舍楼/楼栋（至少 2 个字）")
            self.address = format_address(self.campus, self.building, self.room)
        else:
            # 校园自提不需要买家填地址，服务端统一写入固定自提点。
            self.address = PICKUP_POINT
        return self


# 校验并规范化收货信息：不合法抛 CheckoutError(422)（中文逐字段提示）；成功返回可直接写入订单的 dict。
def parse_shipping(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        raise CheckoutError(422, "请填写收货信息（收货人、手机号、配送方式与收货地址）。")
    try:
        info = ShippingInfo.model_validate(raw)
    except ValidationError as exc:
        labels = {
            "receiver_name": "收货人",
            "receiver_phone": "手机号",
            "delivery_method": "配送方式",
            "campus": "校区",
            "building": "宿舍楼",
            "room": "房间号",
        }
        parts = []
        for error in exc.errors()[:3]:
            loc = ".".join(str(x) for x in error.get("loc", ()))
            msg = str(error.get("msg", "")).replace("Value error, ", "")
            parts.append(f"{labels.get(loc, loc)}：{msg}")
        raise CheckoutError(422, "收货信息有误：" + "；".join(parts)) from exc
    return {
        **info.model_dump(),
        "delivery_method_label": DELIVERY_LABELS[info.delivery_method],
    }


# 默认收货地址模型（PUT /api/me/address）：比下单多要求校区与宿舍楼，房间号可选。
class DefaultAddress(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    receiver_name: str = Field(default="")
    receiver_phone: str = Field(default="")
    campus: str = Field(default="")
    building: str = Field(default="")
    room: str = Field(default="")

    @field_validator("receiver_name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not (2 <= len(v) <= 20):
            raise ValueError("收货人姓名需为 2~20 个字")
        return v

    @field_validator("receiver_phone")
    @classmethod
    def _check_phone(cls, v: str) -> str:
        if not re.fullmatch(r"1[3-9]\d{9}", v):
            raise ValueError("手机号需为 11 位大陆手机号")
        return v

    @field_validator("campus")
    @classmethod
    def _check_campus(cls, v: str) -> str:
        if v not in CAMPUSES:
            raise ValueError("校区需为：" + " / ".join(CAMPUSES))
        return v

    @field_validator("building")
    @classmethod
    def _check_building(cls, v: str) -> str:
        if not (2 <= len(v) <= 30):
            raise ValueError("宿舍楼/楼栋需为 2~30 个字")
        return v

    @field_validator("room")
    @classmethod
    def _check_room(cls, v: str) -> str:
        if len(v) > 10:
            raise ValueError("房间号不能超过 10 个字")
        return v


# 校验默认地址：不合法抛 CheckoutError(422, 中文原因)；成功返回含拼接 address 的 dict。
def parse_default_address(raw: dict[str, Any] | None) -> dict[str, Any]:
    if not raw:
        raise CheckoutError(422, "请填写默认收货地址（收货人、手机号、校区与宿舍楼）。")
    try:
        info = DefaultAddress.model_validate(raw)
    except ValidationError as exc:
        labels = {
            "receiver_name": "收货人",
            "receiver_phone": "手机号",
            "campus": "校区",
            "building": "宿舍楼",
            "room": "房间号",
        }
        parts = []
        for error in exc.errors()[:3]:
            loc = ".".join(str(x) for x in error.get("loc", ()))
            msg = str(error.get("msg", "")).replace("Value error, ", "")
            parts.append(f"{labels.get(loc, loc)}：{msg}")
        raise CheckoutError(422, "默认地址有误：" + "；".join(parts)) from exc
    data = info.model_dump()
    data["address"] = format_address(data["campus"], data["building"], data["room"])
    return data


# 默认地址的对外视图：补上拼接好的 address 与默认的 room，空地址返回 None。
def public_address(address: dict[str, Any] | None) -> dict[str, Any] | None:
    if not address:
        return None
    data = dict(address)
    data.setdefault("room", "")
    if data.get("campus") and data.get("building"):
        data["address"] = format_address(data["campus"], data["building"], data.get("room", ""))
    else:
        data["address"] = ""
    return data


# 支付成功后把本次收货信息合并进默认地址：快递更新校区/宿舍楼/房间；自提（无地址）保留原校区楼栋。
def save_default_address(storage: Any, user_id: str, shipping: dict[str, Any]) -> None:
    existing = storage.get_user_address(user_id) or {}
    keep_location = shipping.get("delivery_method") != "express"
    storage.save_user_address(
        user_id,
        {
            "receiver_name": shipping["receiver_name"],
            "receiver_phone": shipping["receiver_phone"],
            "campus": existing.get("campus", "") if keep_location else shipping.get("campus", ""),
            "building": existing.get("building", "") if keep_location else shipping.get("building", ""),
            "room": existing.get("room", "") if keep_location else shipping.get("room", ""),
        },
    )


class CheckoutError(Exception):
    """下单/支付过程中的业务错误：路由层转成对应的 HTTP 状态码与中文提示。"""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def _now() -> datetime:
    return datetime.now(UTC)


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


# 支付单号：PAY- + 8 位十六进制随机串（不透明、不可猜）。
def _new_payment_id() -> str:
    return "PAY-" + secrets.token_hex(4).upper()


# 二维码内容：仿微信 Native 支付返回的 code_url 形态；前端只负责把它画成二维码图形。
def _qr_content(payment_id: str) -> str:
    return f"weixin://wxpay/bizpayurl?pr={secrets.token_hex(8)}{payment_id[-4:].lower()}"


# 下一个订单号：取内置演示订单（ORD-1001..）与数据库真实订单里的最大数字 + 1。
def next_order_id(catalog: Catalog, existing: list[dict[str, Any]]) -> str:
    numbers: list[int] = []
    for order in [o.model_dump() for o in catalog.orders] + existing:
        order_id = str(order.get("order_id") or "")
        if order_id.startswith("ORD-") and order_id[4:].isdigit():
            numbers.append(int(order_id[4:]))
    return f"ORD-{max(numbers, default=1000) + 1}"


# 给前端的支付单视图：带剩余有效期 ttl_seconds，不暴露 session_id 等内部字段。
def public_payment(payment: dict[str, Any]) -> dict[str, Any]:
    expires_at = datetime.fromisoformat(payment["expires_at"])
    ttl = max(0, int((expires_at - _now()).total_seconds()))
    return {
        "payment_id": payment["payment_id"],
        "status": payment["status"],
        "amount": payment["amount"],
        "currency": payment["currency"],
        "subtotal": payment["subtotal"],
        "discount": payment["discount"],
        "coupon_id": payment["coupon_id"],
        "coupon_name": payment["coupon_name"],
        "items": payment["items"],
        "qr_content": payment["qr_content"],
        "created_at": payment["created_at"],
        "expires_at": payment["expires_at"],
        "ttl_seconds": ttl,
    }


# 第一步：生成支付单（不扣库存、不写订单）。购物车为空或库存不足直接报错，不产生垃圾支付单。
def create_payment(
    storage: Any,
    catalog: Catalog,
    session_id: str,
    user_id: str,
    *,
    ttl_seconds: int = PAYMENT_TTL_SECONDS,
) -> dict[str, Any]:
    lines = storage.cart_lines(session_id, catalog)
    if not lines:
        raise CheckoutError(400, "购物车是空的，无法发起支付。")
    for line in lines:
        product = catalog.by_id.get(line["product_id"])
        if product is None:
            raise CheckoutError(409, f"商品 {line['product_id']} 已下架，请先从购物车移除。")
        if product.stock < int(line["quantity"]):
            raise CheckoutError(
                409,
                f"「{product.title}」库存不足，仅剩 {max(0, product.stock)} 件，请调整购物车数量。",
            )

    # 金额全部以服务端重算为准：小计来自当前目录价，优惠来自券引擎对当前优惠券的最优选择。
    plan = build_coupon_plan(lines, catalog)
    subtotal = round(float(plan["cart_subtotal"]), 2)
    applied = plan.get("applied")
    discount = round(float(applied["discount"]), 2) if applied else 0.0
    amount = round(float(applied["pay_after"]), 2) if applied else subtotal
    items = [
        {
            "product_id": line["product_id"],
            "title": line["title"],
            "price": float(line["price"]),
            "quantity": int(line["quantity"]),
            "option_values": line.get("option_values") or {},
        }
        for line in lines
    ]

    payment_id = _new_payment_id()
    created = _now()
    expires = created + timedelta(seconds=ttl_seconds)
    payment = {
        "payment_id": payment_id,
        "user_id": user_id,
        "session_id": session_id,
        "status": "pending",
        "amount": amount,
        "currency": "CNY",
        "subtotal": subtotal,
        "discount": discount,
        "coupon_id": applied["coupon_id"] if applied else None,
        "coupon_name": applied["name"] if applied else None,
        "qr_content": _qr_content(payment_id),
        "items": items,
        "created_at": _iso(created),
        "expires_at": _iso(expires),
        "paid_at": None,
        "order_id": None,
    }
    storage.create_payment(payment)
    return public_payment(payment)


# 按订单号从库里找订单（幂等返回时用）。
def _find_order(storage: Any, order_id: str | None) -> dict[str, Any] | None:
    if not order_id:
        return None
    for row in storage.list_orders():
        if row.get("order_id") == order_id:
            return row
    return None


# 下单成功后把库里的库存与订单同步回当前进程内存目录（响应立即可见，不必等下一次请求中间件）。
def _refresh_catalog(storage: Any, catalog: Catalog) -> None:
    catalog.apply_stock_levels(storage.stock_levels())
    catalog.refresh_orders(storage.list_orders)


# 第二步：确认支付。真实扣库存 + 写订单 + 清购物车都在 storage.complete_checkout 的一个事务里完成；
# shipping 是收货信息（必填，校验失败 422，不扣库存不建单；重复确认已支付支付单时不要求再传）。
def confirm_payment(
    storage: Any,
    catalog: Catalog,
    payment_id: str,
    user_id: str,
    shipping: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payment = storage.get_payment(payment_id)
    if payment is None:
        raise CheckoutError(404, "支付单不存在，请重新发起支付。")
    if payment["user_id"] != user_id:
        raise CheckoutError(403, "无权操作他人的支付单。")
    # 幂等：已经支付过的支付单重复确认，直接返回当时生成的订单，不再扣库存、不再建单。
    if payment["status"] == "paid":
        existing = _find_order(storage, payment.get("order_id"))
        if existing is not None:
            return {"already_paid": True, "payment_id": payment_id, "order": existing}
        raise CheckoutError(409, "支付单已使用，但订单记录缺失，请联系管理员。")

    now = _now()
    paid_at = _iso(now)
    # 过期判断与事务内判断一致：ISO UTC 字符串同格式可直接比较。
    if paid_at > payment["expires_at"]:
        raise CheckoutError(409, "支付码已过期，请重新发起支付。")

    # 收货信息校验（姓名/手机号/配送方式/地址），不合格直接 422，支付单与购物车保持原样。
    shipping_info = parse_shipping(shipping)

    deductions = [(item["product_id"], int(item["quantity"])) for item in payment["items"]]
    # 第一次扣某商品时，用目录当前库存初始化 stock_levels 行（之后以库里的值为准）。
    initial_stocks = {
        product_id: catalog.by_id[product_id].stock
        for product_id, _ in deductions
        if product_id in catalog.by_id
    }

    for _ in range(5):
        order_id = next_order_id(catalog, storage.list_orders())
        order_payload = {
            "order_id": order_id,
            "user_id": user_id,
            "status": NEW_ORDER_STATUS,
            "placed_at": now.strftime("%Y-%m-%d"),
            "total": payment["amount"],
            "items": payment["items"],
            "estimated_delivery": NEW_ORDER_DELIVERY,
            "tracking_url": "",
            "subtotal": payment["subtotal"],
            "discount": payment["discount"],
            "coupon_name": payment["coupon_name"] or "",
            "payment_id": payment_id,
            # 收货信息：{receiver_name, receiver_phone, delivery_method, delivery_method_label, address}
            "shipping": shipping_info,
            # 发货记录按卖家维度累加（下完单为空，卖家发货时写入）。
            "shipments": [],
        }
        result = storage.complete_checkout(
            payment_id, user_id, order_payload, deductions, initial_stocks, paid_at
        )
        status = result["status"]
        # 并发下另一个支付单抢到同一订单号：换下一个号重试（事务已回滚，库存未被扣）。
        if status == "order_id_conflict":
            continue
        if status in ("paid", "already_paid"):
            _refresh_catalog(storage, catalog)
            # 下单成功顺手把本次收货信息保存为默认地址（下次下单弹窗自动带出）。
            save_default_address(storage, user_id, shipping_info)
            return {
                "already_paid": status == "already_paid",
                "payment_id": payment_id,
                "order": result.get("order") or order_payload,
            }
        if status == "out_of_stock":
            # 事务回滚了库存，但其它 worker 可能已把库存改低；刷新目录后再提示实际剩余。
            _refresh_catalog(storage, catalog)
            product_id = str(result.get("product_id", ""))
            product = catalog.by_id.get(product_id)
            title = product.title if product else product_id
            raise CheckoutError(
                409,
                f"「{title}」库存不足，仅剩 {int(result.get('available', 0))} 件，"
                "支付未完成，请调整购物车后重试。",
            )
        if status == "expired":
            raise CheckoutError(409, "支付码已过期，请重新发起支付。")
        if status == "forbidden":
            raise CheckoutError(403, "无权操作他人的支付单。")
        if status == "not_found":
            raise CheckoutError(404, "支付单不存在，请重新发起支付。")
        raise CheckoutError(409, "支付单已失效，请重新发起支付。")
    raise CheckoutError(500, "订单号分配失败，请重试。")
