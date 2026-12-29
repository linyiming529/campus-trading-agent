// 中文导读：商家后台页面逻辑：建立商家会话、拉取经营概览与被拍下的订单、渲染待办/商品/活动，并在聊天里处理指标卡、简报卡与变更审批卡。

// 一、页面状态：商家会话 id、运营人名称、概览数据与 busy（请求中）。
const state = {
  sessionId: null,
  operator: "运营",
  overview: null,
  busy: false,
};

const chatScroll = document.getElementById("chatScroll");
const chatInput = document.getElementById("chatInput");
const sendBtn = document.getElementById("sendBtn");
const operatorPill = document.getElementById("operatorPill");
// 认证相关节点：与买家端共用同一套 localStorage 令牌（common.js），这里只负责商家后台的登录门禁。
const authGate = document.getElementById("authGate");
const portalMain = document.getElementById("portalMain");
const authTitle = document.getElementById("authTitle");
const authForm = document.getElementById("authForm");
const authUser = document.getElementById("authUser");
const authPass = document.getElementById("authPass");
const authSubmit = document.getElementById("authSubmit");
const authError = document.getElementById("authError");
const logoutBtn = document.getElementById("logoutBtn");
// 被拍下的订单面板节点。
const sellerOrdersBody = document.getElementById("sellerOrdersBody");
const toShipPill = document.getElementById("toShipPill");
const authTabs = Array.from(document.querySelectorAll(".auth-tab"));
const demoButtons = Array.from(document.querySelectorAll(".auth-demo .qbtn"));
// 新增商品表单节点。
const newProductForm = document.getElementById("newProductForm");
const npImage = document.getElementById("npImage");
const npDesc = document.getElementById("npDesc");
const npStock = document.getElementById("npStock");
const npSubmit = document.getElementById("npSubmit");
const npResult = document.getElementById("npResult");
// 草稿编辑区节点：AI 生成后在这里修改，确认后才保存。
const npEditor = document.getElementById("npEditor");
const npPreview = document.getElementById("npPreview");
const npTitle = document.getElementById("npTitle");
const npPrice = document.getElementById("npPrice");
const npCategory = document.getElementById("npCategory");
const npCondition = document.getElementById("npCondition");
const npEditStock = document.getElementById("npEditStock");
const npShort = document.getElementById("npShort");
const npLong = document.getElementById("npLong");
const npAttrs = document.getElementById("npAttrs");
const npAddAttr = document.getElementById("npAddAttr");
const npAiNote = document.getElementById("npAiNote");
const npRegenerate = document.getElementById("npRegenerate");
const npConfirm = document.getElementById("npConfirm");

// 暂存变更状态 → 中文标签。
const STATUS_LABEL = { pending: "待审批", applied: "已批准", discarded: "已丢弃" };

// 创建 DOM 节点的简写。
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

// 二、登录门禁：与买家端同一套账号（localStorage 里的令牌两端通用）；任何账号都可以是卖家。
let authMode = "login";

function syncAuthMode() {
  authTabs.forEach((tab) => tab.classList.toggle("on", tab.dataset.mode === authMode));
  const isLogin = authMode === "login";
  authTitle.textContent = isLogin ? "登录郑大二手集市 · 卖家后台" : "注册集市账号 · 卖家后台";
  authSubmit.textContent = isLogin ? "登录" : "注册并登录";
  authPass.autocomplete = isLogin ? "current-password" : "new-password";
  authError.textContent = "";
}

function showAuthGate() {
  authGate.hidden = false;
  portalMain.hidden = true;
  logoutBtn.hidden = true;
  operatorPill.textContent = "未登录";
}

function showPortalMain() {
  authGate.hidden = true;
  portalMain.hidden = false;
  logoutBtn.hidden = false;
}

// 绑定登录/注册表单：成功后保存令牌并直接进入卖家后台。
function bindAuthGate() {
  authTabs.forEach((tab) =>
    tab.addEventListener("click", () => {
      authMode = tab.dataset.mode;
      syncAuthMode();
    }),
  );
  demoButtons.forEach((button) =>
    button.addEventListener("click", () => {
      authUser.value = button.dataset.user;
      authPass.value = button.dataset.pass;
      authMode = "login";
      syncAuthMode();
      authPass.focus();
    }),
  );
  authForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const user_id = authUser.value.trim();
    const password = authPass.value;
    if (!user_id || !password) {
      authError.textContent = "请填写用户名和密码";
      return;
    }
    authError.textContent = "";
    authSubmit.disabled = true;
    try {
      const url = authMode === "login" ? "/api/auth/login" : "/api/auth/register";
      const data = await jsonRequest(url, { method: "POST", body: { user_id, password } });
      saveAuth(data);
      authPass.value = "";
      showPortalMain();
      await startPortal();
    } catch (error) {
      authError.textContent = error.message || "操作失败";
    } finally {
      authSubmit.disabled = false;
    }
  });
  logoutBtn.addEventListener("click", async () => {
    try {
      await jsonRequest("/api/auth/logout", { method: "POST", body: {} });
    } catch {
      /* 令牌可能已过期，本地清理即可 */
    }
    clearAuth();
    location.reload();
  });
}

// 三、进入卖家后台：画欢迎区 → POST /api/merchant/session（身份来自令牌）→ 拉经营概览与商品列表。
async function startPortal() {
  state.sessionId = null;
  renderWelcome();
  try {
    const session = await jsonRequest("/api/merchant/session", { method: "POST", body: {} });
    state.sessionId = session.session_id;
    state.operator = session.operator || "卖家";
    operatorPill.textContent = `${state.operator} · 郑大二手集市`;
  } catch (error) {
    if (error.status === 401) {
      // 令牌过期或被注销：清掉本地令牌回到登录门禁。
      clearAuth();
      showAuthGate();
      return;
    }
    operatorPill.textContent = "会话失败";
    chatScroll.innerHTML = `<div class="welcome"><h3>无法连接后端</h3><p>${esc(error.message)}</p></div>`;
    return;
  }
  await refreshOverview();
  await refreshSellerOrders();
  await searchListings("");
  chatInput.focus();
}

// 四、启动：先用 /api/auth/me 检查登录态（HttpOnly Cookie）；已登录直接进卖家后台，未登录显示门禁。
async function init() {
  bindAuthGate();
  try {
    await jsonRequest("/api/auth/me");
  } catch {
    showAuthGate();
    return;
  }
  showPortalMain();
  const remembered = getRememberedUser();
  if (remembered && remembered.name) operatorPill.textContent = `${remembered.name} · 郑大二手集市`;
  startPortal();
}

// 欢迎区快捷问题：经营快照、调库存/调价试护栏、活动效果。
function renderWelcome() {
  chatScroll.innerHTML = "";
  const box = el("div", "welcome");
  box.innerHTML = `
    <h3>你好，我是郑大二手集市的商家运营助手</h3>
    <p>可以让我分析经营表现、查看被拍下的订单与订单异常，也可以暂存发货、调价、补货、优惠券与活动变更——<b>所有改动都需要你在预览卡上点击批准后才生效</b>。</p>
    <div class="quick-prompts">
      <button class="qbtn" data-q="今天经营怎么样？">今天经营怎么样</button>
      <button class="qbtn" data-q="哪些买家拍下了我的商品？有没有要发货的订单？">被拍下的订单</button>
      <button class="qbtn" data-q="把 AR-1005 露营灯的库存调到 30，先给我看变更预览。">调库存 AR-1005</button>
      <button class="qbtn" data-q="把 AR-1001 帐篷降到 100 元试试，先看定价护栏是否允许。">调价试护栏</button>
      <button class="qbtn" data-q="最近活动投放效果怎么样？">活动投放效果</button>
    </div>`;
  box.querySelectorAll("[data-q]").forEach((btn) => {
    btn.addEventListener("click", () => sendMessage(btn.dataset.q));
  });
  chatScroll.appendChild(box);
}

function hideWelcome() {
  const welcome = chatScroll.querySelector(".welcome");
  if (welcome) welcome.remove();
}

// ------------------------------------------------------------------ 概览与后台面板

// 拉取经营概览（快照/待办/待审批变更/活动）并重绘右侧面板。
async function refreshOverview() {
  if (!state.sessionId) return;
  try {
    state.overview = await jsonRequest("/api/merchant/overview", {}, state.sessionId);
    renderOverview();
  } catch (error) {
    document.getElementById("kpiGrid").innerHTML = `<div class="empty">${esc(error.message)}</div>`;
  }
}

// 环比百分比格式化：正数带 + 号。
function pct(value) {
  const n = Number(value || 0);
  return `${n >= 0 ? "+" : ""}${n.toFixed(1)}%`;
}

// 生成带涨跌样式的环比文字节点。
function deltaNode(value) {
  const n = Number(value || 0);
  const node = el("span", `delta ${n > 0 ? "up" : n < 0 ? "down" : ""}`, `环比 ${pct(n)}`);
  return node;
}

// 渲染 KPI 四张卡：销售额、订单数、转化率、客单价，以及其下三块列表。
function renderOverview() {
  const overview = state.overview;
  if (!overview) return;
  const snap = overview.snapshot;
  document.getElementById("snapshotDate").textContent = `${snap.date}（对比 ${snap.previous_date}）`;

  const kpi = document.getElementById("kpiGrid");
  kpi.innerHTML = "";
  const items = [
    ["销售额", fmtMoney(snap.sales), snap.sales_delta_pct],
    ["订单数", `${snap.orders} 单`, snap.orders_delta_pct],
    ["转化率", `${(snap.conversion * 100).toFixed(2)}%`, snap.conversion_delta_pct],
    ["客单价", fmtMoney(snap.aov), snap.aov_delta_pct],
  ];
  items.forEach(([label, value, delta]) => {
    const box = el("div", "kpi");
    box.appendChild(el("div", "label", label));
    box.appendChild(el("div", "value", value));
    box.appendChild(deltaNode(delta));
    kpi.appendChild(box);
  });

  renderAlerts(overview.needs_attention || {});
  renderPendingChanges(overview.pending_changes || []);
  renderCampaigns(overview.campaigns || []);
}

// 拉取「被拍下的订单」（只含当前卖家名下商品，待发货在前）。
async function refreshSellerOrders() {
  if (!state.sessionId) return;
  try {
    const data = await jsonRequest("/api/merchant/orders", {}, state.sessionId);
    renderSellerOrders(data.orders || [], data.to_ship_count || 0);
  } catch (error) {
    sellerOrdersBody.innerHTML = `<div class="empty">${esc(error.message)}</div>`;
  }
}

// 渲染被拍下的订单列表 + 顶部的待发货计数。
function renderSellerOrders(orders, toShipCount) {
  toShipPill.textContent = `待发货 ${toShipCount}`;
  toShipPill.className = `pill ${toShipCount > 0 ? "warn" : "muted"}`;
  sellerOrdersBody.innerHTML = "";
  if (!orders.length) {
    sellerOrdersBody.appendChild(
      el("div", "empty", "还没有买家拍下你的商品。可以换一个同账号买家在集市下单试试。"),
    );
    return;
  }
  const list = el("div", "seller-orders");
  orders.forEach((order) => list.appendChild(sellerOrderCard(order)));
  sellerOrdersBody.appendChild(list);
}

// 单张被拍下的订单卡：买家、本店商品行、本店小计、发货状态与「确认发货」按钮。
function sellerOrderCard(order) {
  const card = el("div", `seller-order ${order.my_shipped ? "shipped" : ""}`);
  const head = el("div", "seller-order-head");
  head.appendChild(el("b", "", `订单 ${order.order_id}`));
  head.appendChild(el("span", `pill ${order.my_shipped ? "" : "warn"}`, order.my_shipped ? "已发货" : "待发货"));
  card.appendChild(head);
  card.appendChild(el("div", "meta", `买家 ${order.buyer}（${order.buyer_id}） · 下单 ${order.placed_at}`));
  // 收货信息：收货人 / 手机号 / 配送方式 / 地址（旧订单没有这一项，提示未填写）。
  const ship = order.shipping || {};
  const shipRow = el("div", "seller-order-ship");
  if (ship.receiver_name) {
    shipRow.textContent = `收货：${ship.receiver_name} ${ship.receiver_phone} · ${ship.delivery_method_label || ""} · ${ship.address || ""}`;
  } else {
    shipRow.textContent = "买家下单时未填写收货信息（旧订单）";
    shipRow.classList.add("muted");
  }
  card.appendChild(shipRow);
  (order.my_items || []).forEach((item) => {
    const row = el("div", "seller-order-line");
    row.appendChild(el("span", "", `${item.title} × ${item.quantity}`));
    row.appendChild(el("b", "", fmtMoney(item.line_total)));
    card.appendChild(row);
  });
  const foot = el("div", "seller-order-foot");
  foot.appendChild(el("span", "card-sub", `本店小计 ${fmtMoney(order.my_subtotal)}`));
  if (order.my_shipped) {
    const shipment = order.shipment || {};
    foot.appendChild(
      el("span", "card-sub", `已发货 · 运单号 ${shipment.tracking_no || "-"} · ${(shipment.shipped_at || "").slice(0, 16)}`),
    );
  } else {
    const isPickup = ship.delivery_method === "pickup";
    // 快递单号可选：留空后端自动生成；校园自提无需运单号，直接确认已交付。
    const trackingInput = el("input", "ship-tracking");
    trackingInput.placeholder = isPickup ? "自提无需运单号（可留空）" : "快递单号（可选，留空自动生成）";
    trackingInput.maxLength = 40;
    foot.appendChild(trackingInput);
    const btn = el("button", "btn primary", isPickup ? "确认已交付" : "确认发货");
    btn.type = "button";
    btn.addEventListener("click", () => shipOrder(order.order_id, btn, trackingInput.value));
    foot.appendChild(btn);
  }
  card.appendChild(foot);
  return card;
}

// 确认发货：POST /api/merchant/orders/{id}/ship（按钮即人工确认）；成功后刷新订单列表与概览。
async function shipOrder(orderId, btn, trackingNo = "") {
  if (btn) {
    btn.disabled = true;
    btn.textContent = "发货中…";
  }
  try {
    const data = await jsonRequest(
      `/api/merchant/orders/${encodeURIComponent(orderId)}/ship`,
      { method: "POST", body: { tracking_no: String(trackingNo || "").trim() } },
      state.sessionId,
    );
    toast(`订单 ${orderId} 已发货，运单号 ${data.tracking_no}`);
    await Promise.all([refreshSellerOrders(), refreshOverview()]);
  } catch (error) {
    toast(error.message);
    if (btn) {
      btn.disabled = false;
      btn.textContent = "确认发货";
    }
  }
}

// 渲染订单异常待办。
function renderAlerts(attention) {
  const issuesBox = document.getElementById("orderIssues");
  issuesBox.innerHTML = "";
  const issues = attention.order_issues || [];
  if (!issues.length) issuesBox.appendChild(el("div", "empty", "暂无订单异常"));
  issues.forEach((issue) => {
    const row = el("div", "list-row");
    const left = el("div");
    left.appendChild(el("div", "", `${issue.order_id} · ${issue.reason}`));
    left.appendChild(el("div", "meta", `${issue.estimated_delivery || ""} · 金额 ${fmtMoney(issue.total)}`));
    row.appendChild(left);
    row.appendChild(el("span", "pill danger", "延误"));
    issuesBox.appendChild(row);
  });
}

// 三、暂存变更卡片：展示类型/状态/摘要；pending 时渲染“批准生效 / 丢弃”按钮。
// 聊天里的预览卡与右侧待审批列表共用这个函数。
function changeCard(change, interactive = true) {
  const card = el("div", `change-card ${change.status === "pending" ? "" : change.status}`);
  card.dataset.changeId = change.change_id;
  const head = el("div", "change-head");
  head.appendChild(el("span", "", `${change.kind_label} · ${change.change_id}`));
  const pill = el("span", `pill ${change.status === "pending" ? "warn" : change.status === "applied" ? "" : "muted"}`, STATUS_LABEL[change.status] || change.status);
  head.appendChild(pill);
  card.appendChild(head);
  card.appendChild(el("div", "change-summary", change.summary || change.title));
  card.appendChild(el("div", "meta", `${change.title} · ${change.created_at || ""}`));
  if (change.result_note) {
    card.appendChild(el("div", "card-sub", change.result_note));
  }
  if (interactive && change.status === "pending") {
    const actions = el("div", "change-actions");
    const approve = el("button", "btn primary", "批准生效");
    const discard = el("button", "btn danger", "丢弃");
    approve.type = "button";
    discard.type = "button";
    approve.addEventListener("click", () => actOnChange(change.change_id, "apply"));
    discard.addEventListener("click", () => actOnChange(change.change_id, "discard"));
    actions.appendChild(approve);
    actions.appendChild(discard);
    card.appendChild(actions);
  }
  return card;
}

// 渲染右侧“待审批变更”列表。
function renderPendingChanges(changes) {
  const box = document.getElementById("pendingChanges");
  const count = document.getElementById("changeCount");
  count.textContent = `待审批 ${changes.length}`;
  box.innerHTML = "";
  if (!changes.length) {
    box.appendChild(el("div", "empty", "没有待审批的变更。可以让助手暂存一个调库存、调价或优惠券变更。"));
    return;
  }
  changes.forEach((change) => box.appendChild(changeCard(change)));
}

// 批准/丢弃后原地更新页面上同 change_id 的卡片（状态徽标、移除按钮、写结果备注）。
function updateChangeCards(change) {
  document.querySelectorAll(`.change-card[data-change-id="${change.change_id}"]`).forEach((node) => {
    node.className = `change-card ${change.status === "pending" ? "" : change.status}`;
    const pill = node.querySelector(".change-head .pill");
    if (pill) {
      pill.className = `pill ${change.status === "pending" ? "warn" : change.status === "applied" ? "" : "muted"}`;
      pill.textContent = STATUS_LABEL[change.status] || change.status;
    }
    const actions = node.querySelector(".change-actions");
    if (actions) actions.remove();
    let note = node.querySelector(".result-note");
    if (!note) {
      note = el("div", "card-sub result-note");
      node.appendChild(note);
    }
    note.textContent = change.result_note || (change.status === "applied" ? "变更已生效" : "变更已丢弃");
  });
}

// 审批按钮：POST /api/merchant/changes/{id}/apply 或 /discard；成功刷新概览，被拦则 toast 原因。
async function actOnChange(changeId, action) {
  if (state.busy) return;
  try {
    const data = await jsonRequest(
      `/api/merchant/changes/${encodeURIComponent(changeId)}/${action}`,
      { method: "POST", body: {} },
      state.sessionId,
    );
    if (!data.ok) {
      toast(data.reason || "操作被系统拦下");
      return;
    }
    toast(action === "apply" ? "已批准，变更已生效" : "已丢弃变更");
    if (data.change) updateChangeCards(data.change);
    await refreshOverview();
  } catch (error) {
    toast(error.message);
  }
}

// 活动表现列表：名称/渠道/花费/收入/预算/ROAS/状态。
function renderCampaigns(campaigns) {
  const box = document.getElementById("campaignsBody");
  box.innerHTML = "";
  if (!campaigns.length) {
    box.appendChild(el("div", "empty", "暂无活动数据"));
    return;
  }
  const list = el("div", "list");
  campaigns.forEach((c) => {
    const row = el("div", "list-row");
    const left = el("div");
    left.appendChild(el("div", "", `${c.name} · ${c.channel}`));
    left.appendChild(el("div", "meta", `花费 ${fmtMoney(c.spend)} · 收入 ${fmtMoney(c.revenue)} · 预算 ${fmtMoney(c.budget)}`));
    row.appendChild(left);
    const right = el("div");
    right.style.textAlign = "right";
    right.appendChild(el("div", "", c.roas == null ? "ROAS —" : `ROAS ${c.roas}`));
    right.appendChild(el("span", `pill ${c.status === "进行中" ? "" : "muted"}`, c.status || ""));
    row.appendChild(right);
    list.appendChild(row);
  });
  box.appendChild(list);
}

// 商家商品列表：支持按关键词搜索，显示库存与是否有规格。
async function searchListings(query) {
  if (!state.sessionId) return;
  const box = document.getElementById("listingsBody");
  try {
    const data = await jsonRequest(`/api/merchant/listings?query=${encodeURIComponent(query || "")}`, {}, state.sessionId);
    box.innerHTML = "";
    const rows = data.listings || [];
    if (!rows.length) {
      box.appendChild(el("div", "empty", "没有匹配的商品"));
      return;
    }
    rows.forEach((item) => {
      const row = el("div", "listing-row");
      const left = el("div");
      left.appendChild(el("div", "", `${item.product_id} · ${item.title}`));
      left.appendChild(el("div", "meta", `${item.category}${item.has_options ? " · 有规格" : ""}`));
      const right = el("div");
      right.style.textAlign = "right";
      right.appendChild(el("div", "", `${fmtMoney(item.price)} · 库存 ${item.stock}`));
      row.appendChild(left);
      row.appendChild(right);
      box.appendChild(row);
    });
  } catch (error) {
    box.textContent = error.message;
  }
}

// ------------------------------------------------------------------ 聊天

// 四、商家聊天：与店铺页同构，但多处理 change_update 事件（审批结果回到页面时更新卡片）。
async function sendMessage(rawText) {
  const text = String(rawText || "").trim();
  if (!text || state.busy || !state.sessionId) return;
  state.busy = true;
  sendBtn.disabled = true;
  chatInput.value = "";
  hideWelcome();

  const userMsg = el("div", "msg user");
  userMsg.appendChild(el("div", "bubble", text));
  chatScroll.appendChild(userMsg);
  chatScroll.scrollTop = chatScroll.scrollHeight;

  const view = createAssistantView(chatScroll);
  const pendingTrace = new Map();
  let turnEnd = null;

  try {
    await streamChat(
      "/api/merchant/chat",
      text,
      state.sessionId,
      (event) => {
        // 事件处理：tool_call/tool_result 走轨迹；ui 渲染商家卡片；change_update 更新变更卡；error/turn_complete 同店铺页。
        if (event.type === "text_delta") {
          view.appendText(event.data.text || "");
        } else if (event.type === "tool_call") {
          const line = view.addTrace(`正在执行：${toolLabel(event.data.tool)}…`, "running");
          pendingTrace.set(event.data.id, line);
        } else if (event.type === "tool_result") {
          const line = pendingTrace.get(event.data.id);
          const label = toolLabel(event.data.tool);
          const status = event.data.status || "ok";
          const cls = status === "held" ? "held" : status === "error" ? "error" : "";
          const prefix = status === "held" ? "被拦截" : status === "error" ? "失败" : "完成";
          const summary = event.data.summary || "";
          if (line) {
            line.className = `trace-line ${cls}`.trim();
            line.textContent = `${prefix}：${label} — ${summary}`;
          } else {
            view.addTrace(`${prefix}：${label} — ${summary}`, cls);
          }
        } else if (event.type === "ui") {
          const card = renderMerchantCard(event.data.component, event.data.payload);
          if (card) view.appendCard(card);
        // 批准/丢弃后服务端推送的最新变更对象，用来把预览卡改成已生效/已丢弃样式。
        } else if (event.type === "change_update") {
          if (event.data.change) updateChangeCards(event.data.change);
        } else if (event.type === "error") {
          view.appendError(event.data.message || "发生了一些问题");
        } else if (event.type === "turn_complete") {
          turnEnd = event.data;
        }
      },
    );
    if (turnEnd && turnEnd.elapsed_ms != null) {
      view.addTrace(`回合完成 · ${turnEnd.elapsed_ms}ms · 输出 ${(turnEnd.usage || {}).output_tokens || 0} tokens`);
    }
  } catch (error) {
    view.appendError(error.message);
  } finally {
    view.finish();
    state.busy = false;
    sendBtn.disabled = false;
    await refreshOverview();
    await searchListings(document.getElementById("listingQuery").value || "");
    chatScroll.scrollTop = chatScroll.scrollHeight;
  }
}

// 商家卡片分发：metrics / digest / change_preview 三种。
function renderMerchantCard(component, payload) {
  if (component === "metrics") return renderMetricsCard(payload);
  if (component === "digest") return renderDigestCard(payload);
  if (component === "change_preview") return renderChangePreviewCard(payload);
  return null;
}

// 指标卡：展示每个指标的显示值与环比。
function renderMetricsCard(payload) {
  const card = el("div", "card");
  const title = el("div", "card-title");
  title.appendChild(el("span", "", payload.title || "经营指标"));
  title.appendChild(el("span", "card-sub", payload.date || ""));
  card.appendChild(title);
  const grid = el("div", "metrics-grid");
  (payload.cards || []).forEach((item) => {
    const box = el("div", "metric-card");
    box.appendChild(el("div", "m-label", item.label));
    box.appendChild(el("div", "m-value", item.display));
    const delta = Number(item.delta_pct || 0);
    box.appendChild(el("div", `m-delta ${delta > 0 ? "up" : delta < 0 ? "down" : ""}`, `环比 ${pct(delta)}`));
    grid.appendChild(box);
  });
  card.appendChild(grid);
  return card;
}

// 今日简报卡：订单异常/待审批两类待办条目。
function renderDigestCard(payload) {
  const card = el("div", "card");
  const title = el("div", "card-title");
  title.appendChild(el("span", "", payload.title || "今日经营简报"));
  title.appendChild(el("span", "card-sub", payload.date || ""));
  card.appendChild(title);
  const items = payload.items || [];
  if (!items.length) {
    card.appendChild(el("div", "card-sub", "今天没有需要处理的待办。"));
    return card;
  }
  items.forEach((item) => {
    const row = el("div", "digest-item");
    const tagClass = item.kind === "order" ? "danger" : item.kind === "shipment" ? "warn" : "violet";
    row.appendChild(el("span", `pill ${tagClass}`, item.label));
    const text = el("div");
    text.appendChild(el("div", "", item.title));
    if (item.detail) text.appendChild(el("div", "card-sub", item.detail));
    row.appendChild(text);
    card.appendChild(row);
  });
  return card;
}

// 预览卡：直接复用 changeCard，带批准/丢弃按钮。
function renderChangePreviewCard(payload) {
  const change = payload.change || payload;
  return changeCard(change, true);
}

// ------------------------------------------------------------------ 新增商品（AI 助手）

// 第一步：上传图片 + 描述，AI 生成结构化草稿（不保存）；成功后填入下方可编辑表单。
async function requestDraft(event) {
  event.preventDefault();
  const description = npDesc.value.trim();
  if (description.length < 5) {
    toast("商品描述至少写 5 个字");
    return;
  }
  npSubmit.disabled = true;
  npResult.innerHTML = '<div class="card-sub">AI 正在根据描述生成商品草稿…</div>';
  npEditor.hidden = true;
  try {
    const form = new FormData();
    form.append("description", description);
    if (npImage.files && npImage.files[0]) form.append("image", npImage.files[0]);
    const data = await jsonRequest("/api/merchant/products/draft", { method: "POST", body: form });
    fillEditor(data.draft || {}, data.ai || {});
    npResult.innerHTML = "";
  } catch (error) {
    npResult.innerHTML = `<div class="error-text">生成失败：${esc(error.message)}</div>`;
  } finally {
    npSubmit.disabled = false;
  }
}

// 把草稿填入可编辑表单：标题/价格/分类/成色/库存/描述/属性，并预览本地图片。
function fillEditor(draft, ai) {
  npTitle.value = draft.title || "";
  npPrice.value = draft.price ?? "";
  npCategory.value = draft.category || "户外露营";
  npCondition.value = draft.condition || "九成新";
  npEditStock.value = npStock.value || "1";
  npShort.value = draft.short_description || "";
  npLong.value = draft.long_description || "";
  renderAttrRows(draft.attributes || {});
  syncPreview();
  const imageNote = ai.image_used === false ? " · 当前模型不支持识图，文案仅依据文字描述生成" : "";
  npAiNote.textContent = `AI 模型：${ai.model || "-"} · 第 ${ai.attempts || 1} 次通过校验${imageNote}`;
  npEditor.hidden = false;
  npEditor.scrollIntoView({ behavior: "smooth", block: "nearest" });
}

// 本地预览所选图片（objectURL 只在浏览器本地用，不上传）；没有图就隐藏预览。
function syncPreview() {
  if (npPreview.dataset.url) {
    URL.revokeObjectURL(npPreview.dataset.url);
    delete npPreview.dataset.url;
  }
  const file = npImage.files && npImage.files[0];
  if (!file) {
    npPreview.hidden = true;
    npPreview.removeAttribute("src");
    return;
  }
  const url = URL.createObjectURL(file);
  npPreview.dataset.url = url;
  npPreview.src = url;
  npPreview.hidden = false;
}

// 属性行：一对 key/value 输入 + 删除按钮。
function attrRow(key = "", value = "") {
  const row = el("div", "np-attr-row");
  const keyInput = el("input", "np-attr-key");
  keyInput.placeholder = "属性名";
  keyInput.maxLength = 12;
  keyInput.value = key;
  const valueInput = el("input", "np-attr-val");
  valueInput.placeholder = "属性值";
  valueInput.maxLength = 40;
  valueInput.value = value;
  const del = el("button", "link-btn", "删除");
  del.type = "button";
  del.addEventListener("click", () => row.remove());
  row.append(keyInput, valueInput, del);
  return row;
}

function renderAttrRows(attrs) {
  npAttrs.innerHTML = "";
  Object.entries(attrs).forEach(([key, value]) => npAttrs.appendChild(attrRow(key, value)));
}

// 收集属性表：空的 key 或 value 自动忽略。
function collectAttrs() {
  const attrs = {};
  npAttrs.querySelectorAll(".np-attr-row").forEach((row) => {
    const key = row.querySelector(".np-attr-key").value.trim();
    const value = row.querySelector(".np-attr-val").value.trim();
    if (key && value) attrs[key] = value;
  });
  return attrs;
}

// 第二步：用户确认/编辑后点「确认上架」→ 字段 JSON + 图片以 multipart 提交，由后端 Pydantic 再次校验并保存。
async function confirmNewProduct(event) {
  event.preventDefault();
  const payload = {
    title: npTitle.value.trim(),
    price: Number(npPrice.value),
    category: npCategory.value,
    condition: npCondition.value.trim() || "九成新",
    stock: Number(npEditStock.value) || 1,
    short_description: npShort.value.trim(),
    long_description: npLong.value.trim(),
    attributes: collectAttrs(),
  };
  npConfirm.disabled = true;
  try {
    const form = new FormData();
    form.append("product", JSON.stringify(payload));
    if (npImage.files && npImage.files[0]) form.append("image", npImage.files[0]);
    const data = await jsonRequest("/api/merchant/products", { method: "POST", body: form });
    // 保存成功：收起编辑器、清空输入，展示已上架结果并刷新商品列表与经营概览。
    npEditor.hidden = true;
    npDesc.value = "";
    npImage.value = "";
    renderPublished(data);
    toast(`已上架 ${data.product_id}：${data.product.title}`);
    await Promise.all([
      searchListings(document.getElementById("listingQuery").value || ""),
      refreshOverview(),
    ]);
  } catch (error) {
    npAiNote.textContent = `保存失败：${error.message}`;
  } finally {
    npConfirm.disabled = false;
  }
}

// 已上架结果卡：标题、价格、分类、库存、描述与商品图（全部来自服务端返回的最终字段）。
function renderPublished(data) {
  const p = data.product || {};
  const image = p.image_url
    ? `<img class="np-preview-img" src="${esc(p.image_url)}" alt="商品图">`
    : "";
  npResult.innerHTML = `
    <div class="np-card">
      ${image}
      <div class="np-info">
        <div class="card-title">已上架：${esc(p.title)} <b>¥${Number(p.price).toFixed(2)}</b></div>
        <div class="card-sub">${esc(p.product_id)} · ${esc(p.category)} · 库存 ${Number(p.stock)} · ${esc(p.short_description)}</div>
        <div class="card-sub">${esc(p.long_description)}</div>
      </div>
    </div>`;
}

// ------------------------------------------------------------------ 事件绑定

sendBtn.addEventListener("click", () => sendMessage(chatInput.value));
chatInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendMessage(chatInput.value);
  }
});
document.getElementById("listingSearchBtn").addEventListener("click", () => {
  searchListings(document.getElementById("listingQuery").value || "");
});
document.getElementById("listingQuery").addEventListener("keydown", (event) => {
  if (event.key === "Enter") searchListings(event.target.value || "");
});
newProductForm.addEventListener("submit", requestDraft);
npEditor.addEventListener("submit", confirmNewProduct);
npAddAttr.addEventListener("click", () => npAttrs.appendChild(attrRow()));
npRegenerate.addEventListener("click", () => newProductForm.requestSubmit());
npImage.addEventListener("change", syncPreview);

init();
