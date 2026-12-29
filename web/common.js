// 中文导读：前端共用工具：登录态展示缓存（令牌在 HttpOnly Cookie，JS 不接触）、请求封装（自动带 Cookie 与 X-Session-Id）、
// SSE 解帧、HTML 转义、人民币格式化与各工具的中文进度文案。

// 一、工具名 → 中文进度文案（聊天里的“正在执行：搜索商品…”来自这里）。
const TOOL_LABELS = {
  load_skill: "读取流程技能",
  search_products: "搜索商品",
  get_product_details: "查看商品详情",
  get_cart: "查看购物车",
  add_to_cart: "加入购物车",
  update_cart_item: "修改购物车数量",
  remove_from_cart: "移除购物车商品",
  get_orders: "查询订单",
  get_order_status: "查询订单状态",
  search_policies: "查询商店政策",
  get_coupon_plan: "计算优惠券与凑单方案",
  save_memory: "记住偏好",
  recall_memories: "回忆已保存的偏好",
  present_products: "展示商品卡片",
  present_comparison: "展示对比卡片",
  checkout: "展示结算预览",
  present_order_status: "展示订单状态卡",
  get_business_snapshot: "读取经营快照",
  query_metrics: "查询指标趋势",
  get_campaign_performance: "查看活动表现",
  search_listings: "搜索商品列表",
  get_listing: "查看商品档案",
  get_order_issues: "查看订单异常",
  get_pricing_context: "查看定价与护栏",
  get_pending_changes: "查看待审批变更",
  stage_inventory_action: "暂存库存调整",
  stage_price_update: "暂存调价",
  stage_listing_update: "暂存文案修改",
  stage_promotion: "暂存满减券",
  stage_campaign: "暂存营销活动",
  apply_change: "应用变更",
  discard_change: "丢弃变更",
  present_metrics: "展示指标卡片",
  present_digest: "展示经营简报",
  present_change_preview: "展示变更预览卡",
};

// 二、通用小工具：HTML 转义、金额格式化、极简 Markdown、toast 轻提示。
// 所有来自后端/模型的文本插入 innerHTML 前都必须先 esc，避免 XSS。
function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

// 金额统一显示为 ¥xx.xx。
function fmtMoney(value) {
  const number = Number(value || 0);
  return `¥${number.toFixed(2)}`;
}

/** 极简 Markdown：先转义再处理 **加粗** 与换行，足够展示助手文本。 */
// 只支持 **加粗** 与换行；先整体转义再替换，保证安全。
function renderText(text) {
  return esc(text)
    .replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>")
    .replace(/\n/g, "<br>");
}

// 底部轻提示：复用一个 .toast 节点，2.2 秒后自动隐藏。
function toast(message) {
  let node = document.querySelector(".toast");
  if (!node) {
    node = document.createElement("div");
    node.className = "toast";
    document.body.appendChild(node);
  }
  node.textContent = message;
  node.classList.add("show");
  clearTimeout(node._timer);
  node._timer = setTimeout(() => node.classList.remove("show"), 2200);
}

// 二点五、登录态：令牌在服务端下发的 HttpOnly Cookie 里，前端 JS 读不到（降低 XSS 窃取风险）；
// 这里只在 localStorage 缓存展示用的用户名/会员等级，请求由浏览器自动带同源 Cookie。
const AUTH_USER_KEY = "campus_user";

function getRememberedUser() {
  try {
    return JSON.parse(localStorage.getItem(AUTH_USER_KEY) || "null");
  } catch {
    return null;
  }
}

// 登录/注册成功后调用：只缓存展示信息（user_id / name / tier），不再保存 token。
function saveAuth(data) {
  localStorage.setItem(
    AUTH_USER_KEY,
    JSON.stringify({ user_id: data.user_id, name: data.name || data.user_id, tier: data.tier || "" }),
  );
}

function clearAuth() {
  localStorage.removeItem(AUTH_USER_KEY);
}

/** 统一的 JSON 请求；失败时抛出后端 detail 文本，并带 status 供调用方区分 401。 */
// 三、普通 JSON 请求：自动带 Authorization、X-Session-Id 与 Content-Type；非 2xx 抛出带 status 的错误。
async function jsonRequest(url, options = {}, sessionId = null) {
  const headers = { ...(options.headers || {}) };
  // X-Session-Id 标识当前会话；登录身份由浏览器自动携带的 HttpOnly Cookie 提供。
  if (sessionId) headers["X-Session-Id"] = sessionId;
  let body;
  if (options.body instanceof FormData) {
    // 表单上传（图片 + 描述）：让浏览器自己带 multipart boundary，不能手动设 Content-Type，也不能 JSON.stringify。
    body = options.body;
  } else if (options.body !== undefined) {
    if (!headers["Content-Type"]) headers["Content-Type"] = "application/json";
    body = JSON.stringify(options.body);
  }
  const response = await fetch(url, {
    method: options.method || "GET",
    headers,
    body,
    credentials: "same-origin",
  });
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }
  if (!response.ok) {
    const error = new Error(
      (data && (data.detail || data.message)) || `请求失败（${response.status}）`,
    );
    error.status = response.status;
    throw error;
  }
  return data;
}

/**
 * 消费 /api/chat 的 SSE 流：按行解析 `event:` 与 `data:`，每个事件回调 onEvent({type, data})。
 * 返回 Promise，流结束时 resolve。
 */
// 四、SSE 流式请求：fetch POST 拿 response.body 字节流，按行解析 event: 与 data:。
// （不用 EventSource 是因为它只支持 GET，且不能带 X-Session-Id 自定义头。）
async function streamChat(url, message, sessionId, onEvent, signal) {
  const response = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Session-Id": sessionId },
    body: JSON.stringify({ message }),
    signal,
    credentials: "same-origin",
  });
  if (!response.ok || !response.body) {
    let detail = `请求失败（${response.status}）`;
    try {
      const data = await response.json();
      if (data && data.detail) detail = typeof data.detail === "string" ? data.detail : detail;
    } catch {
      /* 忽略解析失败 */
    }
    const error = new Error(detail);
    error.status = response.status;
    throw error;
  }
  // 按行切 buffer：event: 记录当前类型 → data: 解析 JSON 并回调 onEvent → 空行清空类型。
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  // buffer 跨 chunk 保留半行；单个 data 帧 JSON 坏了只跳过该帧，流继续。
  let buffer = "";
  let eventType = null;
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    let index;
    while ((index = buffer.indexOf("\n")) >= 0) {
      const line = buffer.slice(0, index).trimEnd();
      buffer = buffer.slice(index + 1);
      if (line.startsWith("event: ")) {
        eventType = line.slice(7).trim();
      } else if (line.startsWith("data: ") && eventType) {
        try {
          onEvent({ type: eventType, data: JSON.parse(line.slice(6)) });
        } catch {
          /* 单帧 JSON 坏了就跳过，流继续 */
        }
      } else if (line === "") {
        eventType = null;
      }
    }
  }
}

// 工具中文名查询：未登记的工具名直接显示原名。
function toolLabel(name) {
  return TOOL_LABELS[name] || name;
}

/** 创建聊天气泡与工具轨迹的公共辅助，返回若干操作句柄。 */
// 五、助手消息视图：一条消息包含上方工具轨迹 trace 与下方内容气泡 bubble。
// 返回 appendText / appendError / appendCard / addTrace 等句柄，供两个页面的 sendMessage 使用。
function createAssistantView(scrollEl) {
  const msg = document.createElement("div");
  msg.className = "msg assistant";
  const trace = document.createElement("div");
  trace.className = "trace";
  const bubble = document.createElement("div");
  bubble.className = "bubble";
  bubble.style.display = "none";
  msg.appendChild(trace);
  msg.appendChild(bubble);
  scrollEl.appendChild(msg);

  // 同一段文字内的多个 text_delta 会累加重绘；插入卡片后 blockEnd() 让后续文字另起一段。
  let textBuffer = "";
  let textNode = null;
  let currentTextEl = null;

  function scroll() {
    scrollEl.scrollTop = scrollEl.scrollHeight;
  }
  function startText() {
    if (!currentTextEl) {
      currentTextEl = document.createElement("div");
      bubble.appendChild(currentTextEl);
      bubble.style.display = "";
    }
  }
  function blockEnd() {
    currentTextEl = null;
    textBuffer = "";
  }
  return {
    msg,
    addTrace(text, cls = "") {
      const line = document.createElement("div");
      line.className = `trace-line ${cls}`.trim();
      line.textContent = text;
      trace.appendChild(line);
      scroll();
      return line;
    },
    removeTrace(line) {
      if (line && line.parentNode) line.parentNode.removeChild(line);
    },
    // 追加文本增量并重绘当前文本块。
    appendText(text) {
      startText();
      textBuffer += text;
      textNode = renderText(textBuffer);
      currentTextEl.innerHTML = textNode;
      scroll();
    },
    appendError(text) {
      const node = document.createElement("div");
      node.className = "error-text";
      node.textContent = text;
      bubble.style.display = "";
      bubble.appendChild(node);
      currentTextEl = null;
      scroll();
    },
    // 插入生成式卡片：显示气泡并结束当前文本块。
    appendCard(node) {
      bubble.style.display = "";
      bubble.appendChild(node);
      blockEnd();
      scroll();
    },
    finish() {
      blockEnd();
    },
  };
}
