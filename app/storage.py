"""状态持久化：会话（带版本 CAS）、消息、购物车、长期记忆与商家变更台账。

两个后端实现同一套接口，由 make_storage() 按 DATABASE_URL 选择：
- Storage：SQLite + 标准库，单进程演示/无外部服务时跑测试用；
- PostgresStorage：psycopg3 连接 PostgreSQL，跨 uvicorn worker / 多容器共享状态，
  会话 CAS 与购物车原子累加都由数据库事务保证。

上层（main / gates / merchant / memory）只依赖方法名，不关心用的是哪个后端。
"""

# 中文导读（状态层）：
# - 两个类的方法一一对应，SQL 方言不同：SQLite 用 ? 占位与 INSERT OR REPLACE，PostgreSQL 用 %s 与 ON CONFLICT。
# - 14 张表：sessions（会话文档 + version 乐观锁）、session_messages（对话消息，按 seq 追加）、
#   cart_items（购物车）、memory_facts（长期记忆）、memory_purges（清除代次）、
#   memory_seed_markers（种子记忆是否播过）、merchant_changes（商家暂存变更台账）、
#   auth_users（注册账号：scrypt 哈希 + 盐 + 角色）、auth_tokens（登录令牌的 SHA-256 摘要 + 过期时间）、
#   custom_products（AI 新增的商品：payload JSON + 可选商品图 base64）、
#   payments（微信支付预下单：金额/券/商品快照/二维码/过期时间/状态）、
#   orders（真实下单生成的订单；list_orders 合并进 Catalog 供查单与「我的订单」）、
#   stock_levels（库存覆盖：下单扣减与商家改库存后的权威值，重启/多 worker 不丢）、
#   user_addresses（每个用户的默认收货地址：收货人/手机号/校区/宿舍楼/房间）。
# - 并发要点：save_session 用 UPDATE ... WHERE version=... 做 CAS（版本不符抛 SessionConflictError，路由层转 409）；
#   购物车 add_cart 用 ON CONFLICT DO UPDATE 做原子累加；PG 版每方法一个事务，异常自动 rollback。
# - PostgreSQL 版用 dict_row 行工厂，让 row["列名"] 与 sqlite3.Row 写法一致，读逻辑可以直接对齐。

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

from . import config
from .catalog import Catalog
from .models import cart_payload


class SessionConflictError(RuntimeError):
    """版本号不匹配：另一个请求先写了同一个会话。"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# 自定义商品行 → ：payload早期数据没写 owner_id，用录入人 created_by 兜底。
def _with_owner(row: Any) -> dict[str, Any]:
    payload = json.loads(row["payload"])
    payload.setdefault("owner_id", row["created_by"])
    return payload


# 支付单行 → dict（items 从 JSON 还原成列表）。
def _payment_from_row(row: Any) -> dict[str, Any]:
    return {
        "payment_id": row["payment_id"],
        "user_id": row["user_id"],
        "session_id": row["session_id"],
        "status": row["status"],
        "amount": float(row["amount"]),
        "currency": row["currency"],
        "subtotal": float(row["subtotal"]),
        "discount": float(row["discount"]),
        "coupon_id": row["coupon_id"],
        "coupon_name": row["coupon_name"],
        "qr_content": row["qr_content"],
        "items": json.loads(row["items"]),
        "created_at": row["created_at"],
        "expires_at": row["expires_at"],
        "paid_at": row["paid_at"],
        "order_id": row["order_id"],
    }


# 内部回滚信号：complete_checkout 里任何「非成功」分支都 raise 它，让事务整体回滚后再把结果交给外层。
class _RollbackCheckout(Exception):
    def __init__(self, result: dict[str, Any]) -> None:
        super().__init__(result.get("status"))
        self.result = result


# 单连接 + 可重入锁：SQLite 连接默认不能跨线程共享，所以每个操作都加锁串行。
class Storage:
    # 后端标识，供 /api/health 暴露当前实际使用的状态层。
    backend_name = "sqlite"

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self._lock = threading.RLock()
        # check_same_thread=False 允许在线程池里使用同一连接；行按列名访问。
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _create_schema(self) -> None:
        with self._lock:
            # 建表（幂等 IF NOT EXISTS）：注释里说的 7 张表都在这里定义。
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    document TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS session_messages (
                    session_id TEXT NOT NULL,
                    seq INTEGER NOT NULL,
                    message TEXT NOT NULL,
                    PRIMARY KEY (session_id, seq)
                );
                CREATE TABLE IF NOT EXISTS cart_items (
                    session_id TEXT NOT NULL,
                    product_id TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    added_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (session_id, product_id)
                );
                CREATE TABLE IF NOT EXISTS memory_facts (
                    subject_id TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'preference',
                    updated_at TEXT NOT NULL,
                    source_session_id TEXT,
                    PRIMARY KEY (subject_id, key)
                );
                CREATE TABLE IF NOT EXISTS memory_purges (
                    subject_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS memory_seed_markers (
                    subject_id TEXT PRIMARY KEY,
                    seeded_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS merchant_changes (
                    change_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    resolved_at TEXT
                );
                CREATE TABLE IF NOT EXISTS auth_users (
                    user_id TEXT PRIMARY KEY,
                    password_hash TEXT NOT NULL,
                    salt TEXT NOT NULL,
                    role TEXT NOT NULL DEFAULT 'customer',
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS auth_tokens (
                    token_hash TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS custom_products (
                    product_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    image_base64 TEXT,
                    image_type TEXT,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS payments (
                    payment_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    amount REAL NOT NULL,
                    currency TEXT NOT NULL DEFAULT 'CNY',
                    subtotal REAL NOT NULL,
                    discount REAL NOT NULL DEFAULT 0,
                    coupon_id TEXT,
                    coupon_name TEXT,
                    qr_content TEXT NOT NULL,
                    items TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    paid_at TEXT,
                    order_id TEXT
                );
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stock_levels (
                    product_id TEXT PRIMARY KEY,
                    stock INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS user_addresses (
                    user_id TEXT PRIMARY KEY,
                    payload TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            self._conn.commit()

    # ------------------------------------------------------------------ 会话

    def start_session(self, user_id: str, kind: str = "storefront") -> dict[str, Any]:
        # 24 字节加密随机数 → URL-safe Base64，固定 32 字符，作为会话凭证（不可猜、可放请求头）。
        session_id = secrets.token_urlsafe(24)
        document = {
            "user_id": user_id,
            # 新会话文档：state.seen_products 记录本会话见过的商品（provenance 凭证）；pending_app_events 记录页面按钮操作。
            "state": {"seen_products": {}},
            "pending_app_events": [],
            "kind": kind,
        }
        now = _now()
        with self._lock:
            self._conn.execute(
                "INSERT INTO sessions (session_id, user_id, version, document, created_at, updated_at)"
                " VALUES (?, ?, 1, ?, ?, ?)",
                # 插入初始行 version=1，后续 save_session 用这个版本号做 CAS。
                (session_id, user_id, json.dumps(document, ensure_ascii=False), now, now),
            )
            self._conn.commit()
        return {
            "session_id": session_id,
            "user_id": user_id,
            "state": json.loads(json.dumps(document["state"])),
            "messages": [],
            "pending_app_events": [],
            "kind": kind,
            "version": 1,
            "stored_messages": 0,
            "stored_state": document,
        }

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                # 读会话文档 + 全部消息（按 seq 排序）；查不到返回 None，路由层会转成 401。
                "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                return None
            rows = self._conn.execute(
                "SELECT message FROM session_messages WHERE session_id = ? ORDER BY seq",
                (session_id,),
            ).fetchall()
        document = json.loads(row["document"])
        messages = [json.loads(item["message"]) for item in rows]
        # 状态与待办事件做深拷贝：否则修改 record["state"] 会同步改掉 stored_state，
        # save_session 的「文档是否变化」判断会误认为没变而不写库。
        state = json.loads(json.dumps(document.get("state") or {"seen_products": {}}))
        pending = list(document.get("pending_app_events") or [])
        return {
            "session_id": session_id,
            "user_id": document["user_id"],
            "state": state,
            "messages": messages,
            "pending_app_events": pending,
            "kind": document.get("kind", "storefront"),
            "version": int(row["version"]),
            "stored_messages": len(messages),
            "stored_state": document,
        }

    def save_session(self, record: dict[str, Any]) -> None:
        """只有状态文档变化或新增了消息时才写；版本按 CAS 递增，冲突抛 SessionConflictError。"""
        document = {
            "user_id": record["user_id"],
            "state": record["state"],
            "pending_app_events": list(record.get("pending_app_events") or []),
            "kind": record.get("kind", "storefront"),
        }
        # 组装要写回的文档；如果文档没变、也没有新消息，直接返回（不递增版本）。
        grew = len(record["messages"]) > record["stored_messages"]
        if document == record["stored_state"] and not grew:
            return
        with self._lock:
            cursor = self._conn.execute(
                # CAS 更新：只有数据库里的 version 还等于加载时的版本才成功，并把 version+1。
                "UPDATE sessions SET version = version + 1, document = ?, updated_at = ?"
                " WHERE session_id = ? AND version = ?",
                (
                    json.dumps(document, ensure_ascii=False),
                    _now(),
                    record["session_id"],
                    record["version"],
                ),
            )
            # rowcount=0 说明另一个请求先改了这个会话 → 抛 SessionConflictError（上层返回 409 或记日志）。
            if cursor.rowcount == 0:
                raise SessionConflictError(record["session_id"])
            if grew:
                # 新增的消息按 seq 追加（只写 stored_messages 之后的部分）。
                for offset, message in enumerate(record["messages"][record["stored_messages"] :]):
                    self._conn.execute(
                        "INSERT OR REPLACE INTO session_messages (session_id, seq, message)"
                        " VALUES (?, ?, ?)",
                        (
                            record["session_id"],
                            record["stored_messages"] + offset,
                            json.dumps(message, ensure_ascii=False),
                        ),
                    )
            self._conn.commit()
        record["version"] += 1
        record["stored_state"] = json.loads(json.dumps(document, ensure_ascii=False))
        record["stored_messages"] = len(record["messages"])

    # 删除会话时一并清理它的消息与购物车行。
    def delete_session(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM session_messages WHERE session_id = ?", (session_id,))
            self._conn.execute("DELETE FROM cart_items WHERE session_id = ?", (session_id,))
            self._conn.commit()

    def session_exists(self, session_id: str) -> bool:
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM sessions WHERE session_id = ?", (session_id,)
                ).fetchone()
                is not None
            )

    # ------------------------------------------------------------------ 购物车

    def add_cart(self, session_id: str, product_id: str, quantity: int) -> None:
        now = _now()
        with self._lock:
            self._conn.execute(
                # 原子累加：同 (session_id, product_id) 已存在则 quantity 相加，不会丢更新。
                "INSERT INTO cart_items (session_id, product_id, quantity, added_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(session_id, product_id) DO UPDATE SET"
                " quantity = cart_items.quantity + excluded.quantity, updated_at = excluded.updated_at",
                (session_id, product_id, quantity, now, now),
            )
            self._conn.commit()

    def set_cart_quantity(self, session_id: str, product_id: str, quantity: int) -> None:
        with self._lock:
            # quantity<=0 视为移除该行，否则直接覆盖数量。
            if quantity <= 0:
                self._conn.execute(
                    "DELETE FROM cart_items WHERE session_id = ? AND product_id = ?",
                    (session_id, product_id),
                )
            else:
                self._conn.execute(
                    "UPDATE cart_items SET quantity = ?, updated_at = ?"
                    " WHERE session_id = ? AND product_id = ?",
                    (quantity, _now(), session_id, product_id),
                )
            self._conn.commit()

    def remove_cart(self, session_id: str, product_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "DELETE FROM cart_items WHERE session_id = ? AND product_id = ?",
                (session_id, product_id),
            )
            self._conn.commit()

    def clear_cart(self, session_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM cart_items WHERE session_id = ?", (session_id,))
            self._conn.commit()

    # 读购物车行：标题/价格/规格实时从内存目录取（商家改价后立刻反映），目录里不存在的商品跳过。
    def cart_lines(self, session_id: str, catalog: Catalog) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT product_id, quantity FROM cart_items WHERE session_id = ?"
                " ORDER BY added_at, product_id",
                (session_id,),
            ).fetchall()
        lines: list[dict[str, Any]] = []
        for row in rows:
            product = catalog.by_id.get(row["product_id"])
            if product is None:
                continue
            lines.append(
                {
                    "product_id": product.product_id,
                    "title": product.title,
                    "price": product.price,
                    "quantity": int(row["quantity"]),
                    "option_values": product.option_values,
                    "variant_of": product.variant_of,
                }
            )
        return lines

    def cart_payload(self, session_id: str, catalog: Catalog) -> dict[str, Any]:
        return cart_payload(self.cart_lines(session_id, catalog))

    # ------------------------------------------------------------------ 记忆

    # 启动时按 memory_seed.json 给每个用户播种一次；memory_seed_markers 表防止重启重复播种。
    def seed_memory(self, catalog: Catalog) -> None:
        """启动时把 memory_seed.json 给每个用户播种一次（按 marker 防重复）。"""
        for user_id, entries in catalog.memory_seed.items():
            with self._lock:
                seen = self._conn.execute(
                    "SELECT 1 FROM memory_seed_markers WHERE subject_id = ?", (user_id,)
                ).fetchone()
            if seen:
                continue
            for entry in entries or []:
                self.upsert_fact(
                    user_id,
                    {
                        "key": entry["key"],
                        "value": entry["value"],
                        "category": entry.get("category", "preference"),
                        "updated_at": entry.get("updated_at") or _now(),
                        "source_session_id": entry.get("source_session_id"),
                    },
                )
            with self._lock:
                self._conn.execute(
                    "INSERT OR REPLACE INTO memory_seed_markers (subject_id, seeded_at) VALUES (?, ?)",
                    (user_id, _now()),
                )
                self._conn.commit()

    def get_facts(self, subject_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM memory_facts WHERE subject_id = ? ORDER BY updated_at DESC, key",
                (subject_id,),
            ).fetchall()
        return [
            {
                "key": row["key"],
                "value": row["value"],
                "category": row["category"],
                "updated_at": row["updated_at"],
                "source_session_id": row["source_session_id"],
            }
            for row in rows
        ]

    # 按 (subject_id, key) upsert：同一个 key 再次保存会覆盖值/类别/更新时间/来源会话。
    def upsert_fact(self, subject_id: str, fact: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO memory_facts (subject_id, key, value, category, updated_at, source_session_id)"
                " VALUES (?, ?, ?, ?, ?, ?)"
                " ON CONFLICT(subject_id, key) DO UPDATE SET"
                " value = excluded.value, category = excluded.category,"
                " updated_at = excluded.updated_at, source_session_id = excluded.source_session_id",
                (
                    subject_id,
                    fact["key"],
                    fact["value"],
                    fact.get("category", "preference"),
                    fact.get("updated_at") or _now(),
                    fact.get("source_session_id"),
                ),
            )
            self._conn.commit()

    def delete_fact(self, subject_id: str, key: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM memory_facts WHERE subject_id = ? AND key = ?", (subject_id, key)
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # 清空该用户全部事实 + 清除代次 +1 + 删除种子标记（使下次启动可重新播种）。
    def clear_memory(self, subject_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM memory_facts WHERE subject_id = ?", (subject_id,))
            self._conn.execute(
                "INSERT INTO memory_purges (subject_id, generation) VALUES (?, 1)"
                " ON CONFLICT(subject_id) DO UPDATE SET generation = generation + 1",
                (subject_id,),
            )
            self._conn.execute("DELETE FROM memory_seed_markers WHERE subject_id = ?", (subject_id,))
            self._conn.commit()

    # 读取清除代次：后台记忆提取在开始/结束各读一次，用来发现期间是否被清空。
    def purge_generation(self, subject_id: str) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT generation FROM memory_purges WHERE subject_id = ?", (subject_id,)
            ).fetchone()
        return int(row["generation"]) if row else 0

    # ------------------------------------------------------------------ 商家变更台账

    # 商家变更台账：按 change_id upsert，整个变更对象以 JSON 存在 payload 列。
    def save_change(self, change: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO merchant_changes (change_id, status, payload, created_at, resolved_at)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(change_id) DO UPDATE SET"
                " status = excluded.status, payload = excluded.payload, resolved_at = excluded.resolved_at",
                (
                    change["change_id"],
                    change["status"],
                    json.dumps(change, ensure_ascii=False),
                    change["created_at"],
                    change.get("resolved_at"),
                ),
            )
            self._conn.commit()

    # 按 change_id 取整条变更 JSON。
    def get_change(self, change_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM merchant_changes WHERE change_id = ?", (change_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    # 按状态（可选）列出变更，最新创建在前。
    def list_changes(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status:
                rows = self._conn.execute(
                    "SELECT payload FROM merchant_changes WHERE status = ? ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT payload FROM merchant_changes ORDER BY created_at DESC"
                ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # ------------------------------------------------------------------ 认证

    # 新建账号：INSERT OR IGNORE 遇到重复 user_id 不报错，rowcount=0 表示已存在。
    def create_auth_user(
        self, user_id: str, password_hash: str, salt: str, role: str = "customer"
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO auth_users (user_id, password_hash, salt, role, created_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (user_id, password_hash, salt, role, _now()),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    def get_auth_user(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT user_id, password_hash, salt, role FROM auth_users WHERE user_id = ?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    # 登录令牌只存 SHA-256 摘要：数据库被读走也拿不到可用的明文 token。
    def save_auth_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO auth_tokens (token_hash, user_id, created_at, expires_at)"
                " VALUES (?, ?, ?, ?)",
                (token_hash, user_id, _now(), expires_at),
            )
            self._conn.commit()

    def get_auth_token(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT token_hash, user_id, expires_at FROM auth_tokens WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None

    def delete_auth_token(self, token_hash: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM auth_tokens WHERE token_hash = ?", (token_hash,)
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # 吊销某用户全部登录令牌（「退出所有设备」/ 改密后强制下线）。
    def delete_user_tokens(self, user_id: str) -> int:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM auth_tokens WHERE user_id = ?", (user_id,)
            )
            self._conn.commit()
            return cursor.rowcount

    # ------------------------------------------------------------------ 自定义商品（AI 新增）

    # 新增自定义商品：INSERT OR IGNORE，product_id 冲突返回 False（路由层换下一个编号重试）。
    def create_custom_product(
        self,
        product_id: str,
        payload: dict[str, Any],
        created_by: str,
        image_base64: str | None = None,
        image_type: str | None = None,
    ) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "INSERT OR IGNORE INTO custom_products"
                " (product_id, payload, image_base64, image_type, created_by, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (
                    product_id,
                    json.dumps(payload, ensure_ascii=False),
                    image_base64,
                    image_type,
                    created_by,
                    _now(),
                ),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # 列出全部自定义商品（返回解析后的 payload，不含图片数据）；owner_id 缺省时用 created_by 补齐。
    def list_custom_products(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload, created_by FROM custom_products ORDER BY created_at, product_id"
            ).fetchall()
        return [_with_owner(row) for row in rows]

    # 取商品图（base64 + MIME）；没有图或商品不存在返回 None。
    def get_custom_product_image(self, product_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT image_base64, image_type FROM custom_products WHERE product_id = ?",
                (product_id,),
            ).fetchone()
        if row is None or not row["image_base64"]:
            return None
        return {"image_base64": row["image_base64"], "image_type": row["image_type"] or "image/png"}

    def delete_custom_product(self, product_id: str) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "DELETE FROM custom_products WHERE product_id = ?", (product_id,)
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # ------------------------------------------------------------------ 支付与订单（真实下单）

    def create_payment(self, payment: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO payments (payment_id, user_id, session_id, status, amount, currency,"
                " subtotal, discount, coupon_id, coupon_name, qr_content, items, created_at,"
                " expires_at, paid_at, order_id)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    payment["payment_id"],
                    payment["user_id"],
                    payment["session_id"],
                    payment["status"],
                    payment["amount"],
                    payment.get("currency", "CNY"),
                    payment["subtotal"],
                    payment["discount"],
                    payment.get("coupon_id"),
                    payment.get("coupon_name"),
                    payment["qr_content"],
                    json.dumps(payment["items"], ensure_ascii=False),
                    payment["created_at"],
                    payment["expires_at"],
                    payment.get("paid_at"),
                    payment.get("order_id"),
                ),
            )
            self._conn.commit()

    def get_payment(self, payment_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM payments WHERE payment_id = ?", (payment_id,)
            ).fetchone()
        return _payment_from_row(row) if row is not None else None

    # 库里的订单（真实下单产生的）；按创建时间升序。
    def list_orders(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM orders ORDER BY created_at, order_id"
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # 更新订单 payload（卖家发货后写入 shipments 与整单状态）；订单不存在返回 False。
    def update_order(self, order_id: str, payload: dict[str, Any]) -> bool:
        with self._lock:
            cursor = self._conn.execute(
                "UPDATE orders SET payload = ? WHERE order_id = ?",
                (json.dumps(payload, ensure_ascii=False), order_id),
            )
            self._conn.commit()
            return cursor.rowcount > 0

    # 库存覆盖表：product_id → 最新库存。
    def stock_levels(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute("SELECT product_id, stock FROM stock_levels").fetchall()
        return {row["product_id"]: int(row["stock"]) for row in rows}

    def set_stock_level(self, product_id: str, stock: int) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO stock_levels (product_id, stock) VALUES (?, ?)"
                " ON CONFLICT(product_id) DO UPDATE SET stock = excluded.stock",
                (product_id, int(stock)),
            )
            self._conn.commit()

    # ------------------------------------------------------------------ 用户默认收货地址

    # 取用户的默认收货地址（没有返回 None）。
    def get_user_address(self, user_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT payload FROM user_addresses WHERE user_id = ?", (user_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row is not None else None

    # 保存/覆盖用户的默认收货地址（每个用户一行，upsert）。
    def save_user_address(self, user_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO user_addresses (user_id, payload, updated_at) VALUES (?, ?, ?)"
                " ON CONFLICT(user_id) DO UPDATE SET payload = excluded.payload,"
                " updated_at = excluded.updated_at",
                (user_id, json.dumps(payload, ensure_ascii=False), _now()),
            )
            self._conn.commit()

    # 事务内完成支付确认：校验支付单 → 条件扣库存 → 写订单 → 标记已支付 → 清购物车（失败整体回滚）。
    def complete_checkout(
        self,
        payment_id: str,
        user_id: str,
        order_payload: dict[str, Any],
        deductions: list[tuple[str, int]],
        initial_stocks: dict[str, int],
        paid_at: str,
    ) -> dict[str, Any]:
        with self._lock:
            try:
                # BEGIN IMMEDIATE 立刻拿写锁：同机多进程也不会两个事务同时读到 pending。
                self._conn.execute("BEGIN IMMEDIATE")
                row = self._conn.execute(
                    "SELECT * FROM payments WHERE payment_id = ?", (payment_id,)
                ).fetchone()
                if row is None:
                    raise _RollbackCheckout({"status": "not_found"})
                if row["user_id"] != user_id:
                    raise _RollbackCheckout({"status": "forbidden"})
                if row["status"] == "paid":
                    existing = self._conn.execute(
                        "SELECT payload FROM orders WHERE order_id = ?", (row["order_id"],)
                    ).fetchone()
                    raise _RollbackCheckout(
                        {
                            "status": "already_paid",
                            "order": json.loads(existing["payload"]) if existing else None,
                        }
                    )
                if row["status"] != "pending":
                    raise _RollbackCheckout({"status": "not_pending"})
                if paid_at > row["expires_at"]:
                    raise _RollbackCheckout({"status": "expired"})
                for product_id, quantity in deductions:
                    # 第一次扣某商品时用目录当前库存初始化行；已有行以库里的库存为准（多 worker 共享）。
                    self._conn.execute(
                        "INSERT INTO stock_levels (product_id, stock) VALUES (?, ?)"
                        " ON CONFLICT(product_id) DO NOTHING",
                        (product_id, int(initial_stocks.get(product_id, 0))),
                    )
                    cursor = self._conn.execute(
                        "UPDATE stock_levels SET stock = stock - ?"
                        " WHERE product_id = ? AND stock >= ?",
                        (int(quantity), product_id, int(quantity)),
                    )
                    if cursor.rowcount == 0:
                        current = self._conn.execute(
                            "SELECT stock FROM stock_levels WHERE product_id = ?", (product_id,)
                        ).fetchone()
                        raise _RollbackCheckout(
                            {
                                "status": "out_of_stock",
                                "product_id": product_id,
                                "available": int(current["stock"]) if current else 0,
                            }
                        )
                try:
                    self._conn.execute(
                        "INSERT INTO orders (order_id, user_id, payload, created_at)"
                        " VALUES (?, ?, ?, ?)",
                        (
                            order_payload["order_id"],
                            user_id,
                            json.dumps(order_payload, ensure_ascii=False),
                            paid_at,
                        ),
                    )
                except sqlite3.IntegrityError:
                    raise _RollbackCheckout({"status": "order_id_conflict"}) from None
                self._conn.execute(
                    "UPDATE payments SET status = 'paid', order_id = ?, paid_at = ?"
                    " WHERE payment_id = ? AND status = 'pending'",
                    (order_payload["order_id"], paid_at, payment_id),
                )
                self._conn.execute("DELETE FROM cart_items WHERE session_id = ?", (row["session_id"],))
                self._conn.commit()
                return {"status": "paid", "order": order_payload}
            except _RollbackCheckout as abort:
                self._conn.rollback()
                return abort.result
            except Exception:
                self._conn.rollback()
                raise


# ------------------------------------------------------------------ PostgreSQL 后端

# 可选依赖：只有真的配置了 DATABASE_URL 才需要 psycopg；纯 SQLite 模式不必安装。
try:  # pragma: no cover - 由运行环境决定
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover
    psycopg = None
    dict_row = None


class PostgresStorage:
    """与 Storage 接口一一对应的 PostgreSQL 实现，支持多 worker / 多容器共享状态。

    单连接 + RLock 保证本进程内串行；跨进程的并发正确性交给数据库：
    save_session 的 CAS 与 add_cart 的 ON CONFLICT 累加都在一个事务里由 PG 仲裁。
    """

    backend_name = "postgres"

    # psycopg3 的 execute 不接受一次多语句，所以建表语句拆成逐条执行。
    _SCHEMA = (
        """CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            version INTEGER NOT NULL,
            document TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS session_messages (
            session_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            message TEXT NOT NULL,
            PRIMARY KEY (session_id, seq)
        )""",
        """CREATE TABLE IF NOT EXISTS cart_items (
            session_id TEXT NOT NULL,
            product_id TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            added_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (session_id, product_id)
        )""",
        """CREATE TABLE IF NOT EXISTS memory_facts (
            subject_id TEXT NOT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'preference',
            updated_at TEXT NOT NULL,
            source_session_id TEXT,
            PRIMARY KEY (subject_id, key)
        )""",
        """CREATE TABLE IF NOT EXISTS memory_purges (
            subject_id TEXT PRIMARY KEY,
            generation INTEGER NOT NULL DEFAULT 0
        )""",
        """CREATE TABLE IF NOT EXISTS memory_seed_markers (
            subject_id TEXT PRIMARY KEY,
            seeded_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS merchant_changes (
            change_id TEXT PRIMARY KEY,
            status TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS auth_users (
            user_id TEXT PRIMARY KEY,
            password_hash TEXT NOT NULL,
            salt TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'customer',
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS auth_tokens (
            token_hash TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS custom_products (
            product_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            image_base64 TEXT,
            image_type TEXT,
            created_by TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS payments (
            payment_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            session_id TEXT NOT NULL,
            status TEXT NOT NULL,
            amount DOUBLE PRECISION NOT NULL,
            currency TEXT NOT NULL DEFAULT 'CNY',
            subtotal DOUBLE PRECISION NOT NULL,
            discount DOUBLE PRECISION NOT NULL DEFAULT 0,
            coupon_id TEXT,
            coupon_name TEXT,
            qr_content TEXT NOT NULL,
            items TEXT NOT NULL,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            paid_at TEXT,
            order_id TEXT
        )""",
        """CREATE TABLE IF NOT EXISTS orders (
            order_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS stock_levels (
            product_id TEXT PRIMARY KEY,
            stock INTEGER NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS user_addresses (
            user_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
    )

    def __init__(self, dsn: str) -> None:
        if psycopg is None:
            raise RuntimeError("配置了 DATABASE_URL，但缺少 psycopg[binary] 依赖")
        self.dsn = dsn
        self._lock = threading.RLock()
        # dict_row 让 row["列名"] 的写法与 sqlite3.Row 完全一致，读写逻辑可对齐。
        self._conn = psycopg.connect(dsn, row_factory=dict_row)
        self._create_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        """一个方法 = 一个事务：正常退出 commit，任何异常 rollback 后再抛。"""
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def _create_schema(self) -> None:
        with self._tx() as conn:
            # 多 worker 同时启动会并发执行 CREATE TABLE IF NOT EXISTS，PG 对同一张表
            # 仍有 pg_type 唯一键竞态（duplicate key ... pg_type_typname_nsp_index）；
            # 事务级 advisory lock 让建表串行化，事务提交/回滚后自动释放。
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('campus_trading_schema'))")
            for ddl in self._SCHEMA:
                conn.execute(ddl)

    # ------------------------------------------------------------------ 会话

    def start_session(self, user_id: str, kind: str = "storefront") -> dict[str, Any]:
        # session_id 的生成规则与 SQLite 版一致：24 字节随机数 → 32 字符 URL-safe Base64。
        session_id = secrets.token_urlsafe(24)
        document = {
            "user_id": user_id,
            "state": {"seen_products": {}},
            "pending_app_events": [],
            "kind": kind,
        }
        now = _now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO sessions (session_id, user_id, version, document, created_at, updated_at)"
                " VALUES (%s, %s, 1, %s, %s, %s)",
                (session_id, user_id, json.dumps(document, ensure_ascii=False), now, now),
            )
        return {
            "session_id": session_id,
            "user_id": user_id,
            "state": json.loads(json.dumps(document["state"])),
            "messages": [],
            "pending_app_events": [],
            "kind": kind,
            "version": 1,
            "stored_messages": 0,
            "stored_state": document,
        }

    def load_session(self, session_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM sessions WHERE session_id = %s", (session_id,)
            ).fetchone()
            if row is None:
                return None
            rows = conn.execute(
                "SELECT message FROM session_messages WHERE session_id = %s ORDER BY seq",
                (session_id,),
            ).fetchall()
        document = json.loads(row["document"])
        messages = [json.loads(item["message"]) for item in rows]
        # 深拷贝状态，避免上层改动 record["state"] 影响 stored_state 的变化判断。
        state = json.loads(json.dumps(document.get("state") or {"seen_products": {}}))
        pending = list(document.get("pending_app_events") or [])
        return {
            "session_id": session_id,
            "user_id": document["user_id"],
            "state": state,
            "messages": messages,
            "pending_app_events": pending,
            "kind": document.get("kind", "storefront"),
            "version": int(row["version"]),
            "stored_messages": len(messages),
            "stored_state": document,
        }

    def save_session(self, record: dict[str, Any]) -> None:
        """只写变化过的文档/新消息；CAS 更新由 PG 事务保证跨 worker 原子。"""
        document = {
            "user_id": record["user_id"],
            "state": record["state"],
            "pending_app_events": list(record.get("pending_app_events") or []),
            "kind": record.get("kind", "storefront"),
        }
        grew = len(record["messages"]) > record["stored_messages"]
        if document == record["stored_state"] and not grew:
            return
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE sessions SET version = version + 1, document = %s, updated_at = %s"
                " WHERE session_id = %s AND version = %s",
                (
                    json.dumps(document, ensure_ascii=False),
                    _now(),
                    record["session_id"],
                    record["version"],
                ),
            )
            if cursor.rowcount == 0:
                # 抛异常会被 _tx rollback，不会留下半写状态。
                raise SessionConflictError(record["session_id"])
            if grew:
                for offset, message in enumerate(record["messages"][record["stored_messages"] :]):
                    conn.execute(
                        "INSERT INTO session_messages (session_id, seq, message)"
                        " VALUES (%s, %s, %s)"
                        " ON CONFLICT (session_id, seq) DO UPDATE SET message = EXCLUDED.message",
                        (
                            record["session_id"],
                            record["stored_messages"] + offset,
                            json.dumps(message, ensure_ascii=False),
                        ),
                    )
        record["version"] += 1
        record["stored_state"] = json.loads(json.dumps(document, ensure_ascii=False))
        record["stored_messages"] = len(record["messages"])

    def delete_session(self, session_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM sessions WHERE session_id = %s", (session_id,))
            conn.execute("DELETE FROM session_messages WHERE session_id = %s", (session_id,))
            conn.execute("DELETE FROM cart_items WHERE session_id = %s", (session_id,))

    def session_exists(self, session_id: str) -> bool:
        with self._tx() as conn:
            return (
                conn.execute("SELECT 1 FROM sessions WHERE session_id = %s", (session_id,)).fetchone()
                is not None
            )

    # ------------------------------------------------------------------ 购物车

    def add_cart(self, session_id: str, product_id: str, quantity: int) -> None:
        now = _now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO cart_items (session_id, product_id, quantity, added_at, updated_at)"
                " VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (session_id, product_id) DO UPDATE SET"
                " quantity = cart_items.quantity + EXCLUDED.quantity,"
                " updated_at = EXCLUDED.updated_at",
                (session_id, product_id, quantity, now, now),
            )

    def set_cart_quantity(self, session_id: str, product_id: str, quantity: int) -> None:
        with self._tx() as conn:
            if quantity <= 0:
                conn.execute(
                    "DELETE FROM cart_items WHERE session_id = %s AND product_id = %s",
                    (session_id, product_id),
                )
            else:
                conn.execute(
                    "UPDATE cart_items SET quantity = %s, updated_at = %s"
                    " WHERE session_id = %s AND product_id = %s",
                    (quantity, _now(), session_id, product_id),
                )

    def remove_cart(self, session_id: str, product_id: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "DELETE FROM cart_items WHERE session_id = %s AND product_id = %s",
                (session_id, product_id),
            )

    def clear_cart(self, session_id: str) -> None:
        with self._tx() as conn:
            conn.execute("DELETE FROM cart_items WHERE session_id = %s", (session_id,))

    def cart_lines(self, session_id: str, catalog: Catalog) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT product_id, quantity FROM cart_items WHERE session_id = %s"
                " ORDER BY added_at, product_id",
                (session_id,),
            ).fetchall()
        lines: list[dict[str, Any]] = []
        for row in rows:
            product = catalog.by_id.get(row["product_id"])
            if product is None:
                continue
            lines.append(
                {
                    "product_id": product.product_id,
                    "title": product.title,
                    "price": product.price,
                    "quantity": int(row["quantity"]),
                    "option_values": product.option_values,
                    "variant_of": product.variant_of,
                }
            )
        return lines

    def cart_payload(self, session_id: str, catalog: Catalog) -> dict[str, Any]:
        return cart_payload(self.cart_lines(session_id, catalog))

    # ------------------------------------------------------------------ 记忆

    def seed_memory(self, catalog: Catalog) -> None:
        for user_id, entries in catalog.memory_seed.items():
            with self._tx() as conn:
                seen = conn.execute(
                    "SELECT 1 FROM memory_seed_markers WHERE subject_id = %s", (user_id,)
                ).fetchone()
            if seen:
                continue
            for entry in entries or []:
                self.upsert_fact(
                    user_id,
                    {
                        "key": entry["key"],
                        "value": entry["value"],
                        "category": entry.get("category", "preference"),
                        "updated_at": entry.get("updated_at") or _now(),
                        "source_session_id": entry.get("source_session_id"),
                    },
                )
            with self._tx() as conn:
                conn.execute(
                    "INSERT INTO memory_seed_markers (subject_id, seeded_at) VALUES (%s, %s)"
                    " ON CONFLICT (subject_id) DO UPDATE SET seeded_at = EXCLUDED.seeded_at",
                    (user_id, _now()),
                )

    def get_facts(self, subject_id: str) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT * FROM memory_facts WHERE subject_id = %s ORDER BY updated_at DESC, key",
                (subject_id,),
            ).fetchall()
        return [
            {
                "key": row["key"],
                "value": row["value"],
                "category": row["category"],
                "updated_at": row["updated_at"],
                "source_session_id": row["source_session_id"],
            }
            for row in rows
        ]

    def upsert_fact(self, subject_id: str, fact: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO memory_facts (subject_id, key, value, category, updated_at, source_session_id)"
                " VALUES (%s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (subject_id, key) DO UPDATE SET"
                " value = EXCLUDED.value, category = EXCLUDED.category,"
                " updated_at = EXCLUDED.updated_at, source_session_id = EXCLUDED.source_session_id",
                (
                    subject_id,
                    fact["key"],
                    fact["value"],
                    fact.get("category", "preference"),
                    fact.get("updated_at") or _now(),
                    fact.get("source_session_id"),
                ),
            )

    def delete_fact(self, subject_id: str, key: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM memory_facts WHERE subject_id = %s AND key = %s",
                (subject_id, key),
            )
            return cursor.rowcount > 0

    def clear_memory(self, subject_id: str) -> None:
        # 三件事在一个事务里：清空事实 → 清除代次 +1 → 删种子标记，避免后台提取看到中间态。
        with self._tx() as conn:
            conn.execute("DELETE FROM memory_facts WHERE subject_id = %s", (subject_id,))
            conn.execute(
                "INSERT INTO memory_purges (subject_id, generation) VALUES (%s, 1)"
                " ON CONFLICT (subject_id) DO UPDATE SET generation = memory_purges.generation + 1",
                (subject_id,),
            )
            conn.execute("DELETE FROM memory_seed_markers WHERE subject_id = %s", (subject_id,))

    def purge_generation(self, subject_id: str) -> int:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT generation FROM memory_purges WHERE subject_id = %s", (subject_id,)
            ).fetchone()
        return int(row["generation"]) if row else 0

    # ------------------------------------------------------------------ 商家变更台账

    def save_change(self, change: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO merchant_changes (change_id, status, payload, created_at, resolved_at)"
                " VALUES (%s, %s, %s, %s, %s)"
                " ON CONFLICT (change_id) DO UPDATE SET"
                " status = EXCLUDED.status, payload = EXCLUDED.payload,"
                " resolved_at = EXCLUDED.resolved_at",
                (
                    change["change_id"],
                    change["status"],
                    json.dumps(change, ensure_ascii=False),
                    change["created_at"],
                    change.get("resolved_at"),
                ),
            )

    def get_change(self, change_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT payload FROM merchant_changes WHERE change_id = %s", (change_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row else None

    def list_changes(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._tx() as conn:
            if status:
                rows = conn.execute(
                    "SELECT payload FROM merchant_changes WHERE status = %s ORDER BY created_at DESC",
                    (status,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT payload FROM merchant_changes ORDER BY created_at DESC"
                ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # ------------------------------------------------------------------ 认证

    def create_auth_user(
        self, user_id: str, password_hash: str, salt: str, role: str = "customer"
    ) -> bool:
        with self._tx() as conn:
            # ON CONFLICT DO NOTHING：并发注册同一用户名时只有一个成功，其余 rowcount=0。
            cursor = conn.execute(
                "INSERT INTO auth_users (user_id, password_hash, salt, role, created_at)"
                " VALUES (%s, %s, %s, %s, %s) ON CONFLICT (user_id) DO NOTHING",
                (user_id, password_hash, salt, role, _now()),
            )
            return cursor.rowcount > 0

    def get_auth_user(self, user_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT user_id, password_hash, salt, role FROM auth_users WHERE user_id = %s",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def save_auth_token(self, token_hash: str, user_id: str, expires_at: str) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO auth_tokens (token_hash, user_id, created_at, expires_at)"
                " VALUES (%s, %s, %s, %s)"
                " ON CONFLICT (token_hash) DO UPDATE SET"
                " user_id = EXCLUDED.user_id, expires_at = EXCLUDED.expires_at",
                (token_hash, user_id, _now(), expires_at),
            )

    def get_auth_token(self, token_hash: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT token_hash, user_id, expires_at FROM auth_tokens WHERE token_hash = %s",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None

    def delete_auth_token(self, token_hash: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM auth_tokens WHERE token_hash = %s", (token_hash,)
            )
            return cursor.rowcount > 0

    # 吊销某用户全部登录令牌（「退出所有设备」/ 改密后强制下线）。
    def delete_user_tokens(self, user_id: str) -> int:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM auth_tokens WHERE user_id = %s", (user_id,)
            )
            return cursor.rowcount
    # ------------------------------------------------------------------ 自定义商品（AI 新增）

    def create_custom_product(
        self,
        product_id: str,
        payload: dict[str, Any],
        created_by: str,
        image_base64: str | None = None,
        image_type: str | None = None,
    ) -> bool:
        with self._tx() as conn:
            # ON CONFLICT DO NOTHING：两个 worker 同时抢同一个编号时只有一个成功。
            cursor = conn.execute(
                "INSERT INTO custom_products"
                " (product_id, payload, image_base64, image_type, created_by, created_at)"
                " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (product_id) DO NOTHING",
                (
                    product_id,
                    json.dumps(payload, ensure_ascii=False),
                    image_base64,
                    image_type,
                    created_by,
                    _now(),
                ),
            )
            return cursor.rowcount > 0

    def list_custom_products(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT payload, created_by FROM custom_products ORDER BY created_at, product_id"
            ).fetchall()
        return [_with_owner(row) for row in rows]

    def get_custom_product_image(self, product_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT image_base64, image_type FROM custom_products WHERE product_id = %s",
                (product_id,),
            ).fetchone()
        if row is None or not row["image_base64"]:
            return None
        return {"image_base64": row["image_base64"], "image_type": row["image_type"] or "image/png"}

    def delete_custom_product(self, product_id: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM custom_products WHERE product_id = %s", (product_id,)
            )
            return cursor.rowcount > 0
    # ------------------------------------------------------------------ 支付与订单（真实下单）

    def create_payment(self, payment: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO payments (payment_id, user_id, session_id, status, amount, currency,"
                " subtotal, discount, coupon_id, coupon_name, qr_content, items, created_at,"
                " expires_at, paid_at, order_id)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    payment["payment_id"],
                    payment["user_id"],
                    payment["session_id"],
                    payment["status"],
                    payment["amount"],
                    payment.get("currency", "CNY"),
                    payment["subtotal"],
                    payment["discount"],
                    payment.get("coupon_id"),
                    payment.get("coupon_name"),
                    payment["qr_content"],
                    json.dumps(payment["items"], ensure_ascii=False),
                    payment["created_at"],
                    payment["expires_at"],
                    payment.get("paid_at"),
                    payment.get("order_id"),
                ),
            )

    def get_payment(self, payment_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT * FROM payments WHERE payment_id = %s", (payment_id,)
            ).fetchone()
        return _payment_from_row(row) if row is not None else None

    def list_orders(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT payload FROM orders ORDER BY created_at, order_id"
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    # 更新订单 payload（卖家发货后写入 shipments 与整单状态）；订单不存在返回 False。
    def update_order(self, order_id: str, payload: dict[str, Any]) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE orders SET payload = %s WHERE order_id = %s",
                (json.dumps(payload, ensure_ascii=False), order_id),
            )
            return cursor.rowcount > 0

    def stock_levels(self) -> dict[str, int]:
        with self._tx() as conn:
            rows = conn.execute("SELECT product_id, stock FROM stock_levels").fetchall()
        return {row["product_id"]: int(row["stock"]) for row in rows}

    def set_stock_level(self, product_id: str, stock: int) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO stock_levels (product_id, stock) VALUES (%s, %s)"
                " ON CONFLICT (product_id) DO UPDATE SET stock = EXCLUDED.stock",
                (product_id, int(stock)),
            )

    # 事务内完成支付确认：FOR UPDATE 锁支付单行 → 条件扣库存 → 写订单 → 标记已支付 → 清购物车。
    # ------------------------------------------------------------------ 用户默认收货地址

    def get_user_address(self, user_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT payload FROM user_addresses WHERE user_id = %s", (user_id,)
            ).fetchone()
        return json.loads(row["payload"]) if row is not None else None

    def save_user_address(self, user_id: str, payload: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO user_addresses (user_id, payload, updated_at) VALUES (%s, %s, %s)"
                " ON CONFLICT (user_id) DO UPDATE SET payload = EXCLUDED.payload,"
                " updated_at = EXCLUDED.updated_at",
                (user_id, json.dumps(payload, ensure_ascii=False), _now()),
            )

    # 两个 worker 同时 confirm 同一支付单时，第二个等第一个提交后读到 paid，直接返回已成交的订单（幂等）。
    def complete_checkout(
        self,
        payment_id: str,
        user_id: str,
        order_payload: dict[str, Any],
        deductions: list[tuple[str, int]],
        initial_stocks: dict[str, int],
        paid_at: str,
    ) -> dict[str, Any]:
        try:
            with self._tx() as conn:
                row = conn.execute(
                    "SELECT * FROM payments WHERE payment_id = %s FOR UPDATE", (payment_id,)
                ).fetchone()
                if row is None:
                    raise _RollbackCheckout({"status": "not_found"})
                if row["user_id"] != user_id:
                    raise _RollbackCheckout({"status": "forbidden"})
                if row["status"] == "paid":
                    existing = conn.execute(
                        "SELECT payload FROM orders WHERE order_id = %s", (row["order_id"],)
                    ).fetchone()
                    raise _RollbackCheckout(
                        {
                            "status": "already_paid",
                            "order": json.loads(existing["payload"]) if existing else None,
                        }
                    )
                if row["status"] != "pending":
                    raise _RollbackCheckout({"status": "not_pending"})
                if paid_at > row["expires_at"]:
                    raise _RollbackCheckout({"status": "expired"})
                for product_id, quantity in deductions:
                    conn.execute(
                        "INSERT INTO stock_levels (product_id, stock) VALUES (%s, %s)"
                        " ON CONFLICT (product_id) DO NOTHING",
                        (product_id, int(initial_stocks.get(product_id, 0))),
                    )
                    cursor = conn.execute(
                        "UPDATE stock_levels SET stock = stock - %s"
                        " WHERE product_id = %s AND stock >= %s",
                        (int(quantity), product_id, int(quantity)),
                    )
                    if cursor.rowcount == 0:
                        current = conn.execute(
                            "SELECT stock FROM stock_levels WHERE product_id = %s", (product_id,)
                        ).fetchone()
                        raise _RollbackCheckout(
                            {
                                "status": "out_of_stock",
                                "product_id": product_id,
                                "available": int(current["stock"]) if current else 0,
                            }
                        )
                # SAVEPOINT：主键冲突只回滚这一条插入，外层事务还能正常回滚扣减的库存。
                try:
                    with conn.transaction():
                        conn.execute(
                            "INSERT INTO orders (order_id, user_id, payload, created_at)"
                            " VALUES (%s, %s, %s, %s)",
                            (
                                order_payload["order_id"],
                                user_id,
                                json.dumps(order_payload, ensure_ascii=False),
                                paid_at,
                            ),
                        )
                except Exception as exc:  # psycopg.errors.UniqueViolation
                    if "unique" in type(exc).__name__.lower() or "Duplicate" in type(exc).__name__:
                        raise _RollbackCheckout({"status": "order_id_conflict"}) from None
                    raise
                conn.execute(
                    "UPDATE payments SET status = 'paid', order_id = %s, paid_at = %s"
                    " WHERE payment_id = %s AND status = 'pending'",
                    (order_payload["order_id"], paid_at, payment_id),
                )
                conn.execute("DELETE FROM cart_items WHERE session_id = %s", (row["session_id"],))
                return {"status": "paid", "order": order_payload}
        except _RollbackCheckout as abort:
            return abort.result


def make_storage() -> Storage | PostgresStorage:
    """按 DATABASE_URL 选后端：容器里走 PostgreSQL，本地无服务时回退 SQLite。"""
    dsn = config.database_url()
    if dsn:
        return PostgresStorage(dsn)
    return Storage(config.DB_PATH)
