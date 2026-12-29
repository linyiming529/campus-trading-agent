"""C19 优惠券与凑单引擎。

规则（演示口径）：
- 每单只展示一张最优券：优先能用（门槛已满足）且优惠最大的券；
- 还不够门槛的券给出「还差多少」以及最省钱的凑单商品组合（单品或两件）；
- 凑单只考虑券适用范围内、有库存、购物车里还没有的商品。
"""

# 中文导读（C19 优惠券与凑单引擎）：
# - 纯函数实现、不碰数据库/模型，方便单测：输入「购物车行 + 目录」，输出「可用券 + 下一张可凑的券 + 凑单推荐」。
# - 每张券的结果分三种状态：usable（门槛已满足）、almost（还差一点且能找到凑单品）、far（差额无凑单品）。
# - 券的 scope 支持 all / category:分类名 / product:商品 id；变体商品会回溯父商品判断范围。
# - 最终展示一张最优：已满足的选「优惠额最大、其次门槛最低」；几乎满足的选「差额最小、优惠最大」。

from __future__ import annotations

from typing import Any

from .catalog import Catalog
from .models import Coupon, Product


# 判断购物车某一行是否在券的适用范围内（用于算门槛达标金额）。
def _in_scope(coupon: Coupon, line: dict[str, Any], catalog: Catalog) -> bool:
    scope = coupon.scope
    if scope == "all":
        return True
    if scope.startswith("category:"):
        category = scope.split(":", 1)[1]
        product = catalog.by_id.get(line["product_id"])
        if product is None:
            return False
        # 分类券：变体行按父商品的分类算。
        parent = catalog.by_id.get(product.variant_of) if product.variant_of else None
        return product.category == category or (parent is not None and parent.category == category)
    if scope.startswith("product:"):
        target = scope.split(":", 1)[1]
        # 单品券：命中目标商品本身，或命中它的任一规格变体。
        if line["product_id"] == target:
            return True
        product = catalog.by_id.get(line["product_id"])
        return bool(product and product.variant_of == target)
    return False


# 同上，但输入是目录里的候选商品（用于筛凑单品）。
def _in_scope_product(coupon: Coupon, product: Product, catalog: Catalog) -> bool:
    scope = coupon.scope
    if scope == "all":
        return True
    if scope.startswith("category:"):
        category = scope.split(":", 1)[1]
        root = catalog.by_id.get(product.variant_of) if product.variant_of else product
        return product.category == category or bool(root and root.category == category)
    if scope.startswith("product:"):
        target = scope.split(":", 1)[1]
        return product.product_id == target or product.variant_of == target
    return False


# 凑单候选：不在购物车、能买到（variant_for 有货）、且符合券范围的商品。
def _candidates(coupon: Coupon, cart_pids: set[str], catalog: Catalog) -> list[Product]:
    result: list[Product] = []
    for listing in catalog.listings.values():
        if listing.product_id in cart_pids:
            continue
        record = catalog.variant_for(listing)
        if record is None:
            continue
        if record.product_id in cart_pids:
            continue
        if not _in_scope_product(coupon, record, catalog):
            continue
        result.append(record)
    return result


# 凑单算法：先找「单件就够门槛」，再找「两件加起来够门槛」；按 (超出金额, 总价) 最小排序。
def _best_addons(
    coupon: Coupon, gap: float, cart_pids: set[str], catalog: Catalog
) -> tuple[list[dict[str, Any]], float]:
    """凑到门槛最省钱：先看单件，再看两件；按（超出金额，总价）排序。"""
    candidates = sorted(_candidates(coupon, cart_pids, catalog), key=lambda p: p.price)
    # 只有价格 ≥ 差额的单品才是有效单件凑单。
    singles: list[tuple[float, float, list[Product]]] = []
    for product in candidates:
        if product.price >= gap:
            singles.append((product.price - gap, product.price, [product]))
    pairs: list[tuple[float, float, list[Product]]] = []
    # 只拿最便宜的 8 个候选两两组合，避免全排列；小规模演示够用。
    for i in range(min(len(candidates), 8)):
        for j in range(i + 1, min(len(candidates), 8)):
            total = candidates[i].price + candidates[j].price
            if total >= gap:
                pairs.append((total - gap, total, [candidates[i], candidates[j]]))
    # 优先选「多花得最少」，其次选「凑单总价最低」。
    choices = sorted(singles + pairs, key=lambda x: (x[0], x[1]))
    if not choices:
        return [], 0.0
    _, total, products = choices[0]
    return (
        [
            {
                "product_id": p.product_id,
                "title": p.title,
                "price": p.price,
                "option_values": p.option_values,
            }
            for p in products
        ],
        round(total, 2),
    )


# 主入口：逐张券计算达标金额、差额；达标直接算实付，未达标就找凑单方案。
def build_coupon_plan(cart_lines: list[dict[str, Any]], catalog: Catalog) -> dict[str, Any]:
    """构建当前购物车的券与凑单方案（纯函数，好测试）。"""
    cart_lines = [
        dict(l, line_total=round(float(l["price"]) * int(l["quantity"]), 2)) for l in cart_lines
    ]
    subtotal = round(sum(float(l["line_total"]) for l in cart_lines), 2)
    cart_pids = {l["product_id"] for l in cart_lines}
    if subtotal <= 0:
        return {"cart_subtotal": 0.0, "applied": None, "next": None, "options": []}

    options: list[dict[str, Any]] = []
    for coupon in catalog.coupons:
        # 达标金额：只累加在券范围内的购物车行；差额 gap = 门槛 - 达标金额。
        qualifying = round(
            sum(float(l["line_total"]) for l in cart_lines if _in_scope(coupon, l, catalog)), 2
        )
        gap = round(max(0.0, coupon.threshold - qualifying), 2)
        entry: dict[str, Any] = {
            "coupon_id": coupon.coupon_id,
            "name": coupon.name,
            "scope": coupon.scope,
            "threshold": coupon.threshold,
            "discount": coupon.discount,
            "qualifying_subtotal": qualifying,
            "gap": gap,
            "addons": [],
            "extra_spend": 0.0,
            "pay_after": None,
        }
        # 已达标：status=usable；实付 = 小计 - 优惠（不低于 0）。
        if gap <= 0:
            entry["status"] = "usable"
            entry["pay_after"] = round(max(0.0, subtotal - coupon.discount), 2)
        else:
            # 未达标：尝试凑单；凑单后实付 = 小计 + 凑单多花的钱 - 优惠。
            addons, extra = _best_addons(coupon, gap, cart_pids, catalog)
            if addons:
                entry["status"] = "almost"
                entry["addons"] = addons
                entry["extra_spend"] = extra
                entry["pay_after"] = round(max(0.0, subtotal + extra - coupon.discount), 2)
            else:
                entry["status"] = "far"
        options.append(entry)

    # 筛选与排序：usable 按优惠额降序、门槛升序；almost 按差额升序、优惠额降序。
    usable = sorted(
        (o for o in options if o["status"] == "usable"),
        key=lambda o: (-o["discount"], o["threshold"]),
    )
    almost = sorted(
        (o for o in options if o["status"] == "almost"),
        key=lambda o: (o["gap"], -o["discount"]),
    )
    # applied = 当前最优可用券；next = 最值得凑的下一张券。
    applied = usable[0] if usable else None
    next_best = almost[0] if almost else None
    return {
        "cart_subtotal": subtotal,
        "applied": applied,
        "next": next_best,
        "options": usable + almost,
    }


# 把结构化方案转成给模型看的中文摘要——模型只需转述，不允许自己心算折扣。
def plan_text(plan: dict[str, Any]) -> str:
    """给模型看的券方案摘要（不要让它自己心算）。"""
    subtotal = plan["cart_subtotal"]
    if subtotal <= 0:
        return "当前购物车是空的，暂无可用优惠券。可以先挑选商品。"
    lines = [f"购物车小计：¥{subtotal:.2f}"]
    applied = plan.get("applied")
    if applied:
        lines.append(
            f"当前最优可用券：{applied['coupon_id']}「{applied['name']}」立减 ¥{applied['discount']:.2f}，"
            f"预计实付 ¥{applied['pay_after']:.2f}。"
        )
    next_best = plan.get("next")
    if next_best:
        addon_text = " + ".join(
            f"{a['title']}（{a['product_id']}，¥{a['price']:.2f}）" for a in next_best["addons"]
        )
        lines.append(
            f"还能凑单：还差 ¥{next_best['gap']:.2f} 可用 {next_best['coupon_id']}「{next_best['name']}」"
            f"立减 ¥{next_best['discount']:.2f}；凑单推荐：{addon_text}，多花 ¥{next_best['extra_spend']:.2f}，"
            f"凑后预计实付 ¥{next_best['pay_after']:.2f}。"
        )
    if not applied and not next_best:
        lines.append("当前没有满足或接近满足门槛的优惠券。")
    return "\n".join(lines)
