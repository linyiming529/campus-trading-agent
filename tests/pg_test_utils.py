"""PostgreSQL 测试辅助：为单元测试创建独立 schema（建表 + 写入内置种子数据），用完 DROP。

项目只使用 PostgreSQL（不再有 SQLite :memory:）；每个测试用独立 schema 隔离，
不会污染主库（campus）里的演示数据与用户真实数据。
"""

from __future__ import annotations

import secrets
from typing import Any

from psycopg.conninfo import make_conninfo

import psycopg

from app import config
from app.catalog import Catalog
from app.seed_data import SEED_DATA
from app.storage import Storage


def _base_dsn() -> str:
    dsn = config.database_url()
    if not dsn:
        raise RuntimeError(
            "测试需要 PostgreSQL：请设置 DATABASE_URL（在 app 容器里运行："
            "docker compose exec app python -m unittest discover -s tests）"
        )
    return dsn


# 创建独立 schema 的 PostgreSQL 状态层：建表并写入内置演示数据（商品/券/订单/政策/种子记忆等）。
def new_isolated_storage() -> tuple[Storage, str]:
    schema = "t_" + secrets.token_hex(6)
    base = _base_dsn()
    with psycopg.connect(base, autocommit=True) as conn:
        conn.execute(f'CREATE SCHEMA "{schema}"')
    dsn = make_conninfo(base, options=f"-c search_path={schema}")
    storage = Storage(dsn)
    storage.seed_catalog(SEED_DATA)
    return storage, schema


# 关闭存储层并删除整个测试 schema（CASCADE 清掉里面的全部表）。
def drop_isolated_storage(storage: Storage, schema: str) -> None:
    try:
        storage.close()
    finally:
        with psycopg.connect(_base_dsn(), autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


# 一步创建隔离的 Storage + Catalog（Catalog 从该 schema 的 PostgreSQL 读取种子数据）。
def new_isolated_catalog() -> tuple[Storage, Catalog, str]:
    storage, schema = new_isolated_storage()
    return storage, Catalog(storage), schema
