"""事件与工具结果的小工具：所有模块统一用 dict 表达事件与 ToolOutcome。"""

# 中文导读：
# - 统一「工具结果」和「前端事件」的字典结构，避免每个模块各写一套。
# - 所有工具 execute() 都返回 outcome(...)：text 喂给模型；events 是立刻推给前端的 ui / cart_update / change_update。
# - to_sse 把 {type, data} 变成 SSE 帧：event: 类型 / data: JSON / 空行。

from __future__ import annotations

import json
from typing import Any


def outcome(
    text: str,
    status: str = "ok",
    events: list[dict[str, Any]] | None = None,
    reason: str | None = None,
    summary: str | None = None,
) -> dict[str, Any]:
    """一次工具执行的结果。

    - text：喂给模型的工具结果文本（通常经过围栏处理）
    - status：ok / error / held（被闸门拦下）
    - events：需要立刻推给前端的额外事件（ui / cart_update / change_update）
    - reason：held 时的闸门原因（provenance / options / host_approval ...）
    """
    result: dict[str, Any] = {
        "text": text,
        "status": status,
        "events": events or [],
        "summary": summary or text.replace("\n", " ")[:120],
    }
    if reason:
        result["reason"] = reason
    return result


# 服务端补全后的卡片事件：component 决定前端渲染哪张卡片，payload 是补全后的数据。
def ui_event(component: str, payload: dict[str, Any]) -> dict[str, Any]:
    return {"type": "ui", "data": {"component": component, "payload": payload}}


# 购物车变化事件：前端收到后用 data.cart 刷新右侧购物车。
def cart_event(cart: dict[str, Any]) -> dict[str, Any]:
    return {"type": "cart_update", "data": {"cart": cart}}


# 商家暂存变更状态变化事件（待审批 → 已批准/已丢弃）：前端据此更新预览卡。
def change_event(change: dict[str, Any]) -> dict[str, Any]:
    return {"type": "change_update", "data": {"change": change}}


# 错误事件：给用户看的可读错误，不包含堆栈（堆栈只进服务端日志）。
def error_event(message: str) -> dict[str, Any]:
    return {"type": "error", "data": {"message": message}}


# SSE 帧格式；前端 common.js 的 streamChat 按 event:/data:/空行 逐帧解析。
def to_sse(event: dict[str, Any]) -> str:
    """SSE 帧：event 一行 + data 一行 + 空行。"""
    return f"event: {event['type']}\ndata: {json.dumps(event['data'], ensure_ascii=False)}\n\n"
