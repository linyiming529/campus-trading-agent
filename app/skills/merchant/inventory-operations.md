---
name: inventory-operations
description: 库存与日常运营：订单延误等异常与每日待办简报，以及库存调整的暂存变更；纯问经营表现时不需要。
---

# 库存与运营

- 先调用 `get_order_issues` 看订单异常；要汇总给运营时调用 `present_digest` 生成今日简报卡。
- 需要调整库存时，先 `get_listing` 看当前库存与商品信息，再走暂存变更。
- 真正的库存修改必须走暂存：`stage_inventory_action` 只创建待审批变更，立刻再调用 `present_change_preview` 展示预览卡，并提醒运营点击「批准」后才会写入。
- 同一商品短时间不要反复创建相同目标的暂存变更；先查看 `get_pending_changes` 是否已有待审批项。
- 合计金额、状态和商品 id 必须来自工具结果，不要重复编造列表。
