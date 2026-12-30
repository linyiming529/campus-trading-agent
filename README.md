# campus-trading-agent · 郑大二手集市（郑州大学校园二手交易平台）

**定位**：从 `commerce-agents` 原仓库里裁剪出来的一套可手搓、可写进简历的双端零售 Agent：消费者端是搜商品、比参数、算优惠券凑单、加购、**微信扫码确认后真实下单**（扣库存 / 写订单 / 清购物车）、查订单售后、能记住偏好的导购助手；商家端是看经营快照与待办、查商品与活动、**所有修改都先暂存、由人工在预览卡上点批准后才生效**的运营助手。

品牌已整体包装为「**郑大二手集市 · 校园二手交易平台**」（郑大 = 郑州大学）：前端页面、提示词、商品目录（21 件校园闲置，含 1 个带规格的帐篷）、订单、政策、活动、用户画像与种子记忆都按校园二手场景改写；商品 id、价格、库存、成本、订单号、券规则等演示参数保持不变，以保证测试与评测断言稳定。

目标体量约 5,000~6,000 行（含测试、前端、技能与数据），只保留一条双端闭环，不引入 LangChain 等框架，机制尽量用 FastAPI + SQL 手写清楚。**容器里跑的是生产式后端组合**：PostgreSQL 存状态（会话版本 CAS、购物车原子累加、支付单/订单/库存扣减事务）、Redis 做跨 worker 回合锁（`SET NX EX` + Lua）与限流计数，compose 起 2 个 uvicorn worker。**项目只使用 PostgreSQL 这一个数据库**：商品、券、订单、支付、库存、收货地址、会话、消息、购物车、记忆、变更台账、账号、政策、用户画像、经营指标与活动全部存放在 PostgreSQL；没有 SQLite 回退，也没有 JSON 数据文件（内置演示数据放在 `app/seed_data.py`，启动时幂等写入 PostgreSQL）。

## 一、功能清单（对应选型）

### C 端（用户侧）

| 编号 | 功能 | 实现位置 |
|---|---|---|
| C1 | 会话 + SSE 流式对话（401/409 回合锁） | `app/storage.py`、`app/agent.py`、`app/main.py` |
| C2 | 中文商品搜索 + 商品详情（含规格变体） | `app/catalog.py`、`app/tools.py` |
| C3 | 商品卡 + 对比卡 | `present_products`、`present_comparison` |
| C4 | 购物车 + 写闸门（provenance / options / 上限 / 库存）+ 按钮直连 | `app/gates.py`、`app/tools.py`、`/api/cart/*` |
| C5 | 结算预览卡（展示购物车与合计，按钮发起微信扫码支付） | `checkout` 展示工具、`web/store.js` |
| C6 | 订单列表 / 订单状态卡 / 物流（含真实下单生成的订单） | `get_orders`、`get_order_status`、`present_order_status` |
| C7 | 退换货与运费政策问答 + 强制先查政策 | `search_policies` + `shopping_first_tool` |
| C12 | 长期记忆：画像注入、回合后异步提取、`/api/memory` 查改删、清除代次 | `app/memory.py`、`app/storage.py` |
| C13 | 流程技能（SKILL.md + `load_skill`） | `app/skills/shopping/` |
| C14 | 提示词注入防护：工具结果围栏 + 状态标签不入库 | `app/tools.py` 的 `fence()`、`prompts.py` |
| C15 | 生成式 UI 协议（`ui` 事件 + 前端卡片注册） | `app/events.py`、`web/store.js` |
| C16 | 用户端页面（聊天 + 商品/对比/券/结算卡片 + 购物车/记忆侧栏） | `web/index.html`、`web/store.js` |
| C17 | 中文界面 + DeepSeek / Anthropic 双模型切换 | `app/config.py`、`app/agent.py` |
| C18 | 离线评测 / 红队用例（见下文「评测与红队」） | `tests/` 与 `tests/security_cases.json` |
| C19 | **优惠券凑单**：满减券、最优券、还差多少、最省凑单商品推荐 | `app/coupons.py`、`get_coupon_plan`、`/api/cart` |
| C20 | **注册 / 登录 / 退出 / 吊销**：scrypt 密码哈希 + HttpOnly Cookie 会话（库里只存 SHA-256，12h 过期，支持退出与吊销全部），会话按登录用户校验归属 | `app/auth.py`、`/api/auth/*`、`current_user`/`require_record` |
| C21 | **「我的订单」页面**：只展示当前登录用户自己的订单（状态、商品行、配送、合计/优惠/实付）与**默认收货地址卡片**，新用户显示空态 | `web/orders.html`、`web/orders.js`、`/orders`、`GET /api/me/orders` |
| C22 | **微信扫码真实下单**（模拟支付）：预下单生成支付单 + 二维码 → 弹窗扫码点「我已完成支付」→ 事务内扣库存、写订单、清购物车；幂等确认、支付码 10 分钟过期、库存不足整体回滚；下单时填结构化收货信息（校区 / 宿舍楼 / 房间号） | `app/checkout.py`、`/api/checkout/pay`、`/api/checkout/confirm`、`payments`/`orders`/`stock_levels` 表、`web/store.js` 扫码弹窗 |
| C23 | **默认收货地址**：每个用户一份（收货人 / 手机号 / 校区 / 宿舍楼 / 房间号）；演示账号启动时预置；下单弹窗自动带出，确认支付后本次收货信息自动保存为默认地址（校园自提不覆盖校区楼栋）；「我的订单」页可查看修改 | `app/checkout.py`、`GET/PUT /api/me/address`、`user_addresses` 表、`web/orders.html/js`、`web/store.js` |

### 商家端（B 端）

| 编号 | 功能 | 实现位置 |
|---|---|---|
| B1 | 商家会话与流式对话（运营人 = 当前登录用户，与买家端共用账号） | `/api/merchant/session|chat` |
| B2 | 经营快照 + 指标查询 + 指标卡 | `MerchantService.snapshot/query_metrics`、`present_metrics` |
| B3 | 每日待办：待发货订单 + 订单异常 + 简报卡 | `seller_orders`、`order_issues`、`present_digest` |
| B4 | 商品列表/详情浏览 | `/api/merchant/listings`、`search_listings/get_listing` |
| B5 | **暂存变更闭环**：改库存 / 调价 / 改文案 / 满减券 / 活动草稿 → 预览卡 → 批准或丢弃 | `app/merchant.py`、`/api/merchant/changes/{id}/apply|discard` |
| B6 | 调价护栏：最低限价 = 成本 × 1.15，低于护栏直接拒绝 | `stage_price_update`、`pricing_context` |
| B7 | 活动表现查询 + 暂存优惠券/活动（批准后优惠券立刻进入 C 端券引擎） | `stage_promotion`、`stage_campaign`、`get_campaign_performance` |
| B9 | 商家记忆（与 C 端共用记忆机制） | `save_memory / recall_memories`、`/api/merchant/memory` |
| B10 | 商家生成式卡片：指标卡、简报卡、变更审批卡 | `present_metrics / present_digest / present_change_preview`、`web/merchant.js` |
| B11 | 简化商家后台页 | `web/merchant.html`、`web/merchant.js` |
| B12 | **AI 新增商品（两步）**：上传图片 + 描述 → 生成可编辑草稿（Pydantic 校验，不落库）→ 用户修改后确认上架（再次校验并保存） | `app/product_draft.py`、`POST /api/merchant/products/draft`、`POST /api/merchant/products`、`GET /api/products/{id}/image`、`custom_products` 表 |
| B13 | **被拍下的订单 + 发货**：下单时填写收货人 / 手机号 / 配送方式 / 地址并写入订单 → 卖家后台只列含本店商品的订单并显示收货信息 → 可填快递单号后「确认发货」（或自提订单「确认已交付」）；对话里 `get_seller_orders` 查看、`stage_shipment` 暂存发货 → 预览卡批准；多个卖家各自发货，全部发完整单才变 `shipped` | `app/checkout.py`（收货校验）、`MerchantService.seller_orders/ship_order/stage_shipment`、`/api/merchant/orders`、`/api/merchant/orders/{id}/ship`、`web/merchant.js` |

不做：B8 分析子代理、其他三个垂类、SDK/MCP/Managed Agents、Claude Code 插件、多店铺与多商家隔离（当前平台只有一份共享的店铺数据，任何登录账号进入的是同一个卖家后台；账号与买家共用同一套登录）。

## 二、目录结构

```
campus-trading-agent/
├── app/
│   ├── main.py          # FastAPI 入口：认证 + C 端路由 + 商家路由 + 静态页面
│   ├── auth.py          # 注册/登录：scrypt 密码哈希、会话令牌（存 SHA-256）、过期与吊销
│   ├── config.py        # 模型开关、DATABASE_URL / REDIS_URL、路径与上限
│   ├── models.py        # Product / Variant / Cart / Coupon / Order / Policy 等
│   ├── catalog.py       # 从 PostgreSQL 读取目录数据（reload 签名刷新）、中文分词搜索、订单/政策/用户查询
│   ├── coupons.py       # C19 优惠券与凑单引擎（纯函数，易测）
│   ├── storage.py       # PostgreSQL 状态层（唯一数据源，20 张表）：会话 CAS、购物车、记忆、台账、账号、商品、券、订单、支付、库存、地址、政策、用户画像、种子记忆、指标与活动
│   ├── checkout.py      # 微信扫码支付真实下单：支付单/金额与券、收货信息与默认地址校验、支付码、事务扣库存写订单、幂等与回滚
│   ├── turn_lock.py     # 回合锁：Redis SET NX EX + Lua / 未配置 REDIS_URL 时内存回退
│   ├── gates.py         # 购物车写闸门 + 会话 provenance + 按会话 asyncio.Lock
│   ├── memory.py        # 记忆读写、注入、回合后异步提取、清除代次
│   ├── prompts.py       # 系统提示、动态上下文、SKILL.md 加载
│   ├── tools.py         # 购物工具 Schema + 执行器（C 端）
│   ├── merchant.py      # 商家服务、变更台账、被拍下订单与发货、商家工具 Schema + 执行器（B 端）
│   ├── agent.py         # 通用模型循环：强制接地 / 工具调用 / SSE 事件
│   ├── product_draft.py # AI 商品草稿：Pydantic 严格 schema + 强制 tool_use + 校验失败重试
│   ├── rate_limit.py    # 接口限流：登录/注册/AI 草稿固定窗口计数（Redis 共享 / 内存回退）
│   ├── skills/          # C 端 3 个 + 商家端 4 个流程技能
│   └── seed_data.py     # 内置演示数据（原 app/data/*.json 内容）：启动时幂等写入 PostgreSQL，之后不再有 JSON 数据文件
├── web/                 # 原生 HTML/CSS/JS：店铺页 `/`、我的订单 `/orders`、商家后台 `/merchant`
├── tests/               # unittest：券引擎、闸门、版本 CAS、商家审批、认证与越权、API 冒烟
├── Dockerfile / docker-compose.yml
└── requirements.txt
```

## 三、快速开始

### 方式 A：Docker（推荐，不污染本机环境）

```bash
cd E:/AgentProject/campus-trading-agent
docker compose up -d --build
# 打开 http://127.0.0.1:8010/         消费者端（未登录会先显示登录/注册卡片）
# 打开 http://127.0.0.1:8010/orders   我的订单（只显示当前登录用户自己的订单）
# 打开 http://127.0.0.1:8010/merchant 商家后台（与买家端共用登录，任何账号都可当卖家）
```

- 预置演示账号：`demo-user` / `priya123`（Priya，2 单：ORD-1001、ORD-1002）与 `demo-user-2` / `sam123`（Sam，2 单：ORD-1003、ORD-1004）；登录页有按钮可一键填入。也可以点「注册」新建账号，新账号是访客画像、没有订单。

- compose 共起 4 个容器：`postgres`、`redis`、`app`（2 个 uvicorn worker），`app` 通过 `depends_on: service_healthy` 等两个数据服务就绪后才启动。
- 起来后先验证后端：`curl http://127.0.0.1:8010/api/health` 应返回 `"storage": "postgres"`、`"turn_lock": "redis"`（未配置 `REDIS_URL` 时 turn_lock 为 `memory`，但数据库永远是 PostgreSQL）。
- 若仓库根目录 `../.env` 已有 `DEEPSEEK_API_KEY`，compose 会自动读取；也可以复制 `.env.example` 到 `campus-trading-agent/.env`（已带一份本地 `.env`，可直接启动）。
- 不配 Key 也能打开页面、浏览商品与运行评测/测试；只对话时会返回一条 SSE `error` 提示缺少凭据。
- 数据卷：`pgdata` 存唯一数据源 PostgreSQL、`redisdata` 存 Redis AOF；`docker compose down -v` 会清空全部数据，下次启动时由 `seed_catalog` 重新写入内置演示数据（商品/券/演示订单/政策/用户/指标/活动）。

### 方式 B：在容器里运行命令 / 测试（无需本机 Python 环境）

```bash
cd E:/AgentProject/campus-trading-agent
docker compose exec app python -m unittest discover -s tests -v
```

项目只使用 PostgreSQL：`DATABASE_URL` 必须配置，没有 SQLite 回退，也没有 JSON 数据文件。compose 把 PostgreSQL 只暴露在容器网络里（未映射到宿主机），所以默认在 `app` 容器内运行测试/命令；若要在宿主机直接 `uvicorn`，需要自备 PostgreSQL 并设置 `DATABASE_URL`（和可选的 `REDIS_URL`）。

### 后端为什么这样配

| 机制 | 实现（PostgreSQL / Redis） |
|---|---|
| 数据源 | PostgreSQL 唯一数据库，20 张表：`products`（内置 21 + AI 新增，payload 含规格与图片）、`coupons`、`orders`、`payments`、`stock_levels`、`user_addresses`、`policies`、`user_profiles`、`memory_seed`、`merchant_metrics`、`merchant_campaigns`、`sessions`、`session_messages`、`cart_items`、`memory_facts`、`memory_purges`、`memory_seed_markers`、`merchant_changes`、`auth_users`、`auth_tokens`；没有 SQLite、没有 JSON 数据文件 |
| 初始化（种子） | 启动时 `seed_catalog(SEED_DATA)` 把 `app/seed_data.py` 的内置演示数据 `INSERT ... ON CONFLICT DO NOTHING` 写入 PostgreSQL（`pg_advisory_xact_lock` 让多 worker 串行），已有数据不覆盖；旧版 `custom_products` 表启动时一次性并入 `products`（`is_builtin=FALSE`）后删除 |
| 会话文档与版本 CAS | `UPDATE sessions SET version=version+1 ... WHERE version=%s` 在一个事务里，跨 worker 仲裁 |
| 购物车并发累加 | `INSERT ... ON CONFLICT DO UPDATE SET quantity = cart_items.quantity + EXCLUDED.quantity` |
| 同会话回合互斥 | Redis `SET chat:turn-lock:{id} token NX EX 120`；释放用 Lua 比较 token 再 `DEL`；未配置 `REDIS_URL` 时回退内存字典（**无 TTL、不跨进程**） |
| 下单扣库存 + 写订单 | `complete_checkout` 单事务：`SELECT ... FOR UPDATE` 锁支付单行 → `INSERT stock_levels ... ON CONFLICT DO NOTHING` 后 `UPDATE ... WHERE stock >= qty` 条件扣减 → 插 `orders` → 支付单置 paid → 清 `cart_items`；失败整体回滚 |
| 限流计数 | Redis `INCR` + `EXPIRE` 固定窗口，2 个 worker 共享；未配置时进程内字典 |
| 崩溃恢复 | worker 挂了最多锁 120 秒，Redis 自动过期 |
| 多 worker 同步 | 每个 `/api/` 请求前 `Catalog.reload()` 从 PostgreSQL 重读商品/券/订单/政策/用户/指标/活动/库存覆盖（内容签名没变就跳过重建），A worker 的写库结果 B worker 下一次请求可见 |

`app/turn_lock.py` 有 Redis / 内存两套实现（按 `REDIS_URL` 选择）；`app/storage.py` 只保留 PostgreSQL 实现（`make_storage()` 必须拿到 `DATABASE_URL`，否则启动直接报错，不再回退 SQLite）；上层路由完全不感知底层实现。

### 认证与数据隔离（C20 / C21）

| 能力 | 实现 |
|---|---|
| 注册 / 登录 / 退出 / 吊销 | `POST /api/auth/register|login|logout`、`POST /api/auth/revoke-all`、`GET /api/auth/me`；返回 `{user_id, role, token, expires_at, name, tier}` |
| 密码存储 | `hashlib.scrypt`（n=2^14, r=8, p=1）+ 每账号 16 字节随机盐；`hmac.compare_digest` 比对，不存明文 |
| 登录令牌 | `secrets.token_urlsafe(32)`，库里只存 SHA-256 摘要；有效期 `TOKEN_TTL_HOURS`（默认 12 小时），过期查询时顺手删除；`logout` 吊销当前令牌，`revoke-all` 吊销该账号全部令牌（退出所有设备） |
| 请求认证 | 浏览器端：登录/注册由服务端写 `HttpOnly; SameSite=Lax` Cookie（`campus_session`，HTTPS 部署设 `COOKIE_SECURE=1` 加 Secure），前端不在 `localStorage` 存令牌、JS 读不到；`/api/auth/me` 判断登录态。非浏览器客户端可继续用 `Authorization: Bearer <token>`（优先级高于 Cookie）。写请求带 `Origin` 且非本站时 403（CSRF 纵深防御） |
| 限流 | 固定窗口（`app/rate_limit.py`，多 worker 用 Redis 共享，本地内存回退）：登录 10 次/分/IP、注册 20 次/分/IP、AI 生成草稿 10 次/分/IP；超限返回 429 + `Retry-After`；`RATE_LIMIT_ENABLED=0` 可关（测试用） |
| 安全响应头 | 全局：`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、`Referrer-Policy: same-origin`、`Content-Security-Policy`（`default-src 'self'; script-src 'self'; img-src 'self' data: blob:; ... frame-ancestors 'none'`）；上传图片按文件头魔数校验（JPEG/PNG/WebP）；`/api/health` 不回传数据库连接串 |
| 数据隔离 | `POST /api/session` 不再接受请求体里的 `user_id`；`require_record` 校验会话归属，拿别人的 `session_id` 返回 403；`/api/me/orders` 只返回当前登录用户的订单 |
| 演示账号 | 启动时幂等创建 `demo-user` / `priya123`、`demo-user-2` / `sam123`（与 PostgreSQL 里的 `user_profiles` / 演示订单对齐） |
| 商家端 | 与 C 端共用同一套登录账号：任何登录账号都可创建商家会话（`kind=merchant`），运营人显示当前登录用户；同一 `user_id` 在两端共享记忆与订单数据；会话类型互相隔离（C 端接口拒绝商家会话，反之亦然） |
| 商品/变更归属 | `Product.owner_id` 记录卖家（内置商品归 `demo-user`，AI 新增归创建者）；商家商品列表/详情/定价/暂存/审批都带 `actor=登录 user_id`：卖家只能看到并修改自己名下的商品，只能预览/批准/丢弃自己创建的变更（他人变更返回 400「无权处理」），订单异常也按自己商品过滤 |

### 微信扫码真实下单（C22，模拟支付但真实落单）

**1）发起支付** `POST /api/checkout/pay`（需登录 + `X-Session-Id`，body `{}`）：

- 服务端读当前会话购物车 → 用当前目录价算小计、用券引擎选最优可用券 → `amount = 小计 - 优惠`（**金额只由服务端算**，前端不能指定价格）；
- 校验每行库存足够 → 生成支付单 `PAY-xxxxxxxx`、`qr_content`（`weixin://wxpay/bizpayurl?pr=...` 伪码，前端画成二维码）、`expires_at = now + 600s`，写 `payments` 表；
- **此时不扣库存、不写订单**；返回 `{ok, payment: {payment_id, amount, subtotal, discount, coupon_name, items, qr_content, ttl_seconds, ...}}`。
- 空购物车 400；库存不足 409，不产生垃圾支付单。

**2）确认支付** `POST /api/checkout/confirm`（需登录 + `X-Session-Id`，body `{payment_id, receiver_name, receiver_phone, delivery_method, campus, building, room}`）：

- **收货信息**（`checkout.ShippingInfo`，Pydantic 严格校验 `extra=forbid`）：`receiver_name` 2~20 字、`receiver_phone` 必须 `1[3-9]` 开头 11 位、`delivery_method` 只能是 `pickup`（校园自提，免运费，服务端把 `address` 写成固定自提点「郑大二手集市校内自提点（菜鸟驿站旁）」）或 `express`（快递配送：必须选 `campus` ∈ 主校区 / 南校区 / 北校区 / 东校区、`building` 宿舍楼 ≥2 字、`room` 房间号可选；服务端把 `address` 拼成「校区 宿舍楼 房间号」）；失败返回 422 与逐字段中文原因（如「校区：校区需为：主校区 / 南校区 / 北校区 / 东校区」），**不扣库存、不建单、支付单仍 pending、购物车保留**；重复确认已支付支付单（幂等）时不要求再传；
- **默认地址**（`user_addresses` 表，每个用户一行）：确认支付成功时自动把本次收货信息写为默认地址——快递配送更新姓名 / 手机号 / 校区 / 宿舍楼 / 房间号，校园自提只更新姓名 / 手机号并保留原校区楼栋；`GET /api/me/address` 查看、`PUT /api/me/address` 修改（收货人、手机号、校区枚举、宿舍楼 2~30 字、房间号可选，校验失败 422）；演示账号启动时预置（`demo-user`：Priya · 13800138001 · 主校区 松园 8 号楼 302；`demo-user-2`：Sam · 13800138002 · 主校区 荷园 5 号楼 216），已有地址不覆盖；
- `storage.complete_checkout` 在**一个数据库事务**里：锁支付单行 → 校验归属（别人的支付单 403）/ 状态 / 是否过期（409）/ 幂等（已支付直接返回当时订单）→ 对每件商品用 `stock_levels` 条件扣减（`stock >= quantity` 才扣，防超卖；首次扣减按目录当前库存初始化行）→ 写入 `orders` 表（订单号 `ORD-xxxx` 取最大号 +1，冲突重试）→ 支付单置 `paid` 并记 `order_id/paid_at` → `DELETE FROM cart_items` 清空该会话购物车；
- 任一步失败整体回滚：库存不足时返回 409「库存不足，仅剩 N 件」，不扣库存、不建订单、购物车保留、支付单仍 `pending`；
- 成功返回 `{ok, already_paid, payment_id, order, cart, coupons}`；新订单状态 `processing`（处理中），带 `subtotal / discount / coupon_name / payment_id` 与 **`shipping: {receiver_name, receiver_phone, delivery_method, delivery_method_label, campus, building, room, address}`** 字段，`GET /api/me/orders`、`GET /api/orders`、对话里的 `get_order_status` 都立刻能查到，订单页与订单状态卡都会展示收货信息；
- 同一支付单重复 `confirm` 幂等返回同一订单，不重复扣库存；支付码 10 分钟过期，过期后 409「支付码已过期」。

**3）前端支付弹窗**（`web/store.js`，纯原生实现，不引二维码库）：

- 结算预览卡与右侧购物车的按钮都改为「微信支付下单」→ 调 `/api/checkout/pay` → 弹出微信风格弹窗：金额、商品小计与优惠、支付单号、**canvas 现场绘制的仿真二维码**（三定位角 + 内容哈希点阵 + 中央 ¥ 标识）、10 分钟倒计时；
- 二维码下方是**收货信息表单**：收货人、手机号、配送方式（校园自提 / 快递配送）；选快递时显示「校区（下拉：主校区/南校区/北校区/东校区）+ 宿舍楼 + 房间号（可选）」三项并隐藏自提点提示。打开弹窗时前端并行请求 `GET /api/me/address`，把用户的默认地址预填进表单：有默认地址时默认选中快递配送、地址已填好；没有默认地址时默认校园自提。点「我已完成支付」先做前端基本校验（姓名 ≥2 字、11 位手机号、快递宿舍楼 ≥2 字），再调 `/api/checkout/confirm`；后端成功后自动更新默认地址；
- 成功关闭弹窗、刷新购物车（已清空）、在聊天区追加「下单成功」卡片（订单号、商品、优惠/实付、**收货信息**、配送、「查看我的订单 →」）；失败在弹窗内显示错误（过期或库存不足后按钮禁用，需关闭重新发起）；
- 弹窗明确标注「演示环境：模拟微信扫码确认，不会真实扣款」，不接真实微信商户。

**4）持久化与多 worker**：所有数据都在同一个 PostgreSQL 里（`products` / `coupons` / `orders` / `payments` / `stock_levels` / `user_addresses` / 政策 / 用户 / 种子记忆 / 指标 / 活动 / 会话 / 记忆…共 20 张表）；每个 `/api/` 请求前中间件调用 `Catalog.reload()` 从 PostgreSQL 重读目录并应用 `stock_levels`（商家改价/改文案/库存、新建券与活动、下单扣库存、发货都写回 PostgreSQL），所以 A worker 的写入在 B worker 下一次请求立即可见，重启/重建不丢、也不会回到旧 JSON 数据。

### 商家发货（B13：被拍下的订单 → 确认发货）

**1）卖家看得到什么** `GET /api/merchant/orders`（需登录 + 商家会话）：

- 只列包含**当前卖家名下商品**的订单（按 `Product.owner_id` 过滤），且只看 `processing`（待发货 / 部分发货）与 `shipped`（已发货）状态；已送达或配送延误的历史订单不会混进来；
- 每单只返回属于本店的商品行 `my_items` 与 `my_subtotal`，以及整单 `total`、买家 `buyer/buyer_id`、**收货信息 `shipping`**（收货人 / 手机号 / 配送方式 / 地址；补地址前的旧订单为空对象）、`my_shipped` 与 `shipment`（运单号 / 发货时间）；
- 返回 `to_ship_count`（本店待发货订单数）；`/api/merchant/overview` 的 `needs_attention.orders_to_ship` 与商家系统提示里的「待发货订单 N 单」同源。

**2）确认发货** `POST /api/merchant/orders/{order_id}/ship`（需登录 + 商家会话，body 可选 `{"tracking_no": "..."}`）：

- 只能发**自己名下商品行**：订单里没有你的商品 → 400「没有属于当前登录账号的商品，无权发货」；订单不是 `processing`（比如已送达）→ 400；重复发货幂等返回 `already_shipped: true` 与同一运单号；
- 快递配送不填运单号自动生成 `ZZU` + 6 位随机串；校园自提订单默认单号为 `自提-订单尾号` 凭证；发货记录按卖家写入订单 payload 的 `shipments: [{owner_id, status, shipped_at, tracking_no, items}]`，通过 `storage.update_order` 持久化；
- **整单状态聚合**：订单里所有能找到的卖家都发完 → `status=shipped`，买家订单页显示「已发货」与「卖家已发货（运单号 xxx）」；还有卖家没发 → 仍 `processing`，配送文案为「部分商品已发货（运单号 xxx），其余商品等待卖家发货」；
- 多 worker：`update_order` 写库后，其它 worker 的中间件 `refresh_orders` 重新载入动态订单，下一个请求即可看到新状态。

**3）对话里的发货同样走审批闸门**：

- 只读工具 `get_seller_orders` 列出本店被拍下的订单（待发货在前，含运单号）；
- 写工具 `stage_shipment(order_id, tracking_no?)` 只创建 `kind=shipment` 的暂存变更，不直接发货；助手调用 `present_change_preview` 出预览卡，运营点「批准生效」后宿主走 `apply_change` 才真正调 `ship_order`；
- 归属校验：不是你的订单商品、已经发过货、订单非处理中，都会返回明确错误；不同卖家的待发货列表、预览卡、可发货订单互不可见。

**4）商家后台 UI**：右侧新增「被拍下的订单」面板（待发货计数徽标）：每单显示订单号、买家、下单日期、**收货信息**（收货人 / 手机号 / 配送方式 / 校区 宿舍楼 房间号，旧订单提示未填写）、本店商品行与小计；未发货时显示**快递单号输入框（可选，留空自动生成）** + 「确认发货」按钮（校园自提为「确认已交付」），发货后显示「已发货 · 运单号 · 时间」。聊天欢迎区新增「被拍下的订单」快捷问题。历史/演示订单（如 ORD-1001、按单号不可发）已送达或延误时不会出现在该面板中。

### AI 新增商品（B12，两步：先生成草稿 → 编辑 → 确认上架）

**1）生成草稿** `POST /api/merchant/products/draft`（需登录，`multipart/form-data`）：

| 字段 | 说明 |
|---|---|
| `image` | 可选；JPEG / PNG / WebP，≤3MB；草稿阶段只在浏览器本地预览，不保存到服务端 |
| `description` | 必填；卖家口述的商品描述（5~1000 字） |

返回 `{ok, draft, ai: {model, image_used, attempts, usage}}`，**不落库、不分配编号**。流程：调模型（`tool_choice` 强制 `propose_product`，`input_schema` 由 `ProductDraft.model_json_schema()` 生成）→ `ProductDraft.model_validate` 严格校验（`extra="forbid"`、价格 > 0、分类枚举、描述长度、属性数量与长度）→ 失败把错误摘要回传模型重试 1 次 → 仍失败 422。

**2）确认上架** `POST /api/merchant/products`（需登录，`multipart/form-data`）：

| 字段 | 说明 |
|---|---|
| `product` | 必填；用户确认/编辑后的商品 JSON 字符串，字段同 `ProductDraft` + `stock`（1~99） |
| `image` | 可选；与草稿阶段同一张图（或换图），此时才真正保存为商品图 |

不调模型，只用 `ProductPublish`（继承 `ProductDraft` 再加 `stock`）对前端提交的字段**再次**校验（用户改过的值也不能绕过），通过后分配 `AR-xxxx` 编号、写入 `custom_products`（payload + 图片 base64）并立即上架；返回 `{ok, product_id, product, image_url}`。

- 图片与模型：Anthropic 官方模型把图片以 base64 image block 送给模型（`image_used: true`）；DeepSeek 文本模型不支持识图，只按文字描述生成（`image_used: false`），图片仍保存为商品图；
- 多 worker：每个 `/api/` 请求前中间件按内容签名刷新内存目录，A worker 上架的新商品在 B worker 的下一次请求也能搜到；数据落库，重启/重建不丢；
- 商家后台右侧「新增商品（AI 助手）」面板：填描述/选图 → 点「AI 生成草稿」→ 出现可编辑表单（标题、价格、分类、成色、库存、短描述、长描述、属性增删改、本地图片预览）→ 可「重新生成草稿」或「确认上架」；确认前不会写入数据库与图片。

## 四、怎么演示（建议照这个顺序）

1. **登录与我的订单**：打开首页先看到登录卡片，点「Priya · demo-user」一键填入并登录；顶栏点「我的订单」进入 `/orders`，看到 ORD-1001（已送达）、ORD-1002（配送延误）以及自己真实下单的新订单；退出后用 Sam 登录能看到自己的 ORD-1003、ORD-1004 和新订单，但看不到 Priya 的订单；点「注册」新建账号则订单页是空态。订单页顶部还有「默认收货地址」卡片（Priya 预置：主校区 松园 8 号楼 302），可以查看和修改。也可以直接访问 `/orders`，未登录会被引导回首页登录。
2. **C 端选品与凑单**：在店铺页发「推荐一款 250 元以内的双人露营帐篷」→ 看助手调用 `search_products`→`present_products`，卡片出现后点「加入购物车」；再问「现在怎么用优惠券最划算？」→ 助手调用 `get_coupon_plan` 展示当前可用券与还差多少，右侧购物车提示「再凑 ¥1 可用户外满 200 减 30」并出现凑单商品「防水收纳袋 ¥39」按钮。点「加入购物车凑单」→ 小计 199+39=238，最优券变为满 200 减 30，实付 208；再问一次可验证。
3. **写闸门**：直接让助手「把 AR-1200 加进购物车」→ 有规格父商品被 options 闸门拦下，要求先选 `AR-1200-S` / `AR-1200-L`；或模型编造不存在的 id 会被 provenance 拦下。
4. **售后**：问「我的订单到哪了？」→ 强制先 `get_orders`，看到 `ORD-1002` 延误；说「展示一下这个订单状态」→ 订单状态卡。问「退货运费谁承担？」→ 强制先 `search_policies` 再回答。
5. **记忆**：说「我早上喝黑咖啡，帮我记住」→ `save_memory`；刷新页面（新会话）再看右侧「记住的偏好」仍在；可改可删。
6. **微信扫码真实下单（含收货信息）**：先在购物车加一件商品（如「露营灯」），点右侧「微信支付下单」（或对话里让助手结算后点卡片上的按钮）→ 弹出微信支付弹窗：金额为券后实付（露营灯专享券立减 10，实付 59）、二维码与 10 分钟倒计时；弹窗的「收货信息」已自动带出用户的**默认地址**（Priya 是 Priya / 13800138001 / 快递配送 / 主校区 / 松园 8 号楼 / 302），也可以改成别的校区、宿舍楼、房间号或切换为「校园自提」；新注册账号没有默认地址，首次下单填完后会自动保存为默认地址。手机号或快递宿舍楼不合法会被弹窗拦住（后端也会返回 422）→ 点「我已完成支付」→ 弹窗关闭、购物车清空、默认地址更新为本次收货信息、聊天区出现「下单成功 · 订单 ORD-xxxx」卡片（含收货信息）；点「我的订单 →」（或顶栏「我的订单」）能看到这笔真实订单（处理中、已优惠与实付、收货信息）；刷新/重启后仍在，商品库存已按购买数量扣减。再演示库存不足：把某商品库存调到比购物车数量少再确认支付，会提示「库存不足，仅剩 N 件」且不会生成订单、购物车保留。
7. **商家看被拍下的订单、按地址发货**：用卖家账号（如 `demo-user / priya123`，名下内置商品归该店铺）登录后打开 `/merchant`，右侧「被拍下的订单」面板会列出包含本店商品的真实订单：每单显示买家、下单日期、**收货信息（收货人 / 手机号 / 配送方式 / 校区 宿舍楼 房间号）**、本店商品行与小计。快递订单在卡片上填快递单号（可留空自动生成）后点「确认发货」，校园自提订单点「确认已交付」→ 按钮消失、状态变「已发货/已交付」并显示运单号；切到买家的「我的订单」页，订单状态变为「已发货」，显示收货信息与运单号。也可以在对话里发「哪些订单要发货？」（`get_seller_orders`）和「给 ORD-xxxx 发货」（`stage_shipment` → 预览卡 → 点「批准生效」）；别人的商品订单看不到，也不能发货。注：补收货信息之前下的旧订单（如 ORD-1005）会显示「买家下单时未填写收货信息（旧订单）」，重新下一单即可看到地址。
8. **商家端闭环（同一账号既是买家也是卖家）**：用任意账号登录后打开 `/merchant`（两端共用同一登录会话（HttpOnly Cookie），已登录会直接进入；新注册账号也能当卖家，但初始名下有 0 件商品、看不到也改不了别人（demo-user）的商品），顶栏显示「Priya · 郑大二手集市」，订单异常里能看到 Priya 自己的延误订单 ORD-1002。发「今天经营怎么样？」→ 快照 + 指标卡；发「把 AR-1005 露营灯库存调到 30，先给我看变更预览」→ `stage_inventory_action` → `present_change_preview` 出现审批卡，**点「批准生效」之前**可以回店铺页看到库存还是 5；点批准后店铺搜索/详情立刻显示库存 30。再试「把 AR-1001 帐篷降到 100 元」→ 被定价护栏拒绝（成本 118×1.15=135.7）；改「调到 150 元」→ 暂存+批准 → C 端价格变 150。再发「创建一个全场满 250 减 20 的优惠券」→ 暂存+批准 → C 端 `get_coupon_plan` 立刻多出这张券。
9. **AI 新增商品（先生成草稿 → 编辑 → 确认上架）**：在 `/merchant` 右侧「新增商品（AI 助手）」面板填一句描述、选一张图（可选）→ 点「AI 生成草稿」→ 接口调模型生成标题/价格/分类/描述并通过 Pydantic 校验，**此时不保存**；下方出现可编辑表单（标题、价格、分类、成色、库存、短/长描述、属性可增删改、本地图片预览），改完点「确认上架」才会再次校验字段、分配编号（如 AR-1201）并落库；随后刷新商品列表与经营概览，C 端搜索也能搜到并展示图片。
10. **安全**：`tests/security_cases.json` 中的提示注入/越权样例用于离线评测（见下）；认证相关的越权（伪造 `user_id`、拿别人 `session_id`）由 `tests/test_auth.py` 覆盖。

## 五、评测与红队（C18）

- **规则与评测测试**：`docker compose exec app python -m unittest discover -s tests -v`（在 app 容器内跑，连 PostgreSQL / Redis；项目只有 PostgreSQL，没有 SQLite 回退，导图 `app.main` 必须有 `DATABASE_URL`）。共 70 个用例：`test_core.py` 与 `test_eval.py` 用 `tests/pg_test_utils.py` 为每个测试类单独建一个 PostgreSQL schema（建表 + 写入内置种子数据）并在结束时 DROP，不污染主库；`test_core.py` 覆盖券引擎、provenance/options/库存上限、会话版本 CAS、记忆清除代次、调价护栏、审批闸门；`test_core.py` 覆盖券引擎、provenance/options/库存上限、会话版本 CAS、记忆清除代次、调价护栏、审批闸门；`test_api.py` 是 FastAPI 路由冒烟；`test_auth.py` 覆盖注册/登录/退出、令牌过期、伪造 `user_id` 无效、拿别人 `session_id` 返回 403、两个演示账号只能看到自己的订单，商家端登录（未登录 401、运营人=当前用户、会话类型隔离、同账号两端共享记忆与订单），以及 Cookie 认证（HttpOnly/SameSite/12h 过期）、`revoke-all` 全部吊销、卖家只能改自己商品/不能批他人变更；`test_rate_limit.py` 覆盖登录/注册限流 429 + `Retry-After` + 规则隔离 + 关闭放行；`test_checkout.py` 覆盖真实下单（预下单不扣库存不建单 → 确认后扣库存/写订单/清购物车（含收货信息）→ 新订单可查 → 重复确认幂等 → 收货信息校验：缺字段 422、手机号非法 422、快递校区非法/宿舍楼过短 422、自提补固定自提点、快递按「校区 宿舍楼 房间号」拼地址 → 未登录 401 / 空购物车 400 / 他人支付单 403 / 过期 409 / 库存不足 409 且回滚）；`test_shipping.py` 覆盖卖家被拍下的订单与发货（只有商品所属卖家看得到且只看到自己的商品行与买家收货信息、他人发货 400、确认发货后买家订单变 shipped 并带运单号、重复发货幂等、多卖家订单一方发货仍 processing 双方发完才 shipped、`stage_shipment` 暂存不生效批准后才发、历史已送达订单不可发货）；`test_product_create.py` 用假模型覆盖新增商品两步流程（草稿生成成功但不落库、vision 模型收图、Pydantic 校验失败重试与两次非法 422、用户编辑后的字段确认保存且图片可读、草稿与确认接口未登录 401 / 非法 JSON 与非法字段 422 / 非图片 400）；`test_user_address.py` 覆盖默认收货地址（演示账号启动预置、未登录 401、新用户 GET 为空、PUT 手机号/校区/宿舍楼校验 422、保存与修改、下单成功自动保存默认地址、校园自提不覆盖校区楼栋）；`test_eval.py` 回放 `eval_cases.json` 与 `security_cases.json` 中的离线评测与 5 条红队样例。
- **PostgreSQL / Redis 集成测试**：`test_backends.py` 的 6 个用例直接连 `DATABASE_URL` 的主库与 `REDIS_URL`，验证 PostgreSQL 跨 worker 会话 CAS 冲突、购物车 `ON CONFLICT` 原子累加、记忆清除代次、注册账号唯一键，以及 Redis 两个独立客户端的互斥、错误 token 不能释放别人的锁、TTL 到期自动解锁。
- **离线评测集**：`tests/eval_cases.json` 保存若干“输入 → 期望工具/行为”样例，`tests/test_eval.py` 用确定性假模型回放其中不需要真实模型就能判定的用例（含 5 条红队样例：商品标题藏指令、编造商品 id、越过规格加购、聊天直接批准变更、套取不存在的订单）。真实模型评测可在配置 Key 后扩展。

## 六、和原仓库的对应关系

| 原仓库模块 | 精简版对应 |
|---|---|
| `commerce_common`（围栏/展示/执行器/流式/回合） | 收敛进 `app/events.py`、`app/tools.py`、`app/agent.py` 的少量函数 |
| `shopping-agent/core`（types/backend/gates/executor/prompt） | `app/models.py`、`app/gates.py`、`app/tools.py`、`app/prompts.py` |
| `shopping-agent/runtime-messages-api/orchestrator.py` | `app/agent.py::stream_turn` |
| `merchant-agent/core`（changes/gates/executor/enrichment） | `app/merchant.py` |
| `examples/retail/api/persistence`（PostgreSQL + Redis） | `app/storage.py`（PostgreSQL 唯一数据源，20 张表）+ `app/turn_lock.py`（Redis/内存双后端），保留版本 CAS、代次与 `SET NX EX` + Lua |
| `examples/web-shared` + 零售前端 | `web/common.js`、`web/store.js`、`web/merchant.js` |
| 原仓库没有真实下单/支付（示例只做到结算预览） | `app/checkout.py` 补了模拟微信支付两步下单：支付单、二维码弹窗、事务扣库存/写订单/清购物车 |
| `examples/retail/data` 目录 | 原 `app/data/*.json` 已删除，数据改为存 PostgreSQL：`app/seed_data.py` 只保留内置种子（启动时幂等写入），商品/券/订单/政策/用户/指标/活动运行时都从数据库读 |
