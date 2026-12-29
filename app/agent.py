"""通用 Agent 回合循环：调模型 → 执行工具 → 把结果喂回模型 → 产出 SSE 事件。

为保持精简，模型调用使用非流式 `messages.create`：每轮工具调用与最终文本会立刻作为
SSE 事件推给前端（前端看到工具进度与逐轮输出）。要改成逐 token 流式，只需替换这里的
调用方式并继续 emit text_delta 即可。
"""

# 中文导读（通用 Agent 回合循环）：
# - 入口 stream_turn：一边产出 SSE 事件（text_delta/tool_call/tool_result/ui/error/turn_complete），
#   一边把助手回复与工具结果直接追加进 messages（调用方传入的是会话里的同一个列表，流结束后随会话落库）。
# - 每一轮：组装请求（system + tools + 历史）→ 选 tool_choice（首轮可被 grounding 强制，最后一轮禁止工具）
#   → 调模型 → 解析文本与 tool_use → 有工具就执行并追加 tool_result 进入下一轮。
# - 非流式调用 messages.create：模型整条回复返回后再拆成多个事件发给前端；要逐 token 流式只需替换调用方式。
# - DeepSeek 兼容：每轮强制 thinking disabled（否则与 tool_choice 强制/非思考模式冲突）。

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import anthropic

from . import config
from .events import error_event

logger = logging.getLogger(__name__)

Executor = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]

# 模型连接失败时的重试等待（秒）：最多重试 4 次（共 5 次尝试），用于扛住本地代理/网络造成的短暂断连。
# 只对连接/超时类错误重试；401/400 等业务错误不重试，避免无意义等待。
MODEL_RETRY_DELAYS = (0.8, 1.5, 2.5, 4.0)

# 强制接地关键词：命中政策词 → 首轮必须 search_policies。
POLICY_TERMS = ("退货", "退款", "换货", "保修", "质保", "运费", "配送费", "政策", "会员", "取消", "退")
# 命中订单/物流词 → 首轮必须 get_orders。
ORDER_TERMS = ("订单", "物流", "快递", "发货", "到哪", "签收", "送达", "延迟", "延误")
# 匹配消息中形如 AR-1001 的商品 id，用于检查是否引用了本会话没见过的商品。
PRODUCT_ID_RE = re.compile(r"\b(AR-\d{3,4})\b", re.IGNORECASE)
# 商家端接地关键词：问经营/销售/指标 → 首轮必须 get_business_snapshot。
MERCHANT_SNAPSHOT_TERMS = ("销售", "营收", "经营", "表现", "指标", "数据", "业绩", "趋势", "今天怎么样")


# 决定首轮强制调用哪个只读工具：优先级 政策 > 订单 > 未见过商品 id；返回 None 表示不强制。
def shopping_first_tool(text: str, seen_products: dict[str, Any]) -> str | None:
    """强制接地：首轮对政策/订单/未见过商品 ID 强制调用对应只读工具。"""
    # 出现政策类词：先查政策原文，避免模型凭记忆瞎答。
    if any(term in text for term in POLICY_TERMS):
        return "search_policies"
    if any(term in text for term in ORDER_TERMS):
        return "get_orders"
    # 消息里提到本会话未搜索/展示过的商品 id：强制先拉详情（会写入 seen_products）。
    for match in PRODUCT_ID_RE.findall(text):
        if match.upper() not in {pid.upper() for pid in seen_products}:
            return "get_product_details"
    return None


# 商家端首轮强制读快照，保证谈经营数字前先拿到真实数据。
def merchant_first_tool(text: str) -> str | None:
    if any(term in text for term in MERCHANT_SNAPSHOT_TERMS):
        return "get_business_snapshot"
    return None


# 发给模型前清洗历史：只保留 Anthropic Messages API 认识的 text / tool_use / tool_result 三种块。
async def _create_message_with_retry(client: Any, request: dict[str, Any]) -> Any:
    """调用模型；遇到网络连接/超时错误自动重试，其余异常直接抛出。

    DeepSeek 经本地代理时偶尔会在 TLS 握手或响应前断开（httpx.ConnectError → APIConnectionError），
    这类错误重试通常就能成功。底层 SDK 的 max_retries 已在 config.make_client 里设为 0，
    所有重试统一由这里控制（带日志与退避）。
    """
    last_error: Exception | None = None
    total_attempts = len(MODEL_RETRY_DELAYS) + 1
    for attempt in range(1, total_attempts + 1):
        try:
            return await client.messages.create(**request)
        except (anthropic.APIConnectionError, anthropic.APITimeoutError) as exc:
            last_error = exc
            if attempt >= total_attempts:
                break
            delay = MODEL_RETRY_DELAYS[attempt - 1]
            logger.warning(
                "模型连接失败（第 %s/%s 次）：%s，%.1f 秒后重试",
                attempt,
                total_attempts,
                exc,
                delay,
            )
            await asyncio.sleep(delay)
    assert last_error is not None
    raise last_error


def _api_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只把 API 认识的字段转发给模型，防御历史里混进缓存字段。"""
    cleaned: list[dict[str, Any]] = []
    # 逐条消息重建 content：去掉可能混进历史的缓存字段，防止 API 报未知字段错误。
    for message in messages:
        content = message.get("content")
        if isinstance(content, str):
            cleaned.append({"role": message["role"], "content": content})
            continue
        blocks: list[dict[str, Any]] = []
        for block in content or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                blocks.append({"type": "text", "text": block.get("text", "")})
            elif kind == "tool_use":
                blocks.append(
                    {
                        "type": "tool_use",
                        "id": block.get("id"),
                        "name": block.get("name"),
                        "input": block.get("input") or {},
                    }
                )
            elif kind == "tool_result":
                item = {
                    "type": "tool_result",
                    "tool_use_id": block.get("tool_use_id"),
                    "content": block.get("content", ""),
                }
                if block.get("is_error"):
                    item["is_error"] = True
                blocks.append(item)
        cleaned.append({"role": message["role"], "content": blocks})
    return cleaned


# 主循环；tools 是工具 Schema 列表，executor 是异步执行函数 (name, args) → outcome。
async def stream_turn(
    *,
    client: Any,
    model: str,
    is_deepseek: bool,
    system: str,
    tools: list[dict[str, Any]],
    messages: list[dict[str, Any]],
    executor: Executor,
    first_tool: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """跑一轮对话。`messages` 会被原地追加助手消息与工具结果，方便宿主保存历史。"""
    # 没有模型凭据：发 error + turn_complete(error) 后直接结束，前端能正常收尾。
    started = time.monotonic()
    if client is None:
        yield error_event(
            "未配置模型凭据：请在 campus-trading-agent/.env 中设置 DEEPSEEK_API_KEY 或 ANTHROPIC_API_KEY 后重启 API。"
        )
        yield {
            "type": "turn_complete",
            "data": {"stop_reason": "error", "usage": {}, "elapsed_ms": 0},
        }
        return

    usage_in = 0
    usage_out = 0
    stop_reason = "end_turn"

    # 最多 MAX_TOOL_ROUNDS+1 轮：前 5 轮允许调工具，最后一轮只允许文字收尾。
    for round_index in range(config.MAX_TOOL_ROUNDS + 1):
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": 1200,
            "system": system,
            "tools": tools,
            "messages": _api_messages(messages),
        }
        # tool_choice 策略：首轮可强制指定只读工具（grounding）→ 最后一轮 none 逼模型直接作答 → 其余 auto。
        if first_tool and round_index == 0:
            request["tool_choice"] = {"type": "tool", "name": first_tool}
        elif round_index == config.MAX_TOOL_ROUNDS:
            request["tool_choice"] = {"type": "none"}
        else:
            request["tool_choice"] = {"type": "auto"}
        # DeepSeek 只有非思考模式才支持强制 tool_choice，所以每次调用都显式关闭 thinking。
        if is_deepseek:
            request["thinking"] = {"type": "disabled"}

        try:
            # 非流式调用（带连接失败自动重试）：等整条回复返回后再统一解析成事件。
            response = await _create_message_with_retry(client, request)
        except anthropic.APIConnectionError as exc:
            # 已重试多次仍连不上：给用户明确、可操作的提示；详细信息只进日志。
            logger.exception("model call failed after retries")
            yield error_event(
                f"模型服务暂时连接失败（{model}），已自动重试多次仍未成功，请稍后重试或检查网络/代理。"
            )
            yield {
                "type": "turn_complete",
                "data": {
                    "stop_reason": "error",
                    "usage": {"input_tokens": usage_in, "output_tokens": usage_out},
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            }
            return
        # 模型调用失败：给前端一条可读错误与 turn_complete(error)，日志里保留完整堆栈。
        except Exception as exc:  # 把可读错误发给前端，堆栈只进日志
            logger.exception("model call failed")
            yield error_event(f"模型调用失败（{model}）：{str(exc)[:200]}")
            yield {
                "type": "turn_complete",
                "data": {
                    "stop_reason": "error",
                    "usage": {"input_tokens": usage_in, "output_tokens": usage_out},
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
            }
            return

        # 累加本轮 token 用量；stop_reason 决定是否继续循环。
        usage = getattr(response, "usage", None)
        usage_in += int(getattr(usage, "input_tokens", 0) or 0)
        usage_out += int(getattr(usage, "output_tokens", 0) or 0)
        stop_reason = getattr(response, "stop_reason", None) or "end_turn"

        content: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        # 解析回复块：文本 → text_delta 事件；tool_use → tool_call 事件并收集待执行列表。
        for block in getattr(response, "content", []) or []:
            kind = getattr(block, "type", None)
            if kind == "text":
                text = getattr(block, "text", "") or ""
                if text:
                    content.append({"type": "text", "text": text})
                    yield {"type": "text_delta", "data": {"text": text}}
            elif kind == "tool_use":
                call = {
                    "type": "tool_use",
                    "id": block.id,
                    "name": block.name,
                    "input": getattr(block, "input", {}) or {},
                }
                content.append(call)
                tool_calls.append(call)
                yield {
                    "type": "tool_call",
                    "data": {"tool": call["name"], "id": call["id"], "input": call["input"]},
                }
        # 把助手这轮的文本/工具调用追加进历史，下一轮模型才能看到自己上一步做了什么。
        if content:
            messages.append({"role": "assistant", "content": content})

        # 没有工具要调用（或已到最后一轮）：跳出循环，收尾。
        if not tool_calls or round_index == config.MAX_TOOL_ROUNDS:
            break

        # 依次执行工具：先推工具附带的 ui/cart/change 事件，再推一条 tool_result 摘要。
        result_blocks: list[dict[str, Any]] = []
        # 每个工具结果拼成 tool_result 块；error/held 状态标记 is_error，让模型知道失败并尝试补救。
        for call in tool_calls:
            result = await executor(call["name"], call["input"])
            for event in result.get("events", []):
                yield event
            is_error = result.get("status") in ("error", "held")
            yield {
                "type": "tool_result",
                "data": {
                    "tool": call["name"],
                    "id": call["id"],
                    "summary": result.get("summary") or result["text"][:120],
                    "status": result.get("status", "ok"),
                    **({"reason": result["reason"]} if result.get("reason") else {}),
                },
            }
            block: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": call["id"],
                "content": result["text"],
            }
            if is_error:
                block["is_error"] = True
            result_blocks.append(block)
        # 工具结果必须以 user 消息里的 tool_result 块回填，这是 Anthropic Messages 协议的要求。
        messages.append({"role": "user", "content": result_blocks})

    yield {
        "type": "turn_complete",
        "data": {
            # 收尾事件：停止原因、累计 token 用量、总耗时（毫秒）。
            "stop_reason": stop_reason,
            "usage": {"input_tokens": usage_in, "output_tokens": usage_out},
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        },
    }
