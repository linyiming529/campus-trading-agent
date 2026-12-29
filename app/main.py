"""FastAPI 入口：C 端购物助手 + 商家端运营助手，两份页面共用一套后端与目录数据。

启动：
    uvicorn app.main:app --app-dir campus-trading-agent --port 8010
"""

# 中文导读（FastAPI 路由装配）：
# - 启动时模块顶层执行一次：加载目录 Catalog → 按 DATABASE_URL 选 PostgreSQL/SQLite 状态层 → 播种种子记忆与
#   演示账号（demo-user / demo-user-2）→ 构建商家服务与模型客户端；按 REDIS_URL 选 Redis 分布式回合锁/内存锁。
# - 路由分四块：页面（/、/orders、/merchant）、认证（/api/auth/register|login|me|logout）、
#   C 端 API（/api/session、/api/chat、/api/cart/*、/api/checkout/*、/api/products、/api/orders、/api/me/orders、/api/memory）、
#   —— 下单走「微信扫码」两步：/api/checkout/pay 生成支付单与二维码，/api/checkout/confirm 确认后真实扣库存、写订单、清购物车；
#   商家 API（/api/merchant/*）。
# - 身份与会话：Authorization: Bearer 令牌决定 user_id；X-Session-Id 只定位会话，且必须属于当前登录用户（否则 403）。
#   商家端与 C 端共用同一套登录账号（一个账号既是买家也是卖家）：会话用 kind 区分 storefront / merchant，
#   商家会话的 user_id 就是登录用户本人，因此两端的记忆、订单等数据按同一个 user_id 天然相通。
# - 聊天请求的核心流程：校验登录与会话归属 → 抢会话回合锁（409 冲突）→ 拼动态提示 → stream_turn 产出 SSE → 释放锁。

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import Cookie, Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from . import auth, checkout, config, memory, product_draft
from .agent import (
    merchant_first_tool,
    shopping_first_tool,
    stream_turn,
)
from .catalog import Catalog
from .coupons import build_coupon_plan
from .events import error_event, to_sse
from .gates import (
    add_to_cart,
    current_cart,
    remember_products,
    remove_from_cart,
    update_cart_item,
)
from .merchant import ChangeError, MerchantExecutor, MerchantService, merchant_tools
from .models import Product, cart_payload
from .rate_limit import RateLimiter
from .prompts import (
    merchant_system_prompt,
    shopping_system_prompt,
    skill_names,
)
from .storage import SessionConflictError, make_storage
from .tools import ShoppingExecutor, shopping_tools
from .turn_lock import make_turn_lock

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 全局装配（模块导入时执行一次）

# 全局装配（只执行一次）：目录读内存、状态层建表/播种、商家服务、模型客户端、回合锁。
catalog = Catalog(config.DATA_DIR)
# 状态层：有 DATABASE_URL 用 PostgreSQL（跨 worker），否则回退 SQLite；接口完全一致。
storage = make_storage()
# 把 memory_seed.json 里的种子事实按用户播种一次（marker 表防重复）。
storage.seed_memory(catalog)
# 预置演示账号：user_id 与 users.json / orders.json 对齐，登录后立刻能看到画像与自己的订单。
# 密码只在首次创建时哈希入库（scrypt 较慢，重复启动不再重算）。
DEMO_ACCOUNTS = (("demo-user", "priya123"), ("demo-user-2", "sam123"))
for _user_id, _password in DEMO_ACCOUNTS:
    auth.seed_account(storage, _user_id, _password)
# 预置演示账号的默认收货地址（只在没有时写入，不覆盖用户自己改过的地址）。
DEMO_ADDRESSES = {
    "demo-user": {
        "receiver_name": "Priya",
        "receiver_phone": "13800138001",
        "campus": "主校区",
        "building": "松园 8 号楼",
        "room": "302",
    },
    "demo-user-2": {
        "receiver_name": "Sam",
        "receiver_phone": "13800138002",
        "campus": "主校区",
        "building": "荷园 5 号楼",
        "room": "216",
    },
}
for _user_id, _address in DEMO_ADDRESSES.items():
    if storage.get_user_address(_user_id) is None:
        storage.save_user_address(_user_id, _address)
# 把库里已上架的自定义商品（AI 新增）合并进内存目录；可多次调用，签名没变会直接跳过。
catalog.refresh_custom(storage.list_custom_products)
# 商家业务逻辑对象（快照、指标、暂存变更、护栏），不依赖模型。
merchant_service = MerchantService(catalog, storage)
# 模型客户端：按环境变量决定 DeepSeek 或 Anthropic；没有凭据时为 None。
client = config.make_client()
# 同会话回合锁：有 REDIS_URL 走 Redis SET NX EX + Lua（跨 worker，带 TTL），否则回退内存锁。
locks = make_turn_lock()
# 限流器：有 REDIS_URL 用 Redis 跨 worker 计数，否则内存回退；测试可设 RATE_LIMIT_ENABLED=0 关闭。
rate_limiter = RateLimiter(redis_url=config.redis_url(), enabled=config.rate_limit_enabled())
# 持有后台任务引用，防止 asyncio 任务被垃圾回收；done_callback 自动移除。
_background_tasks: set[asyncio.Task[Any]] = set()

# 平台唯一店铺 id；商品/变更按 owner_id 归属到卖家，商家后台只展示并允许修改自己的商品。
MERCHANT_ID = "zzu-market"
# 会话 Cookie 名：HttpOnly + SameSite=Lax；HTTPS 部署时设 COOKIE_SECURE=1 让 Cookie 只走加密连接。
AUTH_COOKIE = "campus_session"


@asynccontextmanager
async def lifespan(_: FastAPI):
    """进程退出时释放 Redis 连接与数据库连接。"""
    yield
    await locks.close()
    await rate_limiter.close()
    storage.close()


# 静态目录挂载在 /static，供两个 HTML 页面加载 common.js / store.js / merchant.js / styles.css。
app = FastAPI(title="郑大二手集市（校园二手交易平台）", version="0.1.0", lifespan=lifespan)
if config.WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(config.WEB_DIR)), name="static")


# 统一安全响应头 + 静态资源禁用强缓存：
# - X-Content-Type-Options: nosniff —— 禁止浏览器把伪装成图片的响应嗅探成 HTML/JS 执行；
# - X-Frame-Options: DENY —— 防点击劫持；
# - Referrer-Policy: same-origin —— 跨站请求不带 Referer；
# - 静态资源 no-cache —— 每次用 ETag 重新验证，避免「页面已是新版、浏览器还在跑旧 JS」。
@app.middleware("http")
async def security_headers_and_cache(request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data: blob:; style-src 'self' 'unsafe-inline'; "
        "script-src 'self'; connect-src 'self'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'",
    )
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# 多 worker 同步：任意 /api/ 请求进来前，让内存目录与数据库对齐：
# - custom_products → 自定义商品（签名没变直接返回）；
# - orders → 真实下单产生的订单（A worker 下的单，B worker 的下一次请求也能查到）；
# - stock_levels → 库存覆盖（下单扣减、商家改库存后的权威库存）。
@app.middleware("http")
async def sync_catalog_state(request, call_next):
    if request.url.path.startswith("/api/"):
        try:
            catalog.refresh_custom(storage.list_custom_products)
        except Exception:  # 刷新失败不能影响主流程，记录日志后用现有目录继续
            logger.exception("refresh custom products failed")
        try:
            catalog.refresh_orders(storage.list_orders)
            catalog.apply_stock_levels(storage.stock_levels())
        except Exception:
            logger.exception("refresh orders/stock failed")
    return await call_next(request)


# 限流规则：(HTTP 方法, 路径) → rate_limit.DEFAULT_RULES 里的规则名。
_RATE_LIMIT_ROUTES = {
    ("POST", "/api/auth/login"): "login",
    ("POST", "/api/auth/register"): "register",
    ("POST", "/api/merchant/products/draft"): "product_draft",
}


# 限流：只拦登录 / 注册 / AI 生成草稿三类可被脚本刷的入口；超限返回 429 + Retry-After。
@app.middleware("http")
async def rate_limit(request, call_next):
    rule = _RATE_LIMIT_ROUTES.get((request.method, request.url.path))
    if rule is not None:
        identity = request.client.host if request.client else "unknown"
        allowed, retry_after = await rate_limiter.check(rule, identity)
        if not allowed:
            return JSONResponse(
                status_code=429,
                content={"detail": "操作过于频繁，请稍后再试"},
                headers={"Retry-After": str(retry_after)},
            )
    return await call_next(request)


# 同源写请求校验（CSRF 纵深防御）：Cookie 认证下，浏览器跨站写请求若带 Origin 且不是本站，直接 403。
# 非浏览器客户端（curl / 测试）不带 Origin 时不受影响。
@app.middleware("http")
async def same_origin_guard(request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin")
        if origin and urlparse(origin).netloc != request.headers.get("host", ""):
            return JSONResponse(status_code=403, content={"detail": "跨站请求被拒绝"})
    return await call_next(request)


# ---------------------------------------------------------------- 请求模型


# 兼容占位：身份只认 Authorization 令牌，请求体里的 user_id 会被忽略（Pydantic 默认丢弃多余字段）。
class StartSessionRequest(BaseModel):
    pass


# 注册/登录请求体（两个接口共用）。
class AuthRequest(BaseModel):
    user_id: str = Field(min_length=1, max_length=32)
    password: str = Field(min_length=1, max_length=128)


class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=4000)


class CartAddRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(default=1, ge=1, le=config.MAX_QUANTITY_PER_ITEM)


class CartUpdateRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=0, le=config.MAX_QUANTITY_PER_ITEM)


class CartRemoveRequest(BaseModel):
    product_id: str = Field(min_length=1, max_length=80)


# 确认支付请求：只需支付单号（金额/商品/归属都以服务端支付单为准）。
class CheckoutConfirmRequest(BaseModel):
    payment_id: str = Field(min_length=4, max_length=64)
    # 收货信息：校园自提只需姓名 + 手机号；快递配送还需校区 + 宿舍楼（房间号可选）。
    # 具体校验与地址拼接在 checkout.parse_shipping。
    receiver_name: str = Field(default="", max_length=40)
    receiver_phone: str = Field(default="", max_length=20)
    delivery_method: str = Field(default="pickup", max_length=16)
    campus: str = Field(default="", max_length=20)
    building: str = Field(default="", max_length=40)
    room: str = Field(default="", max_length=20)


# 默认收货地址请求（我的订单页保存默认地址）：字段与下单收货信息一致，只是不需要配送方式。
class AddressRequest(BaseModel):
    receiver_name: str = Field(default="", max_length=40)
    receiver_phone: str = Field(default="", max_length=20)
    campus: str = Field(default="", max_length=20)
    building: str = Field(default="", max_length=40)
    room: str = Field(default="", max_length=20)


# 卖家发货请求：运单号可留空，系统自动生成。
class ShipRequest(BaseModel):
    tracking_no: str = Field(default="", max_length=40)


class MemoryEditRequest(BaseModel):
    key: str = Field(min_length=1, max_length=60)
    value: str = Field(min_length=1, max_length=300)


class MemoryDeleteRequest(BaseModel):
    key: str = Field(min_length=1, max_length=60)


# ---------------------------------------------------------------- 会话与登录依赖


# 认证依赖：浏览器用 HttpOnly Cookie 里的会话令牌；非浏览器客户端（脚本/测试）可显式带
# Authorization: Bearer <token>（优先级更高）。缺失、过期、已吊销、伪造一律 401。
def current_user(
    authorization: str | None = Header(default=None),
    campus_session: str | None = Cookie(default=None, alias=AUTH_COOKIE),
) -> dict[str, Any]:
    token = auth.bearer_token(authorization) or campus_session
    user = auth.resolve(storage, token)
    if user is None:
        raise HTTPException(status_code=401, detail="请先登录")
    return user


# 依赖：从请求头 X-Session-Id 取会话 id；没有就 401 提示先创建会话。
def session_id_header(
    x_session_id: str | None = Header(default=None, alias="X-Session-Id"),
) -> str:
    if not x_session_id:
        raise HTTPException(status_code=401, detail="请先开始会话（POST /api/session）")
    return x_session_id


# 依赖：按 session_id 加载会话记录；必须登录且会话属于当前用户，否则 401/403。
def require_record(
    session_id: str = Depends(session_id_header),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    record = storage.load_session(session_id)
    if record is None:
        raise HTTPException(status_code=401, detail="未知会话")
    # 会话归属校验：session_id 即使泄露，别人拿着也不能读写这个会话。
    if record["user_id"] != user["user_id"]:
        raise HTTPException(status_code=403, detail="无权访问该会话")
    # 会话类型校验：C 端接口只接受买家会话（kind=storefront），商家会话不能拿来调购物车/记忆等接口。
    if record.get("kind", "storefront") != "storefront":
        raise HTTPException(status_code=403, detail="会话类型不匹配，请重新开始会话")
    return record


# 写回会话的统一封装：版本冲突（另一请求先写）时只记警告，不把异常抛给用户。
def _save_or_log(record: dict[str, Any]) -> None:
    try:
        # 用户消息先落库：即使后面模型调用失败，这句话也不会丢。
        storage.save_session(record)
    except SessionConflictError:
        logger.warning("会话 %s 写回冲突，本次修改未保存", record["session_id"])


# 把用户消息追加进历史；若上次回复后用户点过按钮，把 pending_app_events 拼成备注块放在消息前面。
def _append_user_turn(record: dict[str, Any], message: str) -> None:
    pending = record.get("pending_app_events") or []
    # 备注会清空 pending_app_events，下一轮模型就知道用户刚在页面上做了什么。
    if pending:
        note = "[上次回复以来的页面操作：" + " ".join(pending) + "]"
        record["pending_app_events"] = []
        record["messages"].append(
            {
                "role": "user",
                "content": [{"type": "text", "text": note}, {"type": "text", "text": message}],
            }
        )
    else:
        record["messages"].append({"role": "user", "content": message})


# 在事件循环里起一个后台任务：回合结束后提取长期记忆；失败只记日志，不影响已返回的回复。
def _schedule_memory_extraction(user_id: str, session_id: str, messages: list[dict[str, Any]]) -> None:
    async def runner() -> None:
        try:
            await memory.extract_facts(
                client=client,
                model=config.model_name(),
                is_deepseek=config.using_deepseek(),
                storage=storage,
                user_id=user_id,
                session_id=session_id,
                messages=list(messages),
            )
        except Exception:
            logger.exception("background memory extraction failed")

    # 保存任务引用并在完成后自动丢弃。
    task = asyncio.create_task(runner())
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


# 按钮操作后的统一返回：最新购物车 + 重算的优惠券/凑单方案。
def _save_and_refresh_cart(record: dict[str, Any]) -> dict[str, Any]:
    """按钮操作成功后：记一条应用事件并保存会话，返回最新购物车与券方案。"""
    return {
        "cart": current_cart(storage, catalog, record["session_id"]),
        "coupons": build_coupon_plan(storage.cart_lines(record["session_id"], catalog), catalog),
    }


# ---------------------------------------------------------------- 页面


@app.get("/")
async def storefront_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "index.html")


@app.get("/merchant")
async def merchant_page() -> FileResponse:
    return FileResponse(config.WEB_DIR / "merchant.html")


@app.get("/orders")
async def orders_page() -> FileResponse:
    """「我的订单」页面：纯静态壳，数据由 orders.js 用登录令牌调 /api/me/orders 拉取。"""
    return FileResponse(config.WEB_DIR / "orders.html")


# ---------------------------------------------------------------- 健康检查


@app.get("/api/health")
# 健康检查：当前模型/是否配了 Key/商品与券数量/技能列表/数据库路径。
async def health() -> dict[str, Any]:
    return {
        "ok": True,
        "model": config.model_name(),
        "provider": "deepseek" if config.using_deepseek() else "anthropic",
        "has_model_key": client is not None,
        "products": len(catalog.listings),
        "coupons": len(catalog.coupons),
        "skills": {"shopping": skill_names("shopping"), "merchant": skill_names("merchant")},
        # 暴露真实后端，便于确认容器跑的是 PostgreSQL + Redis 而不是本地回退。
        "storage": storage.backend_name,
        "turn_lock": locks.backend_name,
        # 不回传连接串（可能含账号密码）；健康检查是未认证接口。
    }


# ---------------------------------------------------------------- 认证


# 把令牌写进 HttpOnly + SameSite=Lax Cookie：JS 读不到，降低 XSS 窃取登录态的风险。
def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=AUTH_COOKIE,
        value=token,
        max_age=config.TOKEN_TTL_HOURS * 3600,
        httponly=True,
        samesite="lax",
        secure=config.COOKIE_SECURE,
        path="/",
    )


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(key=AUTH_COOKIE, path="/")


# 用户画像摘要：注册/登录/me 接口共用，前端用它显示「Priya · 校园认证会员」。
def _profile_brief(user_id: str) -> dict[str, Any]:
    profile = catalog.profile(user_id)
    return {"name": profile.display_name, "tier": profile.loyalty_tier}


# 注册并自动登录：返回 user_id / role / token / expires_at 与画像摘要。
@app.post("/api/auth/register")
async def auth_register(request: AuthRequest, response: Response) -> dict[str, Any]:
    try:
        account = auth.register(storage, request.user_id, request.password)
    except auth.AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    _set_session_cookie(response, account["token"])
    return {**account, **_profile_brief(account["user_id"])}


# 登录：校验 scrypt 哈希后签发新令牌；账号不存在与密码错误返回同一提示。
@app.post("/api/auth/login")
async def auth_login(request: AuthRequest, response: Response) -> dict[str, Any]:
    try:
        account = auth.login(storage, request.user_id, request.password)
    except auth.AuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    _set_session_cookie(response, account["token"])
    return {**account, **_profile_brief(account["user_id"])}


# 当前登录用户：前端刷新/重新打开页面时用它确认令牌仍有效。
@app.get("/api/auth/me")
async def auth_me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"user_id": user["user_id"], "role": user["role"], **_profile_brief(user["user_id"])}


# 退出登录：只注销当前这一枚令牌，并清除浏览器 Cookie。
@app.post("/api/auth/logout")
async def auth_logout(
    response: Response,
    authorization: str | None = Header(default=None),
    campus_session: str | None = Cookie(default=None, alias=AUTH_COOKIE),
) -> dict[str, Any]:
    auth.logout(storage, auth.bearer_token(authorization) or campus_session)
    _clear_session_cookie(response)
    return {"ok": True}


# 吊销该账号的全部登录令牌（退出所有设备）；浏览器 Cookie 同时清除。
@app.post("/api/auth/revoke-all")
async def auth_revoke_all(
    response: Response, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    revoked = auth.revoke_all(storage, user["user_id"])
    _clear_session_cookie(response)
    return {"ok": True, "revoked": revoked}


# ---------------------------------------------------------------- C 端：会话与聊天


# C 端开始会话：身份只认令牌解析出的 user_id，请求体里的 user_id 会被忽略。
@app.post("/api/session")
async def start_session(
    request: StartSessionRequest | None = None,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    user_id = user["user_id"]
    record = storage.start_session(user_id)
    profile = catalog.profile(user_id)
    return {
        "session_id": record["session_id"],
        "user_id": user_id,
        "name": profile.display_name,
        "tier": profile.loyalty_tier,
    }


# C 端聊天：SSE 流式返回；需要登录且会话属于自己，同一会话并发请求会因回合锁返回 409。
@app.post("/api/chat")
async def storefront_chat(request: ChatRequest, record: dict[str, Any] = Depends(require_record)):
    session_id = record["session_id"]
    # 抢回合锁：抢不到说明上一回合还在生成，直接 409。
    token = await locks.acquire(session_id)
    if token is None:
        raise HTTPException(status_code=409, detail=config.TURN_LOCK_WAIT_TEXT)

    try:
        # 先把用户消息（含页面操作备注）追加进历史。
        _append_user_turn(record, request.message)
        storage.save_session(record)  # 用户消息先落库，模型失败也不丢
    except Exception:
        await locks.release(session_id, token)
        raise

    user_id = record["user_id"]
    state = record["state"]
    profile = catalog.profile(user_id)
    cart = storage.cart_payload(session_id, catalog)
    facts = storage.get_facts(user_id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 组装本轮系统提示：静态规则 + 当前顾客画像/长期记忆/购物车/时间。
    system = shopping_system_prompt(profile, catalog, cart, facts, now)
    tools = shopping_tools()
    # 判断本轮是否需要首轮强制只读工具（政策词/订单词/未见过的商品 id）。
    first_tool = shopping_first_tool(request.message, state.get("seen_products", {}))
    executor = ShoppingExecutor(storage, catalog, session_id, user_id, state)
    model = config.model_name()
    is_deepseek = config.using_deepseek()

    # SSE 生成器：把 agent 事件转成 SSE 帧；每次 finally 都保存会话并释放锁。
    async def event_stream():
        ok = False
        try:
            async for event in stream_turn(
                client=client,
                model=model,
                is_deepseek=is_deepseek,
                system=system,
                tools=tools,
                messages=record["messages"],
                executor=executor.execute,
                first_tool=first_tool,
            ):
                if event["type"] == "turn_complete":
                    ok = event["data"].get("stop_reason") != "error"
                yield to_sse(event)
        except Exception:
            logger.exception("storefront chat turn failed")
            yield to_sse(error_event("服务端出现了一些问题，请稍后重试。"))
        finally:
            _save_or_log(record)
            await locks.release(session_id, token)
        if ok:
            # 只有正常结束（非 error）的回合才触发后台记忆提取。
            _schedule_memory_extraction(user_id, session_id, record["messages"])

    # 返回 text/event-stream；Cache-Control 与 X-Accel-Buffering 防止代理缓冲导致“假流式”。
    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ---------------------------------------------------------------- C 端：商品、购物车、订单、记忆


# 商品列表：无 query 时返回前 limit 个主商品；有 query 走中文搜索。
@app.get("/api/products")
async def list_products(query: str = "", limit: int = 20) -> dict[str, Any]:
    if query:
        products = catalog.search(query, limit)
    else:
        products = list(catalog.listings.values())[: max(1, min(limit, 100))]
    return {"products": [p.summary() for p in products]}


# 商品详情：按 id 查 by_id（主商品与变体都能查），不存在 404。
@app.get("/api/products/{product_id}")
async def product_detail(product_id: str) -> dict[str, Any]:
    product = catalog.by_id.get(product_id)
    if product is None:
        raise HTTPException(status_code=404, detail="未找到商品")
    return product.model_dump()


# 自定义商品图：从 custom_products 表读出 base64 转二进制返回；内置商品或未上传图返回 404。
@app.get("/api/products/{product_id}/image")
async def product_image(product_id: str) -> Response:
    row = storage.get_custom_product_image(product_id)
    if row is None:
        raise HTTPException(status_code=404, detail="该商品没有图片")
    return Response(
        content=base64.b64decode(row["image_base64"]),
        media_type=row["image_type"],
        headers={"Cache-Control": "public, max-age=3600"},
    )


# 读购物车并重算券方案；推荐凑单品写入 seen_products，保证按钮加购能过 provenance。
@app.get("/api/cart")
async def get_cart(record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    lines = storage.cart_lines(record["session_id"], catalog)
    plan = build_coupon_plan(lines, catalog)
    # 推荐凑单品写入 seen_products，这样按钮加购不会被 provenance 拦下
    recommended = [
        catalog.by_id[addon["product_id"]]
        for option in plan["options"]
        for addon in option.get("addons") or []
        if addon["product_id"] in catalog.by_id
    ]
    # 写回会话（让推荐凑单品进入 provenance）。
    if recommended:
        remember_products(record["state"], recommended)
        _save_or_log(record)
    return {"cart": cart_payload(lines), "coupons": plan}


# 页面按钮直连加购：同样走 gates.add_to_cart，没有绕过任何校验。
@app.post("/api/cart/add")
async def cart_add(request: CartAddRequest, record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    result = await add_to_cart(
        storage, catalog, record["session_id"], record["state"], request.product_id, request.quantity
    )
    if result["status"] != "ok":
        raise HTTPException(status_code=400, detail=result["text"])
    title = record["state"].get("seen_products", {}).get(request.product_id, {}).get("title", request.product_id)
    record["pending_app_events"].append(
        f"顾客点击了 {title}（{request.product_id}）的加入购物车按钮，数量 {request.quantity}。"
    )
    _save_or_log(record)
    return {"ok": True, **_save_and_refresh_cart(record)}


# 页面按钮改数量：同样走 gates.update_cart_item。
@app.post("/api/cart/update")
async def cart_update(request: CartUpdateRequest, record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    result = await update_cart_item(
        storage, catalog, record["session_id"], request.product_id, request.quantity
    )
    if result["status"] != "ok":
        raise HTTPException(status_code=400, detail=result["text"])
    record["pending_app_events"].append(
        f"顾客把购物车中 {request.product_id} 的数量改为 {request.quantity}。"
    )
    _save_or_log(record)
    return {"ok": True, **_save_and_refresh_cart(record)}


# 页面按钮移除：同样走 gates.remove_from_cart。
@app.post("/api/cart/remove")
async def cart_remove(request: CartRemoveRequest, record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    result = await remove_from_cart(storage, catalog, record["session_id"], request.product_id)
    if result["status"] != "ok":
        raise HTTPException(status_code=400, detail=result["text"])
    record["pending_app_events"].append(f"顾客从购物车移除了 {request.product_id}。")
    _save_or_log(record)
    return {"ok": True, **_save_and_refresh_cart(record)}


# 发起微信支付（模拟）：按当前会话购物车 + 最优优惠券算应付金额，生成支付单与二维码内容。
# 只检查库存、不扣库存、不写订单；返回 payment（含 payment_id / amount / qr_content / ttl_seconds）。
@app.post("/api/checkout/pay")
async def checkout_pay(record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    try:
        payment = checkout.create_payment(storage, catalog, record["session_id"], record["user_id"])
    except checkout.CheckoutError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    record["pending_app_events"].append(
        f"顾客发起微信支付：支付单 {payment['payment_id']}，应付 ¥{payment['amount']:.2f}。"
    )
    _save_or_log(record)
    return {"ok": True, "payment": payment}


# 扫码确认支付：原子扣库存、写入 orders 表、清空购物车；同一支付单重复确认幂等返回同一订单。
@app.post("/api/checkout/confirm")
async def checkout_confirm(
    request: CheckoutConfirmRequest, record: dict[str, Any] = Depends(require_record)
) -> dict[str, Any]:
    try:
        result = checkout.confirm_payment(
            storage,
            catalog,
            request.payment_id,
            record["user_id"],
            shipping={
                "receiver_name": request.receiver_name,
                "receiver_phone": request.receiver_phone,
                "delivery_method": request.delivery_method,
                "campus": request.campus,
                "building": request.building,
                "room": request.room,
            },
        )
    except checkout.CheckoutError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    order = result["order"]
    shipping = order.get("shipping") or {}
    record["pending_app_events"].append(
        f"顾客完成微信支付，订单 {order['order_id']} 已创建，实付 ¥{order['total']:.2f}，"
        f"收货人 {shipping.get('receiver_name', '')}，{shipping.get('delivery_method_label', '')}。"
    )
    _save_or_log(record)
    return {
        "ok": True,
        "already_paid": result["already_paid"],
        "payment_id": result["payment_id"],
        "order": order,
        "cart": current_cart(storage, catalog, record["session_id"]),
        "coupons": build_coupon_plan(storage.cart_lines(record["session_id"], catalog), catalog),
    }


# 订单列表：当前用户的订单（内置演示订单 + 真实下单的订单）。
@app.get("/api/orders")
async def list_orders(record: dict[str, Any] = Depends(require_record)) -> dict[str, Any]:
    orders = catalog.orders_for(record["user_id"])
    return {"orders": [order.model_dump() for order in orders]}


# 默认收货地址：登录用户可查看；下单弹窗打开时前端用它预填姓名/手机号/校区/宿舍楼/房间。
@app.get("/api/me/address")
async def get_my_address(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    return {"address": checkout.public_address(storage.get_user_address(user["user_id"]))}


# 保存/修改默认收货地址（「我的订单」页的默认地址表单；Pydantic 校验后再落库）。
@app.put("/api/me/address")
async def put_my_address(
    request: AddressRequest, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    try:
        address = checkout.parse_default_address(request.model_dump())
    except checkout.CheckoutError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    storage.save_user_address(
        user["user_id"],
        {
            "receiver_name": address["receiver_name"],
            "receiver_phone": address["receiver_phone"],
            "campus": address["campus"],
            "building": address["building"],
            "room": address["room"],
        },
    )
    return {"ok": True, "address": address}


# 「我的订单」页面专用：只凭登录令牌就能查自己的订单，不需要先建会话。
@app.get("/api/me/orders")
async def my_orders(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    profile = catalog.profile(user["user_id"])
    orders = catalog.orders_for(user["user_id"])
    return {
        "user_id": user["user_id"],
        "name": profile.display_name,
        "orders": [order.model_dump() for order in orders],
    }


# 注册 /memory 的 GET/PATCH/DELETE 三个路由；C 端用 require_record，商家端传入自己的会话依赖。
def _register_memory_routes(prefix: str, dependency: Any = None) -> None:
    dep = dependency or require_record

    @app.get(f"{prefix}/memory")
    async def get_memory(record: dict[str, Any] = Depends(dep)) -> dict[str, Any]:
        return {"facts": storage.get_facts(record["user_id"])}

    # 修改一条记忆：保留原有 category 与来源会话，只更新 value。
    @app.patch(f"{prefix}/memory")
    async def edit_memory(
        edit: MemoryEditRequest, record: dict[str, Any] = Depends(dep)
    ) -> dict[str, Any]:
        existing = {fact["key"]: fact for fact in storage.get_facts(record["user_id"])}
        if edit.key not in existing:
            raise HTTPException(status_code=404, detail="没有这条记忆")
        result = memory.save_fact(
            storage,
            record["user_id"],
            existing[edit.key].get("source_session_id"),
            edit.key,
            edit.value,
            existing[edit.key].get("category", "preference"),
        )
        if not result["ok"]:
            raise HTTPException(status_code=400, detail=result["error"])
        return {"ok": True, "fact": result["fact"]}

    # 删除一条记忆（按 key）。
    @app.delete(f"{prefix}/memory")
    async def delete_memory(
        request: MemoryDeleteRequest, record: dict[str, Any] = Depends(dep)
    ) -> dict[str, Any]:
        if not storage.delete_fact(record["user_id"], request.key):
            raise HTTPException(status_code=404, detail="没有这条记忆")
        return {"ok": True, "deleted": request.key}


# 给 C 端注册记忆路由。
_register_memory_routes("/api")


# ---------------------------------------------------------------- 商家端


# 商家会话依赖：必须登录、会话属于本人、且是商家会话（kind=merchant）；否则 401/403。
def _merchant_session(
    session_id: str = Depends(session_id_header),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    record = storage.load_session(session_id)
    if record is None:
        raise HTTPException(status_code=401, detail="未知会话")
    if record["user_id"] != user["user_id"]:
        raise HTTPException(status_code=403, detail="无权访问该会话")
    if record.get("kind") != "merchant":
        raise HTTPException(status_code=403, detail="这不是商家会话，请从商家后台重新进入")
    return record


# 商家开始会话：任何登录账号都可以是卖家，会话直接绑定到当前 user_id（kind=merchant）。
@app.post("/api/merchant/session")
async def merchant_start_session(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    record = storage.start_session(user["user_id"], kind="merchant")
    profile = catalog.profile(user["user_id"])
    return {
        "session_id": record["session_id"],
        "merchant_id": MERCHANT_ID,
        "operator": profile.display_name,
        "store": "郑大二手集市",
    }


# 商家聊天：流程与 C 端同构，执行器换成 MerchantExecutor、提示换成商家提示。
@app.post("/api/merchant/chat")
async def merchant_chat(request: ChatRequest, record: dict[str, Any] = Depends(_merchant_session)):
    session_id = record["session_id"]
    token = await locks.acquire(session_id)
    if token is None:
        raise HTTPException(status_code=409, detail=config.TURN_LOCK_WAIT_TEXT)
    try:
        _append_user_turn(record, request.message)
        storage.save_session(record)
    except Exception:
        await locks.release(session_id, token)
        raise

    user_id = record["user_id"]
    state = record["state"]
    # 运营人就是当前登录账号的显示名（同一个 user_id 在 C 端是买家，在商家端是卖家）。
    operator = catalog.profile(user_id).display_name
    # 商家当轮上下文：今日快照、待办、待审批变更数量。
    overview = merchant_service.overview(user_id)
    facts = storage.get_facts(user_id)
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    # 商家系统提示：静态规则 + 门店上下文 + 运营记忆。
    system = merchant_system_prompt(catalog, overview, facts, operator, now)
    tools = merchant_tools()
    first_tool = merchant_first_tool(request.message)
    executor = MerchantExecutor(
        storage, catalog, merchant_service, session_id, user_id, operator, state, actor=user_id
    )
    model = config.model_name()
    is_deepseek = config.using_deepseek()

    async def event_stream():
        ok = False
        try:
            async for event in stream_turn(
                client=client,
                model=model,
                is_deepseek=is_deepseek,
                system=system,
                tools=tools,
                messages=record["messages"],
                executor=executor.execute,
                first_tool=first_tool,
            ):
                if event["type"] == "turn_complete":
                    ok = event["data"].get("stop_reason") != "error"
                yield to_sse(event)
        except Exception:
            logger.exception("merchant chat turn failed")
            yield to_sse(error_event("服务端出现了一些问题，请稍后重试。"))
        finally:
            _save_or_log(record)
            await locks.release(session_id, token)
        if ok:
            _schedule_memory_extraction(user_id, session_id, record["messages"])

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# 商家首页数据：快照/待办/待审批/近期处理记录/活动表现。
@app.get("/api/merchant/overview")
async def merchant_overview(record: dict[str, Any] = Depends(_merchant_session)) -> dict[str, Any]:
    operator = catalog.profile(record["user_id"]).display_name
    return {
        "merchant": {"id": MERCHANT_ID, "operator": operator, "store": "郑大二手集市"},
        **merchant_service.overview(record["user_id"]),
    }


# 商家后台：被买家拍下的订单（只含当前卖家名下的商品，待发货在前）。
@app.get("/api/merchant/orders")
async def merchant_orders(record: dict[str, Any] = Depends(_merchant_session)) -> dict[str, Any]:
    orders = merchant_service.seller_orders(record["user_id"])
    return {"orders": orders, "to_ship_count": sum(1 for o in orders if not o["my_shipped"])}


# 商家后台：确认发货（按钮即人工确认）；只能发自己名下的商品行，全部卖家发完整单才变 shipped。
@app.post("/api/merchant/orders/{order_id}/ship")
async def merchant_ship_order(
    order_id: str,
    request: ShipRequest | None = None,
    record: dict[str, Any] = Depends(_merchant_session),
) -> dict[str, Any]:
    try:
        result = merchant_service.ship_order(
            order_id,
            actor=record["user_id"],
            tracking_no=request.tracking_no if request is not None else "",
        )
    except ChangeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    record["pending_app_events"].append(
        f"卖家在后台对订单 {order_id} 发货（运单号 {result['tracking_no']}），整单状态 {result['status']}。"
    )
    _save_or_log(record)
    return {"ok": True, **result}


# 商家商品列表。
@app.get("/api/merchant/listings")
async def merchant_listings(
    query: str = "", record: dict[str, Any] = Depends(_merchant_session)
) -> dict[str, Any]:
    return {"listings": merchant_service.search_listings(query, owner_id=record["user_id"])}


@app.get("/api/merchant/listings/{product_id}")
async def merchant_listing_detail(
    product_id: str, record: dict[str, Any] = Depends(_merchant_session)
) -> dict[str, Any]:
    detail = merchant_service.listing_detail(product_id, actor=record["user_id"])
    if detail is None:
        raise HTTPException(status_code=404, detail="未找到商品")
    return detail


# 新增商品上传限制：只收常见位图，大小 ≤3MB（确认上架时图片会转 base64 存进 custom_products 表）。
ALLOWED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}
MAX_IMAGE_BYTES = 3 * 1024 * 1024
# 新商品沿用 AR-1001 风格编号：取目录里已有的最大数字 + 1（变体 id 如 AR-1200-S 不参与）。
_PRODUCT_ID_RE = re.compile(r"^AR-(\d+)$")


def _next_product_id() -> str:
    numbers = [int(match.group(1)) for pid in catalog.by_id if (match := _PRODUCT_ID_RE.match(pid))]
    return f"AR-{max(numbers, default=1000) + 1}"


# 文件头魔数校验：MIME 与扩展名都能伪造，落库前按内容头确认确实是声明的图片格式。
def _looks_like_image(data: bytes, image_type: str) -> bool:
    if image_type == "image/jpeg":
        return data[:3] == b"\xff\xd8\xff"
    if image_type == "image/png":
        return data[:8] == b"\x89PNG\r\n\x1a\n"
    if image_type == "image/webp":
        return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"
    return False


# 校验并读取上传图片：返回 (bytes, mime)；未上传图片返回空串。类型/大小/文件头不合规直接 400/413。
async def _read_upload_image(image: UploadFile | None) -> tuple[bytes, str]:
    if image is None:
        return b"", ""
    image_type = (image.content_type or "").lower()
    if image_type not in ALLOWED_IMAGE_TYPES:
        raise HTTPException(status_code=400, detail="图片仅支持 JPEG / PNG / WebP 格式")
    # 只读到上限多 1 字节：超限立即报错，不把超大文件整个读进内存。
    data = await image.read(MAX_IMAGE_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="图片文件为空")
    if len(data) > MAX_IMAGE_BYTES:
        raise HTTPException(status_code=413, detail="图片不能超过 3MB")
    if not _looks_like_image(data, image_type):
        raise HTTPException(status_code=400, detail="图片内容与格式不符（需为真正的 JPEG / PNG / WebP）")
    return data, image_type


# 第一步（生成草稿）：上传图片 + 文字描述 → 模型按 ProductDraft 生成结构化草稿并 Pydantic 校验；
# 只返回草稿给前端编辑，不落库、不分配编号、不保存图片（用户确认后才真正上架）。
@app.post("/api/merchant/products/draft")
async def draft_product(
    description: str = Form(min_length=5, max_length=1000),
    image: UploadFile | None = File(default=None),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    image_bytes, image_type = await _read_upload_image(image)
    try:
        draft, ai_meta = await product_draft.generate_product_draft(
            client=client,
            model=config.model_name(),
            is_deepseek=config.using_deepseek(),
            description=description,
            image=(image_bytes, image_type) if image_bytes else None,
        )
    except product_draft.DraftError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc
    return {"ok": True, "draft": draft.model_dump(), "ai": ai_meta}


# 第二步（确认上架）：提交用户编辑后的字段（JSON 字符串）+ 可选图片；不调模型，只做校验与保存。
# 字段由 ProductPublish 再次严格校验（前端改动过的值也不能绕过），通过后分配编号、落库并上架。
@app.post("/api/merchant/products")
async def create_product(
    product: str = Form(..., description="确认后的商品 JSON（ProductPublish 字段）"),
    image: UploadFile | None = File(default=None),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    try:
        raw = json.loads(product)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="product 字段必须是合法 JSON") from exc
    if not isinstance(raw, dict):
        raise HTTPException(status_code=422, detail="product 必须是一个 JSON 对象")
    try:
        publish = product_draft.ProductPublish.model_validate(raw)
    except ValidationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"商品字段校验失败：{product_draft.format_validation_errors(exc)}",
        ) from exc

    # 草稿阶段不存图片；确认上架时前端把同一张图（或新换的图）再上传一次。
    image_bytes, image_type = await _read_upload_image(image)
    image_base64 = base64.b64encode(image_bytes).decode("ascii") if image_bytes else None
    # 并发抢到同一个编号时主键会冲突（create 返回 False），换下一个号重试，最多 5 次。
    for _ in range(5):
        product_id = _next_product_id()
        image_url = f"/api/products/{product_id}/image" if image_bytes else None
        payload = product_draft.build_product_payload(
            publish, product_id, image_url=image_url, stock=publish.stock, owner_id=user["user_id"]
        )
        if storage.create_custom_product(
            product_id, payload, user["user_id"], image_base64, image_type or None
        ):
            break
    else:
        raise HTTPException(status_code=500, detail="商品编号分配失败，请重试")

    product_model = Product.model_validate(payload)
    try:
        catalog.add_product(product_model)
    except ValueError:
        # 极端竞态：另一个 worker 已把同编号同步进本进程，以库为准重建自定义商品部分即可。
        catalog.refresh_custom(storage.list_custom_products)
    return {
        "ok": True,
        "product_id": product_id,
        "product": product_model.model_dump(),
        "image_url": image_url,
    }


# 预览卡按钮入口：运营点批准/丢弃后，宿主把 change_id 临时放进会话状态白名单，再调同一个执行器与闸门。
async def _merchant_change_action(
    record: dict[str, Any], change_id: str, action: str
) -> dict[str, Any]:
    """预览卡按钮：宿主先把 change_id 标记为已批准/已操作，再走同一个执行器与闸门。"""
    state = record["state"]
    # 批准用 approved_change_ids 白名单，丢弃用 host_action_change_ids 白名单。
    approval_key = "approved_change_ids" if action == "apply_change" else "host_action_change_ids"
    # 先登记白名单，这样执行器里的审批闸门才会放行。
    state.setdefault(approval_key, []).append(change_id)
    executor = MerchantExecutor(
        storage,
        catalog,
        merchant_service,
        record["session_id"],
        record["user_id"],
        catalog.profile(record["user_id"]).display_name,
        state,
        actor=record["user_id"],
    )
    try:
        # 走与模型完全相同的工具执行路径（apply_change / discard_change）。
        result = await executor.execute(action, {"change_id": change_id})
    finally:
        if change_id in state[approval_key]:
            state[approval_key].remove(change_id)
    # 业务错误返回 400；held 返回 ok:false 与原因（前端 toast 提示）。
    if result["status"] == "error":
        raise HTTPException(status_code=400, detail=result["text"])
    if result["status"] == "held":
        return {"ok": False, "change": None, "reason": result["text"]}
    verb = "批准了" if action == "apply_change" else "丢弃了"
    # 成功后在会话里记一条应用事件，下一轮对话模型知道刚才批准/丢弃了哪个变更。
    record["pending_app_events"].append(f"运营在预览卡上{verb}变更 {change_id}。")
    _save_or_log(record)
    change = next(
        (event["data"].get("change") for event in result.get("events", []) if event["type"] == "change_update"),
        None,
    )
    return {"ok": True, "change": change}


# 运营在预览卡点击「批准生效」。
@app.post("/api/merchant/changes/{change_id}/apply")
async def merchant_apply_change(
    change_id: str, record: dict[str, Any] = Depends(_merchant_session)
) -> dict[str, Any]:
    return await _merchant_change_action(record, change_id, "apply_change")


# 运营在预览卡点击「丢弃」。
@app.post("/api/merchant/changes/{change_id}/discard")
async def merchant_discard_change(
    change_id: str, record: dict[str, Any] = Depends(_merchant_session)
) -> dict[str, Any]:
    return await _merchant_change_action(record, change_id, "discard_change")


# 给商家端注册记忆路由（使用商家会话依赖）。
_register_memory_routes("/api/merchant", _merchant_session)
