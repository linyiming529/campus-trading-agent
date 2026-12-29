"""AI 商品草稿：上传图片 + 文字描述 → 模型强制工具调用输出结构化 JSON → Pydantic 严格校验。

- 输出格式由 ProductDraft 的 JSON Schema（model_json_schema）约束，tool_choice 强制模型调用
  propose_product 工具，避免模型输出自由文本；
- 模型返回的 input 必须再通过 ProductDraft.model_validate，字段范围/枚举/多余字段都会校验；
- 校验失败最多重试一次：把 ValidationError 摘要回传给模型让它修正；
- 图片：Anthropic 官方模型以 base64 image block 送入；DeepSeek 文本模型不支持识图，
  降级为只用文字描述（图片仍会保存为商品图），meta.image_used 标记是否真的送给了模型。
"""

# 中文导读：
# - ProductDraft 是「AI 产出契约」：title / price / category / 描述 / 属性 / 成色，extra=forbid 拒绝多余字段。
# - generate_product_draft() 负责：拼消息（可选图片）→ 调模型（带连接重试）→ 取 tool_use.input →
#   Pydantic 校验 → 失败带错误重试 → 返回 (ProductDraft, meta)。
# - build_product_payload() 把草稿变成可直接入库的 Product 字典（id、库存、图片地址由服务端补）。

from __future__ import annotations

import base64
import logging
from typing import Any, Literal

import anthropic
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .agent import _create_message_with_retry

logger = logging.getLogger(__name__)

# 最多尝试 2 次：首次 + 一次带校验错误反馈的修正机会。
_MAX_ATTEMPTS = 2
# 送给模型的图片体积上限（路由层已经按 3MB 校验，这里再兜底防止 base64 过大）。
_MAX_IMAGE_BYTES = 3 * 1024 * 1024


class DraftError(RuntimeError):
    """商品草稿生成失败：带中文提示与 HTTP 状态码，路由层直接转 HTTPException。"""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ProductDraft(BaseModel):
    """模型输出的商品草稿：严格 schema，字段范围和枚举全部在这里校验。"""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=40, description="简短商品标题，突出品类、成色与卖点")
    price: float = Field(gt=0, le=99999, description="建议售价，单位人民币元，保留两位小数")
    category: Literal["户外露营", "家居厨房", "办公电子", "运动健身", "旅行出行", "宠物用品"]
    condition: str = Field(default="九成新", min_length=2, max_length=12, description="成色，如全新/九成新")
    short_description: str = Field(min_length=4, max_length=120, description="一句话卖点，用于商品卡片")
    long_description: str = Field(min_length=10, max_length=600, description="详细描述，说明成色、配件与交易方式")
    attributes: dict[str, str] = Field(
        default_factory=dict,
        max_length=8,
        description="商品属性键值对，如 {'材质': '铝合金', '适用人数': '2 人'}",
    )

    @field_validator("title", "condition", "short_description", "long_description")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("不能为空白")
        return value

    @field_validator("price")
    @classmethod
    def _round_price(cls, value: float) -> float:
        # 统一保留两位小数，避免模型输出 199.9999 这类浮点尾巴。
        return round(float(value), 2)

    @field_validator("attributes")
    @classmethod
    def _check_attributes(cls, value: dict[str, str]) -> dict[str, str]:
        cleaned: dict[str, str] = {}
        for key, item in value.items():
            key_text = str(key).strip()
            value_text = str(item).strip()
            if not key_text or not value_text:
                continue
            if len(key_text) > 12 or len(value_text) > 40:
                raise ValueError("属性名不超过 12 字、属性值不超过 40 字")
            cleaned[key_text] = value_text
        return cleaned


class ProductPublish(ProductDraft):
    """用户确认/编辑后的最终上架字段：在草稿字段基础上多一个库存（同样严格校验）。"""

    stock: int = Field(default=1, ge=1, le=99, description="初始库存（二手闲置通常为 1）")


# 强制模型调用的工具：input_schema 直接由 ProductDraft 生成，保证「格式 = 校验模型」。
_DRAFT_TOOL: dict[str, Any] = {
    "name": "propose_product",
    "description": "提交结构化的二手商品发布草稿（标题、价格、分类、成色、描述与属性）",
    "input_schema": ProductDraft.model_json_schema(),
}

_DRAFT_SYSTEM_PROMPT = """你是郑州大学校园二手交易平台「郑大二手集市」的商品发布助手。

## 任务
根据卖家上传的商品图片（如果有）与文字描述，生成一条可以直接上架的二手商品草稿，并调用 propose_product 工具提交。

## 规则
- 只根据卖家给的描述与图片推断，不要编造品牌、型号或没有依据的参数；不确定的卖点宁可不写。
- title 简短具体（2~40 字），可带成色/卖点（如「九成新 山地自行车」），不要堆砌关键词。
- price 给一个符合校园二手行情的合理人民币价格；描述里没有价格线索时按成色与品类估一个常见价位。
- category 只能从工具枚举里选一个：户外露营 / 家居厨房 / 办公电子 / 运动健身 / 旅行出行 / 宠物用品。
- short_description 是一句话卖点（用于商品卡片），long_description 说明成色、配件、瑕疵与交易方式（校内自提等）。
- attributes 最多 8 对，属性名与属性值都要短且具体，如「成色」「材质」「尺寸」「交易方式」。
- 必须调用 propose_product 工具，不要在正文里输出 JSON 或解释。
"""


def _fields(response: Any) -> list[Any]:
    """兼容 SDK 对象与 dict 两种返回，把 content 列表取出来。"""
    if isinstance(response, dict):
        return list(response.get("content") or [])
    return list(getattr(response, "content", None) or [])


def _get(block: Any, key: str, default: Any = None) -> Any:
    if isinstance(block, dict):
        return block.get(key, default)
    return getattr(block, key, default)


def format_validation_errors(exc: ValidationError) -> str:
    """把 ValidationError 压成一行可读摘要，既能回传给模型也能放进响应。"""
    parts: list[str] = []
    for err in exc.errors()[:5]:
        loc = ".".join(str(item) for item in err.get("loc", ())) or "(root)"
        parts.append(f"{loc}: {err.get('msg')}")
    return "; ".join(parts)


def _usage(response: Any) -> dict[str, int]:
    usage = response.get("usage") if isinstance(response, dict) else getattr(response, "usage", None)
    if usage is None:
        return {}
    if isinstance(usage, dict):
        return {
            "input_tokens": int(usage.get("input_tokens") or 0),
            "output_tokens": int(usage.get("output_tokens") or 0),
        }
    return {
        "input_tokens": int(getattr(usage, "input_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", 0) or 0),
    }


async def generate_product_draft(
    *,
    client: Any,
    model: str,
    is_deepseek: bool,
    description: str,
    image: tuple[bytes, str] | None = None,
) -> tuple[ProductDraft, dict[str, Any]]:
    """调用模型生成并校验商品草稿；返回 (ProductDraft, meta)。"""
    if client is None:
        raise DraftError("未配置模型凭据：请在 .env 中设置 DEEPSEEK_API_KEY 或 ANTHROPIC_API_KEY", 503)

    image_bytes, image_type = image if image else (b"", "")
    # DeepSeek 当前文本模型不支持图片输入；图片仍然保存为商品图，只是不送给模型看。
    image_used = bool(image_bytes) and not is_deepseek
    if image_bytes and len(image_bytes) > _MAX_IMAGE_BYTES:
        raise DraftError("图片超过 3MB，请压缩后再上传", 400)

    base_content: list[dict[str, Any]] = []
    if image_used:
        base_content.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": image_type or "image/png",
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                },
            }
        )
    prompt_text = f"卖家上传的商品描述：\n{description.strip()}"
    if image_bytes and not image_used:
        prompt_text += "\n（卖家还上传了一张商品图片，但当前模型不支持识图：请只依据以上文字描述生成，图片会作为商品图保存。）"
    base_content.append({"type": "text", "text": prompt_text})

    last_error = ""
    input_tokens = 0
    output_tokens = 0
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        content = list(base_content)
        if last_error:
            # 重试时不给模型看上一轮 tool_use（避免缺 tool_result 的配对错误），只追加修正提示。
            content.append(
                {
                    "type": "text",
                    "text": f"上一次输出未通过 Pydantic 校验（{last_error}）。请修正后重新调用 propose_product。",
                }
            )
        request: dict[str, Any] = {
            "model": model,
            "max_tokens": 900,
            "system": _DRAFT_SYSTEM_PROMPT,
            "tools": [_DRAFT_TOOL],
            "tool_choice": {"type": "tool", "name": "propose_product"},
            "messages": [{"role": "user", "content": content}],
        }
        # 与对话主循环一致：DeepSeek 只有非思考模式才支持强制 tool_choice。
        if is_deepseek:
            request["thinking"] = {"type": "disabled"}
        try:
            response = await _create_message_with_retry(client, request)
        except anthropic.APIConnectionError as exc:
            logger.warning("product draft model connection failed: %s", exc)
            raise DraftError("模型服务暂时连接失败，请稍后重试或检查网络/代理", 502) from exc
        except Exception as exc:  # 模型 4xx/5xx 等：返回可读提示，详细堆栈进日志
            logger.exception("product draft model call failed")
            raise DraftError(f"模型调用失败：{str(exc)[:160]}", 502) from exc

        usage = _usage(response)
        input_tokens += usage.get("input_tokens", 0)
        output_tokens += usage.get("output_tokens", 0)

        tool_input = None
        for block in _fields(response):
            if _get(block, "type") == "tool_use" and _get(block, "name") == "propose_product":
                tool_input = _get(block, "input")
                break
        if tool_input is None:
            last_error = "模型没有调用 propose_product 工具"
            continue
        try:
            draft = ProductDraft.model_validate(tool_input)
        except ValidationError as exc:
            last_error = format_validation_errors(exc)
            logger.info("product draft rejected (attempt %s): %s", attempt, last_error)
            continue
        meta = {
            "model": model,
            "image_used": image_used,
            "attempts": attempt,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
        return draft, meta

    raise DraftError(f"AI 生成结果未通过 Pydantic 校验：{last_error}", 422)


def build_product_payload(
    draft: ProductDraft, product_id: str, *, image_url: str | None, stock: int, owner_id: str
) -> dict[str, Any]:
    """草稿 → Product 字典：补齐 id、品牌、库存、成本与图片地址等由服务端决定的字段。"""
    attributes = dict(draft.attributes)
    # 成色作为属性注入（不覆盖模型自己给的「成色」）。
    attributes.setdefault("成色", draft.condition)
    return {
        "product_id": product_id,
        "title": draft.title,
        "brand": "郑大二手",
        "category": draft.category,
        "price": draft.price,
        # 二手闲置没有进货成本：cost 置 0，调价护栏按 price×0.6 兜底（见 merchant.apply_change）。
        "cost": 0.0,
        "stock": stock,
        "rating": 0.0,
        "review_count": 0,
        "short_description": draft.short_description,
        "long_description": draft.long_description,
        "attributes": attributes,
        "options": [],
        "variants": [],
        "image_url": image_url,
        "owner_id": owner_id,
    }
