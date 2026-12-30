"""购物车写操作闸门：provenance（本会话见过）、规格、数量/行数上限、逐会话锁。

所有加购入口（模型工具调用、页面按钮）都只能经过这里，保证「模型只提议、服务端校验」。
"""

# 中文导读（购物车写闸门）：
# - 所有加购入口——模型工具 add_to_cart 与页面按钮 /api/cart/add——最终都调用这里的 add_to_cart。
# - 依次检查：数量 ≥1 → provenance（本会话见过）→ 规格（父商品必须选变体）→ 缺货 → 加锁后
#   行数上限（50）与单件上限（24）与库存截断 → 写入 PostgreSQL → 返回 cart_update 事件。
# - 会话级 asyncio.Lock 防止同一会话并发工具调用互相踩；同会话「回合」互斥在 app/turn_lock.py（Redis 分布式锁）。

from __future__ import annotations

import asyncio
from typing import Any

from .catalog import Catalog
from .config import MAX_CART_LINES, MAX_QUANTITY_PER_ITEM
from .events import cart_event, outcome
from .models import cart_payload
from .storage import Storage

# 两种会被「拦下（held）」的闸门原因：provenance = 商品未在本会话出现过；options = 父商品需要先选规格。
PROVENANCE_GATE = "provenance"
OPTIONS_GATE = "options"

# 购物车写锁：进程内按 session_id 的 asyncio.Lock，防止同一会话并发工具调用互相踩。
# 注意它和「聊天回合锁」不是一回事：回合锁在 app/turn_lock.py，容器里是 Redis SET NX EX 分布式锁。
_cart_locks: dict[str, asyncio.Lock] = {}


def _cart_lock(session_id: str) -> asyncio.Lock:
    lock = _cart_locks.get(session_id)
    if lock is None:
        lock = _cart_locks[session_id] = asyncio.Lock()
    return lock


# 把商品摘要写入会话 state[seen_products]，后续加购/展示都以它为「凭证」。
def remember_products(state: dict[str, Any], products: list[Any]) -> None:
    """把见过的商品写入会话 provenance（state["seen_products"]）。"""
    seen = state.setdefault("seen_products", {})
    for product in products:
        seen[product.product_id] = product.summary()


def _provenance_text(product_id: str) -> str:
    return (
        f"product_id {product_id} 没有出现在本次会话的商品目录或订单结果中，不能直接加购。"
        "请先调用 search_products 或 get_product_details 找到它，再用结果里的 product_id 操作购物车。"
    )


# 生成给模型/用户看的一句话购物车摘要。
def _cart_text(storage: Storage, catalog: Catalog, session_id: str) -> str:
    cart = storage.cart_payload(session_id, catalog)
    return f"购物车现有 {cart['item_count']} 件商品，小计 ¥{cart['subtotal']:.2f}。"


# 写操作成功后的统一收尾：重新读购物车、拼确认文本、附带 cart_update 事件。
def _written(prefix: str, storage: Storage, catalog: Catalog, session_id: str) -> dict[str, Any]:
    cart = storage.cart_payload(session_id, catalog)
    return outcome(
        f"{prefix}{_cart_text(storage, catalog, session_id)}",
        events=[cart_event(cart)],
    )


# 加购主流程：先做所有校验，再持锁写入。
async def add_to_cart(
    storage: Storage,
    catalog: Catalog,
    session_id: str,
    state: dict[str, Any],
    product_id: str,
    quantity: int = 1,
) -> dict[str, Any]:
    # 1) 数量下限。
    product_id = str(product_id or "").strip()
    if quantity < 1:
        return outcome("加购数量必须至少为 1。", status="error")
    seen = state.setdefault("seen_products", {})
    # 2) provenance：必须是本会话 search_products / get_product_details / 订单结果里出现过的 id，防止模型凭空编 id。
    if product_id not in seen:
        return outcome(_provenance_text(product_id), status="held", reason=PROVENANCE_GATE)
    product = catalog.by_id.get(product_id)
    if product is None:
        return outcome(_provenance_text(product_id), status="held", reason=PROVENANCE_GATE)
    # 3) options：带规格的父商品不能加购，提示模型先看 get_product_details 的 variants。
    if product.is_family:
        names = "、".join(product.options) or "规格"
        return outcome(
            f"product_id {product_id} 还有未选择的规格（{names}），购物车只接受具体规格（变体）。"
            "请调用 get_product_details 查看 variants，并选择对应规格的 product_id 加购。",
            status="held",
            reason=OPTIONS_GATE,
        )
    # 4) 缺货拦截：如果是变体缺货，附上同父商品下其他有货规格，方便模型给出替代。
    if product.stock <= 0:
        siblings = []
        if product.variant_of:
            parent = catalog.listings.get(product.variant_of)
            if parent:
                siblings = [
                    f"{v.product_id}（{v.price:.2f} 元，库存 {v.stock}）"
                    for v in parent.variants
                    if v.product_id != product_id and v.stock > 0
                ]
        extra = f" 其他有货规格：{'；'.join(siblings)}。" if siblings else ""
        return outcome(f"{product_id} 暂时缺货，未加入购物车。{extra}", status="error")

    async with _cart_lock(session_id):
        current = storage.cart_lines(session_id, catalog)
        # 5) 进入临界区：同会话并发加购串行执行；先重读购物车，再检查行数上限并计算可加数量。
        existing = next((line for line in current if line["product_id"] == product_id), None)
        if existing is None and len(current) >= MAX_CART_LINES:
            return outcome(f"购物车最多放 {MAX_CART_LINES} 种商品，已经满了。", status="error")
        before = int(existing["quantity"]) if existing else 0
        # 允许加入数量 = min(请求数量, 剩余可加到上限的量, 剩余库存)。
        allowed = min(quantity, max(0, MAX_QUANTITY_PER_ITEM - before), product.stock - before)
        if allowed <= 0:
            if before >= MAX_QUANTITY_PER_ITEM:
                return outcome(f"该商品已达单件上限 {MAX_QUANTITY_PER_ITEM}。", status="error")
            return outcome(f"{product_id} 库存不足，当前库存 {product.stock}。", status="error")
        storage.add_cart(session_id, product_id, allowed)
    # 被截断时在回话里说明原因（达单件上限还是库存不足）。
    if allowed < quantity:
        capped = "（已达单件上限 24）" if before + allowed >= MAX_QUANTITY_PER_ITEM else "（已按库存截断）"
    else:
        capped = ""
    return _written(f"已加入 {product_id} ×{allowed}{capped}。", storage, catalog, session_id)


# 改数量：不要求 provenance（商品已经在购物车里）；数量 0 等价移除；同样受上限与库存限制。
async def update_cart_item(
    storage: Storage,
    catalog: Catalog,
    session_id: str,
    product_id: str,
    quantity: int,
) -> dict[str, Any]:
    if quantity < 0:
        return outcome("数量不能是负数；0 表示移除该商品。", status="error")
    if quantity == 0:
        return await remove_from_cart(storage, catalog, session_id, product_id)
    async with _cart_lock(session_id):
        current = storage.cart_lines(session_id, catalog)
        line = next((l for l in current if l["product_id"] == product_id), None)
        if line is None:
            return outcome(f"{product_id} 不在购物车中。", status="error")
        product = catalog.by_id.get(product_id)
        if product is None:
            return outcome(_provenance_text(product_id), status="error")
        applied = min(quantity, MAX_QUANTITY_PER_ITEM, product.stock)
        if applied <= 0:
            return outcome(f"{product_id} 没有可用库存。", status="error")
        storage.set_cart_quantity(session_id, product_id, applied)
    note = "（已按单件上限或库存截断）" if applied < quantity else ""
    return _written(f"已将 {product_id} 的数量设为 {applied}{note}。", storage, catalog, session_id)


# 移除：商品不在购物车时不报错地返回提示。
async def remove_from_cart(
    storage: Storage,
    catalog: Catalog,
    session_id: str,
    product_id: str,
) -> dict[str, Any]:
    async with _cart_lock(session_id):
        current = storage.cart_lines(session_id, catalog)
        if not any(line["product_id"] == product_id for line in current):
            return outcome(f"购物车中没有 {product_id}，未做修改。", status="error")
        storage.remove_cart(session_id, product_id)
    return _written(f"已从购物车移除 {product_id}。", storage, catalog, session_id)


def current_cart(storage: Storage, catalog: Catalog, session_id: str) -> dict[str, Any]:
    return cart_payload(storage.cart_lines(session_id, catalog))
