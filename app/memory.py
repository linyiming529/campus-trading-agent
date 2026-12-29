"""长期记忆：读写、注入与回合后异步提取（带清除代次，防止删掉的旧事实被写回）。"""

# 中文导读（长期记忆）：
# - 注入：每轮聊天前 prompts.py 把该用户事实拼进系统提示「长期记忆」段。
# - 工具：save_memory / recall_memories 由模型按需调用；/api/memory 允许前端查看、修改、删除。
# - 自动提取：每轮回复成功结束后，后台再调一次模型从对话提取值得记住的事实（extract_facts）。
# - 清除代次：clear_memory 会递增 purge generation；若提取过程中用户清过记忆，这次提取结果直接丢弃，
#   防止「刚删掉又被后台写回来」。

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Any

from .catalog import Catalog, tokenize
from .storage import Storage

logger = logging.getLogger(__name__)

# 事实类别白名单：不是这四类的一律归为 preference。
_ALLOWED_CATEGORIES = {"preference", "profile", "constraint", "context"}


def _today() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# 写一条事实：先裁剪 key(60)/value(300) 并校验非空，再按 (subject_id, key) upsert。
def save_fact(
    storage: Storage,
    subject_id: str,
    session_id: str | None,
    key: str,
    value: str,
    category: str = "preference",
) -> dict[str, Any]:
    key = str(key or "").strip()[:60]
    value = str(value or "").strip()[:300]
    if not key or not value:
        return {"ok": False, "error": "记忆的 key 与 value 不能为空。"}
    if category not in _ALLOWED_CATEGORIES:
        category = "preference"
    fact = {
        "key": key,
        "value": value,
        "category": category,
        "updated_at": _today(),
        "source_session_id": session_id,
    }
    storage.upsert_fact(subject_id, fact)
    return {"ok": True, "fact": fact}


# 回忆：空查询返回最近 5 条；带查询时按关键词命中数排序，没命中回退到最近 5 条。
def recall_facts(storage: Storage, subject_id: str, query: str = "", limit: int = 5) -> list[dict[str, Any]]:
    facts = storage.get_facts(subject_id)
    if not query.strip():
        return facts[:limit]
    tokens = tokenize(query)
    scored: list[tuple[int, dict[str, Any]]] = []
    for fact in facts:
        text = f"{fact['key']} {fact['value']} {fact['category']}".lower()
        score = sum(1 for token in tokens if token in text)
        if score:
            scored.append((score, fact))
    scored.sort(key=lambda item: (-item[0], item[1]["key"]))
    return [fact for _, fact in scored[:limit]] or facts[:limit]


# 把对话历史压缩成文本：只取最近 8 条，工具调用只记录工具名，最后截取尾部 4000 字。
def _transcript(messages: list[dict[str, Any]], max_chars: int = 4000) -> str:
    parts: list[str] = []
    for message in messages[-8:]:
        content = message.get("content")
        if isinstance(content, str):
            text = content
        else:
            chunks = []
            for block in content or []:
                if block.get("type") == "text":
                    chunks.append(block.get("text", ""))
                elif block.get("type") == "tool_use":
                    chunks.append(f"[调用工具 {block.get('name')}]")
            text = " ".join(chunks)
        role = "顾客" if message.get("role") == "user" else "助手"
        parts.append(f"{role}: {text}")
    return "\n".join(parts)[-max_chars:]


# 解析模型输出：允许前后有解释文字，只抠出第一个 JSON 数组；非法结构/非 JSON 一律返回空。
def _parse_facts(raw: str) -> list[dict[str, Any]]:
    match = re.search(r"\[[\s\S]*\]", raw)
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except Exception:
        return []
    facts: list[dict[str, Any]] = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key", "")).strip()[:60]
        value = str(item.get("value", "")).strip()[:300]
        category = str(item.get("category", "preference"))
        if key and value:
            if category not in _ALLOWED_CATEGORIES:
                category = "preference"
            facts.append({"key": key, "value": value, "category": category})
    return facts[:5]


# 回合后后台提取：记录代次 → 调模型要 JSON → 解析 → 检查代次/会话是否还在 → 逐条落库。
async def extract_facts(
    client: Any,
    model: str,
    is_deepseek: bool,
    storage: Storage,
    user_id: str,
    session_id: str,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """回合结束后台再调一次模型，从对话中提取值得长期记住的偏好；失败不影响回复。"""
    if client is None or not messages:
        return []
    # 先记下当前清除代次，用于检测提取期间用户是否清空过记忆。
    before_generation = storage.purge_generation(user_id)
    prompt = (
        "你是记忆提取器。从下面的购物对话中提取顾客明确表达、跨会话有用的个人事实"
        "（偏好、家庭成员、预算、尺码、饮食限制等）。只输出 JSON 数组，元素形如 "
        '{"key":"英文小写下划线键","value":"简短中文事实","category":"preference"}；'
        "没有可记的就输出 []。不要保存一次性购物车内容或商品编号。\n\n"
        + _transcript(messages)
    )
    try:
        kwargs: dict[str, Any] = {
            "model": model,
            "max_tokens": 300,
            "system": "只输出 JSON，不要解释。",
            "messages": [{"role": "user", "content": prompt}],
        }
        # DeepSeek 思考模式下 max_tokens 可能被 reasoning 吃掉，所以关闭 thinking。
        if is_deepseek:
            kwargs["thinking"] = {"type": "disabled"}
        response = await client.messages.create(**kwargs)
        raw = "".join(getattr(block, "text", "") for block in response.content)
        facts = _parse_facts(raw)
    except Exception:  # 提取失败不影响主流程
        logger.exception("memory extraction failed")
        return []
    # 提取期间如果用户清空了记忆，丢弃这次结果，避免「删了又回来」。
    # 代次变了 = 用户刚清空过记忆 → 丢弃本次提取结果。
    if storage.purge_generation(user_id) != before_generation:
        return []
    if not storage.session_exists(session_id):
        return []
    written: list[dict[str, Any]] = []
    for fact in facts:
        save_fact(storage, user_id, session_id, fact["key"], fact["value"], fact["category"])
        written.append(fact)
    return written


# 给系统提示用：最多展示 12 条（key: value（category））。
def memory_context(facts: list[dict[str, Any]]) -> str:
    if not facts:
        return "（暂无已保存的长期记忆）"
    return "\n".join(f"- {fact['key']}: {fact['value']}（{fact['category']}）" for fact in facts[:12])
