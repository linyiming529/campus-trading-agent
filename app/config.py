"""运行配置：路径、模型提供方（DeepSeek / Anthropic）、PostgreSQL 与 Redis 地址。

只需要环境变量，不依赖外部配置文件；会自动读取项目根目录 campus-trading-agent/.env
以及上一级目录 .env 作为兜底。
"""

# 中文导读：
# - 这是整个后端唯一的「配置入口」：路径、模型提供商判断、后端选择、限额常量都从这里读。
# - 模型二选一：配置了 DEEPSEEK_API_KEY 就走 DeepSeek 的 Anthropic 兼容端点（默认 deepseek-flash，
#   调用时关闭 thinking）；否则走 Anthropic 官方（默认 claude-sonnet-5-5）。
# - 存储二选一：配置了 DATABASE_URL 就走 PostgreSQL（跨进程共享会话、CAS 版本与购物车原子累加），
#   否则回退本地 SQLite 文件；配置了 REDIS_URL 就用 Redis 分布式回合锁，否则回退单进程内存锁。
#   docker-compose.yml 会注入这两个变量，所以容器里默认就是 postgres + redis 的生产式组合。
# - .env 加载顺序：系统环境变量 > 项目根 .env > 上一级目录 .env（已存在的变量不会被覆盖）。

from __future__ import annotations

import os
from pathlib import Path

from anthropic import AsyncAnthropic

try:  # python-dotenv 可选：没有安装时仍可用系统环境变量
    from dotenv import load_dotenv
except Exception:  # pragma: no cover - 仅作为可选增强
    def load_dotenv(*_: object, **__: object) -> bool:
        return False

# 路径常量：BASE_DIR = app/，PROJECT_DIR = 项目根，DATA_DIR/SKILLS_DIR/WEB_DIR 各自指向数据、技能与前端。
BASE_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BASE_DIR.parent
DATA_DIR = BASE_DIR / "data"
SKILLS_DIR = BASE_DIR / "skills"
WEB_DIR = PROJECT_DIR / "web"
# 放在模块级加载一次：环境里已有的变量优先，不覆盖；两处 .env 依次兜底。
# 必须早于下面所有 os.environ.get，否则 .env 里写的路径/连接串读不到。
load_dotenv(PROJECT_DIR / ".env")
load_dotenv(PROJECT_DIR.parent / ".env")

# SQLite 回退位置可用 APP_DB_PATH 覆盖；Docker 里设为 /data/campus_trading.db（见 docker-compose.yml）。
DB_PATH = Path(os.environ.get("APP_DB_PATH", str(PROJECT_DIR / "campus_trading.db")))

# DeepSeek 的 Anthropic 兼容端点地址（可用 DEEPSEEK_BASE_URL 覆盖）。
DEEPSEEK_BASE_URL = "https://api.deepseek.com/anthropic"
# 运行限额：模型最多循环 5 轮（每轮一次「模型→工具」）；单件商品最多 24 件；购物车最多 50 行。
MAX_TOOL_ROUNDS = 5
MAX_QUANTITY_PER_ITEM = 24
MAX_CART_LINES = 50
TURN_LOCK_WAIT_TEXT = "该会话已有一条回复正在生成，请等待其完成。"
# 回合锁 TTL：worker 崩溃后最多锁住会话 120 秒，到期由 Redis 自动释放。
TURN_LOCK_TTL_SECONDS = 120
# Redis 锁键前缀，与上游 commerce-agents 的 RedisTurnLock 保持一致。
TURN_LOCK_PREFIX = "chat:turn-lock:"


def database_url() -> str:
    """PostgreSQL 连接串；为空表示回退 SQLite。"""
    return os.environ.get("DATABASE_URL", "").strip()


def redis_url() -> str:
    """Redis 连接串；为空表示回退单进程内存锁。"""
    return os.environ.get("REDIS_URL", "").strip()


# 登录令牌有效期（小时）：默认 12 小时，缩短令牌泄露窗口；可用 TOKEN_TTL_HOURS 覆盖。
TOKEN_TTL_HOURS = int(os.environ.get("TOKEN_TTL_HOURS", "12"))
# 部署在 HTTPS 后面时设 COOKIE_SECURE=1：会话 Cookie 带 Secure，只走加密连接。
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0").strip().lower() in {"1", "true", "yes", "on"}


def rate_limit_enabled() -> bool:
    """是否开启登录/注册/AI 草稿限流；测试或压测可设 RATE_LIMIT_ENABLED=0 关闭。"""
    return os.environ.get("RATE_LIMIT_ENABLED", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


# DeepSeek 判定：有 DEEPSEEK_API_KEY，或 ANTHROPIC_BASE_URL 中包含 deepseek（走网关转发的情况）。
def using_deepseek() -> bool:
    """是否为 DeepSeek 的 Anthropic 兼容端点。"""
    return bool(os.environ.get("DEEPSEEK_API_KEY")) or "deepseek" in os.environ.get(
        "ANTHROPIC_BASE_URL", ""
    ).lower()


# 当前模型名：可用 DEEPSEEK_MODEL / ANTHROPIC_MODEL 覆盖默认值。
def model_name() -> str:
    if using_deepseek():
        return os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    return os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")


def make_client() -> AsyncAnthropic | None:
    """构造模型客户端；没有配置任何凭据时返回 None，由调用方给出友好提示。"""
    # 优先 DeepSeek：AsyncAnthropic 指向它的 Anthropic 兼容端点。
    deepseek_key = os.environ.get("DEEPSEEK_API_KEY")
    if deepseek_key:
        return AsyncAnthropic(
            api_key=deepseek_key,
            base_url=os.environ.get("DEEPSEEK_BASE_URL", DEEPSEEK_BASE_URL),
            timeout=90.0,
            # 重试统一由 agent._create_message_with_retry 控制，避免 SDK 内部重试与业务重试叠加导致等待过久。
            max_retries=0,
        )
    # 未配 DeepSeek 时退回 Anthropic 官方；两者都没配返回 None，聊天接口会回一条 SSE error 提示而不是崩溃。
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_BASE_URL"):
        return AsyncAnthropic(timeout=90.0, max_retries=0)
    return None
