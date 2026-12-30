"""状态持久化（PostgreSQL 唯一数据源）：会话、购物车、记忆、变更台账、账号、商品、券、订单、支付、库存、地址、
政策、用户画像、种子记忆与经营数据。

中文导读（状态层）：
- 项目只使用 PostgreSQL：没有 SQLite 回退，也不再读写 app/data/*.json。所有表都在本文件 _SCHEMA 里定义；
  启动时 main.py 先调 seed_catalog(SEED_DATA) 幂等写入内置演示数据（ON CONFLICT DO NOTHING），
  Catalog 再从本层把商品/券/订单/政策/用户/种子记忆/指标/活动读进内存。
- 表：sessions、session_messages、cart_items、memory_facts、memory_purges、memory_seed_markers、
  merchant_changes、auth_users、auth_tokens、products（内置 + AI 新增商品：payload + 可选图片）、
  coupons、orders、payments、stock_levels（库存覆盖权威值）、user_addresses、
  policies、user_profiles、memory_seed、merchant_metrics、merchant_campaigns。
- 并发要点：save_session 用 UPDATE ... WHERE version=... 做 CAS（版本不符抛 SessionConflictError → 409）；
  add_cart 用 ON CONFLICT DO UPDATE 原子累加；complete_checkout 在一个事务里 FOR UPDATE 锁支付单 +
  条件扣库存（stock >= qty）+ 写订单 + 清购物车；其它方法也是一个方法一个事务，异常自动 rollback。
- 本进程：一个连接 + RLock 串行；跨进程（2 个 uvicorn worker）：由 PostgreSQL 的事务与行锁仲裁。
"""

from __future__ import annotations

import json
import secrets
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row

from . import config
from .catalog import Catalog
from .models import cart_payload


class SessionConflictError(RuntimeError):
    """版本号不匹配：另一个请求先写了同一个会话。"""


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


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


class Storage:
    """PostgreSQL 状态层（项目唯一数据源）：支持多 worker / 多容器共享状态。

    单连接 + RLock 保证本进程内串行；跨进程的并发正确性交给数据库：
    save_session 的 CAS、add_cart 的 ON CONFLICT 累加、complete_checkout 的
    FOR UPDATE 行锁与条件扣库存都在一个事务里由 PostgreSQL 仲裁。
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
        """CREATE TABLE IF NOT EXISTS products (
            product_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            image_base64 TEXT,
            image_type TEXT,
            owner_id TEXT NOT NULL,
            created_by TEXT NOT NULL,
            is_builtin BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS coupons (
            coupon_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS policies (
            policy_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS user_profiles (
            user_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS memory_seed (
            subject_id TEXT PRIMARY KEY,
            entries TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS merchant_metrics (
            date TEXT PRIMARY KEY,
            payload TEXT NOT NULL
        )""",
        """CREATE TABLE IF NOT EXISTS merchant_campaigns (
            campaign_id TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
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
        self.dsn = dsn
        self._lock = threading.RLock()
        # dict_row 让 row["列名"] 的写法与 sqlite 行对象一致，读写逻辑直观。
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
            # 旧版 AI 新增商品表 custom_products 一次性并入统一 products 表（is_builtin=FALSE），
            # 保留已有 AI 商品；迁移完即删除旧表，之后只有 products 一张商品表。
            conn.execute(
                """
                DO $$
                BEGIN
                    IF to_regclass('custom_products') IS NOT NULL THEN
                        INSERT INTO products (product_id, payload, image_base64, image_type,
                                              owner_id, created_by, is_builtin, created_at, updated_at)
                        SELECT product_id, payload, image_base64, image_type,
                               COALESCE(payload::json->>'owner_id', created_by),
                               created_by, FALSE, created_at, created_at
                        FROM custom_products
                        ON CONFLICT (product_id) DO NOTHING;
                        DROP TABLE custom_products;
                    END IF;
                END $$;
                """
            )

    # ------------------------------------------------------------------ 会话

    def start_session(self, user_id: str, kind: str = "storefront") -> dict[str, Any]:
        # session_id：24 字节随机数 → 32 字符 URL-safe Base64。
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
    # ------------------------------------------------------------------ 商品（内置 + AI 新增）、券与目录数据

    # 全部商品（内置 21 件 + AI 新增）：返回 payload 列表；_builtin 标记是否内置，owner_id 缺省用列兜底。
    def list_products(self, *, builtin: bool | None = None) -> list[dict[str, Any]]:
        sql = "SELECT payload, owner_id, is_builtin FROM products"
        if builtin is True:
            sql += " WHERE is_builtin"
        elif builtin is False:
            sql += " WHERE NOT is_builtin"
        sql += " ORDER BY created_at, product_id"
        with self._tx() as conn:
            rows = conn.execute(sql).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            payload = json.loads(row["payload"])
            payload.setdefault("owner_id", row["owner_id"])
            payload["_builtin"] = bool(row["is_builtin"])
            result.append(payload)
        return result

    # 兼容旧接口：AI 新增商品（非内置，不含 _builtin 标记）。
    def list_custom_products(self) -> list[dict[str, Any]]:
        rows = self.list_products(builtin=False)
        for row in rows:
            row.pop("_builtin", None)
        return rows

    # AI 新增商品：INSERT ... ON CONFLICT DO NOTHING，两个 worker 抢同一编号时只有一个成功。
    def create_custom_product(
        self,
        product_id: str,
        payload: dict[str, Any],
        created_by: str,
        image_base64: str | None = None,
        image_type: str | None = None,
    ) -> bool:
        now = _now()
        with self._tx() as conn:
            cursor = conn.execute(
                "INSERT INTO products (product_id, payload, image_base64, image_type,"
                " owner_id, created_by, is_builtin, created_at, updated_at)"
                " VALUES (%s, %s, %s, %s, %s, %s, FALSE, %s, %s)"
                " ON CONFLICT (product_id) DO NOTHING",
                (
                    product_id,
                    json.dumps(payload, ensure_ascii=False),
                    image_base64,
                    image_type,
                    payload.get("owner_id") or created_by,
                    created_by,
                    now,
                    now,
                ),
            )
            return cursor.rowcount > 0

    # 商家改价 / 改文案后把商品 payload 写回 PostgreSQL（多 worker 下一次 reload 可见）。
    def save_product(self, product_id: str, payload: dict[str, Any]) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "UPDATE products SET payload = %s, owner_id = COALESCE(%s, owner_id), updated_at = %s"
                " WHERE product_id = %s",
                (
                    json.dumps(payload, ensure_ascii=False),
                    payload.get("owner_id"),
                    _now(),
                    product_id,
                ),
            )
            return cursor.rowcount > 0

    def get_custom_product_image(self, product_id: str) -> dict[str, Any] | None:
        with self._tx() as conn:
            row = conn.execute(
                "SELECT image_base64, image_type FROM products WHERE product_id = %s",
                (product_id,),
            ).fetchone()
        if row is None or not row["image_base64"]:
            return None
        return {"image_base64": row["image_base64"], "image_type": row["image_type"] or "image/png"}

    # 只允许删除非内置商品（AI 新增）；内置商品是种子数据，不提供删除。
    def delete_custom_product(self, product_id: str) -> bool:
        with self._tx() as conn:
            cursor = conn.execute(
                "DELETE FROM products WHERE product_id = %s AND NOT is_builtin", (product_id,)
            )
            return cursor.rowcount > 0

    # 优惠券：内置 5 张与商家新建（stage_promotion 批准后）都落在 coupons 表。
    def list_coupons(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT payload FROM coupons ORDER BY created_at, coupon_id"
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def save_coupon(self, coupon: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO coupons (coupon_id, payload, created_at) VALUES (%s, %s, %s)"
                " ON CONFLICT (coupon_id) DO UPDATE SET payload = EXCLUDED.payload",
                (coupon["coupon_id"], json.dumps(coupon, ensure_ascii=False), _now()),
            )

    # 政策、用户画像、种子记忆、经营日指标与活动：全部从 PostgreSQL 读，供 Catalog 装进内存。
    def list_policies(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT payload FROM policies ORDER BY policy_id").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_user_profiles(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT payload FROM user_profiles ORDER BY user_id").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_memory_seed(self) -> dict[str, list[dict[str, Any]]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT subject_id, entries FROM memory_seed").fetchall()
        return {row["subject_id"]: json.loads(row["entries"]) for row in rows}

    def list_merchant_metrics(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute("SELECT payload FROM merchant_metrics ORDER BY date").fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def list_merchant_campaigns(self) -> list[dict[str, Any]]:
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT payload FROM merchant_campaigns ORDER BY created_at, campaign_id"
            ).fetchall()
        return [json.loads(row["payload"]) for row in rows]

    def save_campaign(self, campaign: dict[str, Any]) -> None:
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO merchant_campaigns (campaign_id, payload, created_at)"
                " VALUES (%s, %s, %s)"
                " ON CONFLICT (campaign_id) DO UPDATE SET payload = EXCLUDED.payload",
                (campaign["campaign_id"], json.dumps(campaign, ensure_ascii=False), _now()),
            )

    # 写入内置演示数据（幂等）：products / coupons / orders / policies / user_profiles /
    # memory_seed / merchant_metrics / merchant_campaigns，全部 ON CONFLICT DO NOTHING。
    # 已有数据（用户真实订单、AI 新增商品、商家改过的商品/新券/新活动）不会被覆盖。
    def seed_catalog(self, seed: dict[str, Any]) -> None:
        now = _now()
        with self._tx() as conn:
            # 两个 worker 同时启动时串行 seed（advisory lock 随事务结束释放）。
            conn.execute("SELECT pg_advisory_xact_lock(hashtext('campus_trading_seed'))")
            for product in seed.get("products", []):
                conn.execute(
                    "INSERT INTO products (product_id, payload, image_base64, image_type,"
                    " owner_id, created_by, is_builtin, created_at, updated_at)"
                    " VALUES (%s, %s, NULL, NULL, %s, %s, TRUE, %s, %s)"
                    " ON CONFLICT (product_id) DO NOTHING",
                    (
                        product["product_id"],
                        json.dumps(product, ensure_ascii=False),
                        product.get("owner_id") or "demo-user",
                        "seed",
                        now,
                        now,
                    ),
                )
            for coupon in seed.get("coupons", []):
                conn.execute(
                    "INSERT INTO coupons (coupon_id, payload, created_at) VALUES (%s, %s, %s)"
                    " ON CONFLICT (coupon_id) DO NOTHING",
                    (coupon["coupon_id"], json.dumps(coupon, ensure_ascii=False), now),
                )
            for order in seed.get("orders", []):
                created = f"{order.get('placed_at', '2026-01-01')}T00:00:00+00:00"
                conn.execute(
                    "INSERT INTO orders (order_id, user_id, payload, created_at)"
                    " VALUES (%s, %s, %s, %s) ON CONFLICT (order_id) DO NOTHING",
                    (
                        order["order_id"],
                        order["user_id"],
                        json.dumps(order, ensure_ascii=False),
                        created,
                    ),
                )
            for policy in seed.get("policies", []):
                conn.execute(
                    "INSERT INTO policies (policy_id, payload) VALUES (%s, %s)"
                    " ON CONFLICT (policy_id) DO NOTHING",
                    (policy["policy_id"], json.dumps(policy, ensure_ascii=False)),
                )
            for profile in seed.get("users", []):
                conn.execute(
                    "INSERT INTO user_profiles (user_id, payload) VALUES (%s, %s)"
                    " ON CONFLICT (user_id) DO NOTHING",
                    (profile["user_id"], json.dumps(profile, ensure_ascii=False)),
                )
            for subject_id, entries in (seed.get("memory_seed") or {}).items():
                conn.execute(
                    "INSERT INTO memory_seed (subject_id, entries) VALUES (%s, %s)"
                    " ON CONFLICT (subject_id) DO NOTHING",
                    (subject_id, json.dumps(entries, ensure_ascii=False)),
                )
            for metric in seed.get("metrics", []):
                conn.execute(
                    "INSERT INTO merchant_metrics (date, payload) VALUES (%s, %s)"
                    " ON CONFLICT (date) DO NOTHING",
                    (metric["date"], json.dumps(metric, ensure_ascii=False)),
                )
            for campaign in seed.get("campaigns", []):
                conn.execute(
                    "INSERT INTO merchant_campaigns (campaign_id, payload, created_at)"
                    " VALUES (%s, %s, %s) ON CONFLICT (campaign_id) DO NOTHING",
                    (campaign["campaign_id"], json.dumps(campaign, ensure_ascii=False), now),
                )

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




# 兼容旧名字：项目曾同时有 SQLite 与 PostgreSQL 两个后端（PostgresStorage），现在只剩 PostgreSQL。
PostgresStorage = Storage


def make_storage() -> Storage:
    """构造唯一的 PostgreSQL 状态层；必须配置 DATABASE_URL（已移除 SQLite 回退与 JSON 数据文件）。"""
    dsn = config.database_url()
    if not dsn:
        raise RuntimeError(
            "必须配置 DATABASE_URL 连接 PostgreSQL（例如 docker compose 注入的 "
            "postgresql://campus:campus@postgres:5432/campus）；项目已移除 SQLite 回退。"
        )
    return Storage(dsn)
