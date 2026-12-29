"""商品目录与静态业务数据：加载 JSON fixtures，提供中文分词搜索、订单/政策/用户查询。"""

# 中文导读：
# - 「内存目录」：启动时把 app/data/*.json 读进内存，整个进程共用；运行期可由 AI 新增商品（
#   custom_products 表），refresh_custom() 按库里的内容增量重建自定义商品部分。
# - 两张索引：listings = 主商品（含带规格的父商品）；by_id = 主商品 + 展开后的每个变体（按 id 查它）。
# - 中文检索很轻量：tokenize 把中文切成「整段 + 相邻两字二元组」，再按字段权重打分
#   （标题 6 分、分类 3 分、品牌/属性 1.5 分、描述 1 分），有货再 +10；演示够用，生产可换向量检索/ES。

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Callable

from .models import Coupon, Order, Policy, Product, UserProfile

# 内置商品的默认卖家（products.json 里没有 owner_id）：演示账号 demo-user 名下的店铺。
DEFAULT_OWNER_ID = "demo-user"

# 两条正则：连续中文片段、连续英文/数字小写词。
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[a-z0-9]+")

# 很小的一组同义词，用于中文检索召回（够演示，生产可换向量检索/ES）。
SYNONYMS: dict[str, list[str]] = {
    "帐篷": ["露营", "户外"],
    "露营": ["帐篷", "户外"],
    "锅": ["厨房", "煎锅", "锅铲"],
    "咖啡": ["咖啡机", "厨房"],
    "键盘": ["办公", "电脑"],
    "鼠标": ["办公", "电脑"],
    "箱子": ["行李箱", "登机箱", "旅行"],
    "行李箱": ["登机箱", "旅行"],
    "宠物": ["狗", "玩具"],
    "睡袋": ["露营", "户外"],
    "灯": ["露营灯", "户外"],
}


# 切词策略：中文整段保留（提高完整词命中），长度 >2 时再补所有相邻二元组；英文数字按词切；去重保序。
def tokenize(text: str) -> list[str]:
    """中文按整段+重叠二元组切词，英文数字按单词切。"""
    text = text.lower()
    tokens: list[str] = []
    for run in _CJK.findall(text):
        if len(run) <= 2:
            tokens.append(run)
        else:
            tokens.append(run)
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))
    tokens.extend(_WORD.findall(text))
    return list(dict.fromkeys(tokens))


class Catalog:
    """内存目录：`listings` 是主商品，`by_id` 额外展开规格变体。"""

    # 初始化：先加载商品主记录，再把每个 Variant 展开成独立商品放进 by_id，最后加载其余数据文件。
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        raw_products = json.loads((data_dir / "products.json").read_text(encoding="utf-8"))
        self.listings: dict[str, Product] = {}
        self.by_id: dict[str, Product] = {}
        # 运行期由 AI 新增的商品 id（含其变体）记在 _custom_ids；_custom_signature 用于判断库里是否变了。
        self._custom_ids: set[str] = set()
        self._custom_signature: str | None = None
        for entry in raw_products["products"]:
            self._register_product(Product.model_validate(entry))

        # 以下依次加载：优惠券、订单、政策、用户画像、记忆种子、商家经营日数据与活动。
        self.coupons: list[Coupon] = [
            Coupon.model_validate(c)
            for c in json.loads((data_dir / "coupons.json").read_text(encoding="utf-8"))["coupons"]
        ]
        self.orders: list[Order] = [
            Order.model_validate(o)
            for o in json.loads((data_dir / "orders.json").read_text(encoding="utf-8"))["orders"]
        ]
        # 内置演示订单的 id 固定不动；refresh_orders 会把数据库里的真实订单合并进 self.orders。
        self._static_order_ids: set[str] = {o.order_id for o in self.orders}
        self._order_signature: str | None = None
        self.policies: list[Policy] = [
            Policy.model_validate(p)
            for p in json.loads((data_dir / "policies.json").read_text(encoding="utf-8"))["policies"]
        ]
        self.users: dict[str, UserProfile] = {
            u["user_id"]: UserProfile.model_validate(u)
            for u in json.loads((data_dir / "users.json").read_text(encoding="utf-8"))["users"]
        }
        seed = json.loads((data_dir / "memory_seed.json").read_text(encoding="utf-8"))
        self.memory_seed: dict[str, list[dict[str, Any]]] = seed

        self.metrics: list[dict[str, Any]] = json.loads(
            (data_dir / "merchant_metrics.json").read_text(encoding="utf-8")
        )["daily"]
        self.campaigns: list[dict[str, Any]] = json.loads(
            (data_dir / "merchant_campaigns.json").read_text(encoding="utf-8")
        )["campaigns"]

    # 注册一个商品并展开它的规格变体：主商品进 listings + by_id，变体只进 by_id。
    def _register_product(self, product: Product, *, custom: bool = False) -> None:
        # 归属：内置商品没有 owner_id，默认归演示卖家；AI 新增商品自带创建者（owner_id）。
        if product.owner_id is None:
            product.owner_id = DEFAULT_OWNER_ID
        self.listings[product.product_id] = product
        self.by_id[product.product_id] = product
        # 展开变体：复制父商品字段，换成变体自己的 id/标题/价格/库存，并清空 options/variants 避免递归。
        for variant in product.variants:
            variant_product = product.model_copy(
                update={
                    "product_id": variant.product_id,
                    "title": f"{product.title}（{'/'.join(variant.option_values.values())}）",
                    "price": variant.price,
                    "stock": variant.stock,
                    "options": [],
                    "variants": [],
                    "variant_of": product.product_id,
                    "option_values": variant.option_values,
                }
            )
            self.by_id[variant.product_id] = variant_product
        if custom:
            self._custom_ids.add(product.product_id)
            self._custom_ids.update(variant.product_id for variant in product.variants)

    # 从存储层同步自定义商品：内容签名没变就跳过；变了就移除旧 custom 商品后整体重建。
    # 两个 uvicorn worker 各自在请求前调用它，从而实现多进程最终一致。
    def refresh_custom(self, loader: Callable[[], list[dict[str, Any]]]) -> None:
        """按存储层返回的自定义商品列表刷新内存目录（内置商品不受影响）。"""
        rows = loader()
        signature = hashlib.sha256(
            json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if signature == self._custom_signature:
            return
        for product_id in self._custom_ids:
            self.listings.pop(product_id, None)
            self.by_id.pop(product_id, None)
        self._custom_ids.clear()
        for row in rows:
            self._register_product(Product.model_validate(row), custom=True)
        self._custom_signature = signature

    # 本进程立即注册刚保存的新商品（不等下一次 refresh）；签名置空，让下次刷新以库为准对齐。
    def add_product(self, product: Product) -> None:
        if product.product_id in self.by_id or product.product_id in self.listings:
            raise ValueError(f"商品 id 已存在：{product.product_id}")
        self._register_product(product, custom=True)
        self._custom_signature = None

    # 删除一个自定义商品（连它的变体一起）；内置商品不在 _custom_ids 里，拒绝删除。
    def remove_custom_product(self, product_id: str) -> bool:
        if product_id not in self._custom_ids:
            return False
        product = self.listings.get(product_id) or self.by_id.get(product_id)
        ids = {product_id}
        if product is not None:
            ids.update(variant.product_id for variant in product.variants)
        for item in ids:
            self.listings.pop(item, None)
            self.by_id.pop(item, None)
            self._custom_ids.discard(item)
        self._custom_signature = None
        return True

    # 从存储层同步真实下单产生的订单：内容签名没变就跳过；变了就重建「内置订单 + 库订单」。
    # 每个 /api/ 请求前中间件会调用它，因此 A worker 下的订单在 B worker 也能查到。
    def refresh_orders(self, loader: Callable[[], list[dict[str, Any]]]) -> None:
        """按存储层返回的订单列表刷新内存中的动态订单（内置演示订单保持不变）。"""
        rows = loader()
        signature = hashlib.sha256(
            json.dumps(rows, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if signature == self._order_signature:
            return
        dynamic_ids = {o.order_id for o in self.orders if o.order_id not in self._static_order_ids}
        self.orders = [o for o in self.orders if o.order_id not in dynamic_ids]
        existing = {o.order_id for o in self.orders}
        for row in rows:
            if row["order_id"] in existing:
                continue
            self.orders.append(Order.model_validate(row))
        self._order_signature = signature

    # 应用库存覆盖表：下单扣减 / 商家改库存后，以库里的 stock_levels 为权威值同步到内存目录。
    # 主商品同时更新 listings 与 by_id（同一对象）；变体还要同步父商品 variants 里那份库存。
    def apply_stock_levels(self, levels: dict[str, int]) -> None:
        for product_id, stock in levels.items():
            product = self.by_id.get(product_id)
            if product is None:
                continue
            product.stock = int(stock)
            if product.variant_of:
                parent = self.listings.get(product.variant_of)
                if parent is not None:
                    for variant in parent.variants:
                        if variant.product_id == product_id:
                            variant.stock = int(stock)

    # -- 用户、订单、政策 ------------------------------------------------------------

    # 未登记用户返回「访客」兜底画像，不报错。
    def profile(self, user_id: str) -> UserProfile:
        return self.users.get(user_id) or UserProfile(user_id=user_id, display_name="访客")

    # 某用户的订单按日期倒序（最新在前）；订单查询与售后只读这里。
    def orders_for(self, user_id: str) -> list[Order]:
        return sorted(
            (o for o in self.orders if o.user_id == user_id),
            key=lambda o: o.placed_at,
            reverse=True,
        )

    # 查单同时校验归属：只能查到自己的订单，别人的订单返回 None。
    def find_order(self, user_id: str, order_id: str) -> Order | None:
        return next((o for o in self.orders if o.user_id == user_id and o.order_id == order_id), None)

    # 政策检索：同样先切词，按「词在各政策标题/分类/正文出现的次数」累计打分取前 limit 条。
    def search_policies(self, query: str, limit: int = 2) -> list[Policy]:
        tokens = tokenize(query)
        scored: list[tuple[int, Policy]] = []
        for policy in self.policies:
            haystack = f"{policy.title} {policy.category} {policy.content}".lower()
            score = sum(haystack.count(token) for token in tokens)
            if score:
                scored.append((score, policy))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [policy for _, policy in scored[:limit]]

    # -- 商品检索 -------------------------------------------------------------------

    # 把商品拍平成五个待匹配字段，统一小写。
    def _searchable(self, product: Product) -> dict[str, str]:
        return {
            "title": product.title.lower(),
            "brand": product.brand.lower(),
            "category": product.category.lower(),
            "attributes": " ".join(f"{k}{v}" for k, v in product.attributes.items()).lower(),
            "description": f"{product.short_description} {product.long_description}".lower(),
        }

    # 商品搜索：原词 + 同义词扩展后逐字段累计权重分；完全匹配不到返回空列表。
    def search(self, query: str, limit: int = 6) -> list[Product]:
        query = query.strip()
        if not query:
            return []
        tokens = tokenize(query)
        expanded: list[str] = []
        for token in tokens:
            expanded.append(token)
            expanded.extend(SYNONYMS.get(token, []))
        scored: list[tuple[float, Product]] = []
        for product in self.listings.values():
            fields = self._searchable(product)
            score = 0.0
            # 字段权重：标题 6 / 分类 3 / 品牌 1.5 / 属性 1.5 / 描述 1。
            for token in dict.fromkeys(expanded):
                if token in fields["title"]:
                    score += 6
                if token in fields["category"]:
                    score += 3
                if token in fields["brand"]:
                    score += 1.5
                if token in fields["attributes"]:
                    score += 1.5
                if token in fields["description"]:
                    score += 1
            if score > 0:
                # 有货优先，再按相关度
                # 有货（自身或有任一规格有货）额外 +10，同分时有货排前面。
                avail = 10 if (product.stock > 0 or any(v.stock > 0 for v in product.variants)) else 0
                scored.append((score + avail, product))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [product for _, product in scored[: max(1, min(limit, 10))]]

    # 凑单用：优先主商品本身（有货），否则找第一个有货的变体，都无货返回 None。
    def variant_for(self, listing: Product) -> Product | None:
        """给凑单推荐选中一个可买的具体商品（有规格时取最便宜的有货变体）。"""
        if listing.stock > 0:
            return listing
        for variant in listing.variants:
            record = self.by_id.get(variant.product_id)
            if record and record.stock > 0:
                return record
        return None
