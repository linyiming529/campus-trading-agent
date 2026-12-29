// 中文导读：郑大二手集市 C 端页面逻辑：创建会话、渲染聊天与 SSE 事件、展示商品/对比/券/结算卡片、管理购物车与长期记忆。

// 一、页面状态：会话 id、当前购物车、券方案、是否正在等回复（busy 用来禁用发送与按钮操作）。
const state = {
  sessionId: null,
  cart: { items: [], item_count: 0, subtotal: 0 },
  coupons: null,
  busy: false,
};

const chatScroll = document.getElementById("chatScroll");
const chatInput = document.getElementById("chatInput");
const sendBtn = document.getElementById("sendBtn");
const cartBody = document.getElementById("cartBody");
const memoryBody = document.getElementById("memoryBody");
const shopperPill = document.getElementById("shopper");
const cartCount = document.getElementById("cartCount");
// 认证相关节点：登录门禁、主布局、表单、退出按钮。
const authGate = document.getElementById("authGate");
const storeMain = document.getElementById("storeMain");
const authTitle = document.getElementById("authTitle");
const authForm = document.getElementById("authForm");
const authUser = document.getElementById("authUser");
const authPass = document.getElementById("authPass");
const authSubmit = document.getElementById("authSubmit");
const authError = document.getElementById("authError");
const logoutBtn = document.getElementById("logoutBtn");
const authTabs = Array.from(document.querySelectorAll(".auth-tab"));
const demoButtons = Array.from(document.querySelectorAll(".auth-demo .qbtn"));

// 订单状态英文枚举 → 中文展示文案。
const ORDER_STATUS = {
  processing: "处理中",
  shipped: "已发货",
  out_for_delivery: "配送中",
  delivered: "已送达",
  delayed: "配送延误",
  cancelled: "已取消",
  refunded: "已退款",
};

// 创建 DOM 节点的简写：标签名 + class + textContent。
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

// 二、认证门禁：登录 / 注册 / 演示账号填充；令牌与用户信息存 localStorage（见 common.js）。
let authMode = "login";

// 切换登录/注册文案与密码自动填充提示。
function syncAuthMode() {
  authTabs.forEach((tab) => tab.classList.toggle("on", tab.dataset.mode === authMode));
  const isLogin = authMode === "login";
  authTitle.textContent = isLogin ? "登录郑大二手集市" : "注册集市账号";
  authSubmit.textContent = isLogin ? "登录" : "注册并登录";
  authPass.autocomplete = isLogin ? "current-password" : "new-password";
  authError.textContent = "";
}

function showAuthGate() {
  authGate.hidden = false;
  storeMain.hidden = true;
  logoutBtn.hidden = true;
  shopperPill.textContent = "未登录";
}

function showStoreMain() {
  authGate.hidden = true;
  storeMain.hidden = false;
  logoutBtn.hidden = false;
}

// 绑定门禁表单：提交时按 authMode 调登录或注册接口，成功后保存令牌并进入店铺。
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
      showStoreMain();
      await startStore();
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

// 三、进入店铺：POST /api/session 创建会话（身份来自令牌，不再由请求体自报）→ 拉购物车与记忆。
async function startStore() {
  state.sessionId = null;
  renderWelcome();
  try {
    const session = await jsonRequest("/api/session", { method: "POST", body: {} });
    // 保存 session_id，后续请求都放进 X-Session-Id 请求头。
    state.sessionId = session.session_id;
    shopperPill.textContent = `${session.name || "访客"} · ${session.tier || "普通访客"}`;
    saveAuth(session); // 用服务端画像刷新本地缓存的展示名
  } catch (error) {
    if (error.status === 401) {
      // 令牌过期或被注销：清掉本地令牌回到登录门禁。
      clearAuth();
      showAuthGate();
      return;
    }
    shopperPill.textContent = "会话创建失败";
    chatScroll.innerHTML = `<div class="welcome"><h3>无法连接后端</h3><p>${esc(error.message)}</p></div>`;
    return;
  }
  await Promise.all([refreshCart(), refreshMemory()]);
  chatInput.focus();
}

// 四、启动：先用 /api/auth/me 检查登录态（令牌在 HttpOnly Cookie 里，JS 读不到）；
// 已登录直接进店铺，未登录（401）显示登录/注册门禁。
async function init() {
  bindAuthGate();
  try {
    await jsonRequest("/api/auth/me");
  } catch {
    showAuthGate();
    return;
  }
  showStoreMain();
  const remembered = getRememberedUser();
  if (remembered && remembered.name) shopperPill.textContent = remembered.name;
  startStore();
}

// 欢迎区的四个快捷问题按钮，点击后直接调用 sendMessage。
function renderWelcome() {
  chatScroll.innerHTML = "";
  const box = el("div", "welcome");
  box.innerHTML = `
    <h3>你好，我是郑大二手小助手</h3>
    <p>帮你找校园好物、比参数、算优惠券怎么凑单，也能查订单和退换政策。</p>
    <div class="quick-prompts">
      <button class="qbtn" data-q="社团露营想买顶双人帐篷，预算 250 元以内">250 元内的双人帐篷</button>
      <button class="qbtn" data-q="我的订单到哪了？有没有延误？">我的订单到哪了</button>
      <button class="qbtn" data-q="退货运费谁承担？">退货运费怎么算</button>
      <button class="qbtn" data-q="我平时喝黑咖啡，帮我记住这个偏好">记住我的饮品偏好</button>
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

// 拉取购物车与券方案；GET /api/cart 会把推荐凑单品记入会话 provenance。
async function refreshCart() {
  if (!state.sessionId) return;
  try {
    const data = await jsonRequest("/api/cart", {}, state.sessionId);
    state.cart = data.cart;
    state.coupons = data.coupons;
    renderCart();
  } catch (error) {
    cartBody.innerHTML = `<div class="empty">${esc(error.message)}</div>`;
  }
}

// 拉取长期记忆并渲染到右侧“记住的偏好”。
async function refreshMemory() {
  if (!state.sessionId) return;
  try {
    const data = await jsonRequest("/api/memory", {}, state.sessionId);
    renderMemory(data.facts || []);
  } catch {
    memoryBody.innerHTML = `<div class="empty">记忆加载失败</div>`;
  }
}

// ------------------------------------------------------------------ 购物车与优惠券

// 三、购物车渲染：件数、每行（数量步进/移除）、小计、券提示与操作按钮。
function renderCart() {
  const cart = state.cart || { items: [], item_count: 0, subtotal: 0 };
  cartCount.textContent = `${cart.item_count} 件`;
  cartBody.innerHTML = "";
  if (!cart.items.length) {
    cartBody.appendChild(el("div", "empty", "购物车还是空的，和助手聊聊想买什么吧。"));
    return;
  }
  const list = el("div", "cart-items");
  cart.items.forEach((item) => {
    const row = el("div", "cart-line");
    const top = el("div", "cart-line-top");
    top.appendChild(el("span", "", item.title));
    top.appendChild(el("b", "", fmtMoney(item.line_total)));
    row.appendChild(top);
    const sub = el("div", "cart-line-sub");
    const qty = el("div", "qty");
    const minus = el("button", "", "−");
    const count = el("span", "", String(item.quantity));
    const plus = el("button", "", "+");
    minus.type = "button";
    plus.type = "button";
    minus.addEventListener("click", () => updateQty(item.product_id, item.quantity - 1));
    plus.addEventListener("click", () => updateQty(item.product_id, item.quantity + 1));
    qty.appendChild(minus);
    qty.appendChild(count);
    qty.appendChild(plus);
    sub.appendChild(qty);
    const remove = el("button", "link-btn", "移除");
    remove.type = "button";
    remove.addEventListener("click", () => removeItem(item.product_id));
    sub.appendChild(remove);
    row.appendChild(sub);
    list.appendChild(row);
  });
  cartBody.appendChild(list);

  const total = el("div", "cart-total");
  total.appendChild(el("span", "", "小计"));
  total.appendChild(el("span", "", fmtMoney(cart.subtotal)));
  cartBody.appendChild(total);

  // 券提示：applied 表示已满足门槛；next 表示再凑多少可用下一张券。
  const plan = state.coupons;
  if (plan) {
    if (plan.applied) {
      const hint = el("div", "coupon-hint ok");
      hint.textContent = `已满足 ${plan.applied.name}，立减 ${fmtMoney(plan.applied.discount)}，预计实付 ${fmtMoney(plan.applied.pay_after)}`;
      cartBody.appendChild(hint);
    }
    if (plan.next) {
      const hint = el("div", "coupon-hint");
      hint.textContent = `再凑 ${fmtMoney(plan.next.gap)} 可用「${plan.next.name}」立减 ${fmtMoney(plan.next.discount)}`;
      cartBody.appendChild(hint);
    }
  }

  const actions = el("div", "cart-actions");
  const couponBtn = el("button", "btn", "问助手怎么凑单");
  couponBtn.type = "button";
  couponBtn.addEventListener("click", () => sendMessage("帮我看看现在怎么用优惠券最划算，还差多少可以凑单？"));
  const checkoutBtn = el("button", "btn primary", "微信支付下单");
  checkoutBtn.type = "button";
  checkoutBtn.addEventListener("click", startWechatPay);
  actions.appendChild(couponBtn);
  actions.appendChild(checkoutBtn);
  cartBody.appendChild(actions);
}

// 数量 +/-：POST /api/cart/update，后端返回最新购物车与券方案。
async function updateQty(productId, quantity) {
  if (state.busy) return;
  try {
    const data = await jsonRequest(
      "/api/cart/update",
      { method: "POST", body: { product_id: productId, quantity: Math.max(0, quantity) } },
      state.sessionId,
    );
    state.cart = data.cart;
    state.coupons = data.coupons;
    renderCart();
  } catch (error) {
    toast(error.message);
  }
}

// 移除一行：POST /api/cart/remove。
async function removeItem(productId) {
  if (state.busy) return;
  try {
    const data = await jsonRequest(
      "/api/cart/remove",
      { method: "POST", body: { product_id: productId } },
      state.sessionId,
    );
    state.cart = data.cart;
    state.coupons = data.coupons;
    renderCart();
  } catch (error) {
    toast(error.message);
  }
}

// 页面按钮加购：POST /api/cart/add；后端仍会走 gates 的 provenance/规格/上限校验。
async function addToCart(productId, quantity = 1) {
  if (state.busy) return false;
  try {
    const data = await jsonRequest(
      "/api/cart/add",
      { method: "POST", body: { product_id: productId, quantity } },
      state.sessionId,
    );
    state.cart = data.cart;
    state.coupons = data.coupons;
    renderCart();
    toast("已加入购物车");
    return true;
  } catch (error) {
    toast(error.message);
    return false;
  }
}

// ------------------------------------------------------------------ 记忆

// 四、长期记忆渲染：每条可修改（PATCH /api/memory）或删除（DELETE /api/memory）。
function renderMemory(facts = null) {
  if (facts === null) {
    // 没有传入时不主动重绘，避免闪烁
    return;
  }
  memoryBody.innerHTML = "";
  if (!facts.length) {
    memoryBody.appendChild(el("div", "empty", "还没有保存的偏好。告诉助手你的口味、家庭成员或尺码，它会记住。"));
    return;
  }
  const list = el("div", "memory-list");
  facts.forEach((fact) => {
    const row = el("div", "memory-item");
    const text = el("div");
    text.appendChild(el("b", "", fact.key));
    text.appendChild(el("span", "", fact.value));
    const ops = el("div", "ops");
    const edit = el("button", "", "改");
    edit.type = "button";
    edit.addEventListener("click", async () => {
      const next = window.prompt("修改这条记忆：", fact.value);
      if (!next || next.trim() === "" || next === fact.value) return;
      try {
        await jsonRequest("/api/memory", { method: "PATCH", body: { key: fact.key, value: next.trim() } }, state.sessionId);
        toast("已更新记忆");
        refreshMemory();
      } catch (error) {
        toast(error.message);
      }
    });
    const del = el("button", "del", "删");
    del.type = "button";
    del.addEventListener("click", async () => {
      try {
        await jsonRequest("/api/memory", { method: "DELETE", body: { key: fact.key } }, state.sessionId);
        toast("已删除记忆");
        refreshMemory();
      } catch (error) {
        toast(error.message);
      }
    });
    ops.appendChild(edit);
    ops.appendChild(del);
    row.appendChild(text);
    row.appendChild(ops);
    list.appendChild(row);
  });
  memoryBody.appendChild(list);
}

// ------------------------------------------------------------------ 聊天与卡片

// 五、发送一条消息：渲染用户气泡 → 创建助手消息区 → 用 streamChat 消费 SSE 事件。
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

  // pendingTrace 记录每个 tool_call 对应的轨迹行，tool_result 到来时原地更新状态。
  const view = createAssistantView(chatScroll);
  const pendingTrace = new Map();
  let finalCostLine = null;

  try {
    await streamChat(
      "/api/chat",
      text,
      state.sessionId,
      (event) => {
        // 事件处理：text_delta 追加文本；tool_call 显示进行中；tool_result 标为完成/失败/被拦截；
        // ui 追加卡片；cart_update 刷新购物车；error 显示错误；turn_complete 记录耗时与 token。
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
          if (line) {
            line.className = `trace-line ${cls}`.trim();
            line.textContent = `${prefix}：${label} — ${event.data.summary || ""}`;
          } else {
            view.addTrace(`${prefix}：${label} — ${event.data.summary || ""}`, cls);
          }
        // 服务端已用权威数据补全好的卡片 payload，前端只负责按 component 渲染。
        } else if (event.type === "ui") {
          const card = renderCard(event.data.component, event.data.payload);
          if (card) view.appendCard(card);
        } else if (event.type === "cart_update") {
          state.cart = event.data.cart;
          renderCart();
          refreshCart();
        } else if (event.type === "error") {
          view.appendError(event.data.message || "发生了一些问题");
        } else if (event.type === "turn_complete") {
          finalCostLine = event.data;
        }
      },
    );
    // 在对话流末尾打印一条“回合完成”统计行。
    if (finalCostLine && finalCostLine.elapsed_ms != null) {
      const usage = finalCostLine.usage || {};
      view.addTrace(`回合完成 · ${finalCostLine.elapsed_ms}ms · 输出 ${usage.output_tokens || 0} tokens`);
    }
  } catch (error) {
    if (error.status === 401) {
      // 令牌过期或被注销：清掉本地登录态并刷新回登录门禁。
      clearAuth();
      location.reload();
      return;
    }
    view.appendError(error.message);
  } finally {
    view.finish();
    state.busy = false;
    sendBtn.disabled = false;
    await refreshCart();
    await refreshMemory();
    chatScroll.scrollTop = chatScroll.scrollHeight;
  }
}

// 六、生成式卡片分发：ui 事件的 component 名 → 对应渲染函数（未知组件忽略）。
function renderCard(component, payload) {
  if (component === "products") return renderProductsCard(payload);
  if (component === "comparison") return renderComparisonCard(payload);
  if (component === "coupons") return renderCouponsCard(payload);
  if (component === "checkout") return renderCheckoutCard(payload);
  if (component === "order_status") return renderOrderStatusCard(payload);
  return null;
}

// 商品按钮：有规格时引导用户先问助手选规格；缺货禁用；否则点“加入购物车”走按钮接口。
function addButtonFor(product) {
  const btn = el("button", "btn primary");
  btn.type = "button";
  if (product.has_options) {
    btn.textContent = "有规格 · 告诉助手需求";
    btn.addEventListener("click", () => sendMessage(`我想买「${product.title}」，帮我看看该选哪个规格`));
    return btn;
  }
  if (Number(product.stock) <= 0) {
    btn.textContent = "暂时缺货";
    btn.disabled = true;
    return btn;
  }
  btn.textContent = "加入购物车";
  btn.addEventListener("click", () => addToCart(product.product_id, 1));
  return btn;
}

// 商品卡：标题、规格、价格、库存、推荐理由与加购按钮，全部来自服务端 payload。
function renderProductsCard(payload) {
  const card = el("div", "card");
  const title = el("div", "card-title");
  title.appendChild(el("span", "", payload.title || "为你挑选的商品"));
  card.appendChild(title);
  const grid = el("div", "product-grid");
  (payload.items || []).forEach((product) => {
    const box = el("div", "product-card");
    // 有商品图（AI 新增的商品）就直接展示图片；内置商品没有图，沿用文字缩略块。
    if (product.image_url) {
      const img = document.createElement("img");
      img.className = "thumb thumb-img";
      img.src = product.image_url;
      img.alt = product.title;
      img.loading = "lazy";
      box.appendChild(img);
    } else {
      box.appendChild(el("div", "thumb", product.title.slice(0, 8)));
    }
    box.appendChild(el("div", "product-title", product.title));
    if (product.option_values && Object.keys(product.option_values).length) {
      box.appendChild(el("div", "card-sub", Object.entries(product.option_values).map(([k, v]) => `${k}：${v}`).join(" / ")));
    }
    const meta = el("div", "product-meta");
    meta.appendChild(el("span", "price", fmtMoney(product.price).slice(1)));
    meta.appendChild(el("span", "card-sub", Number(product.stock) > 0 ? "有货" : "缺货"));
    box.appendChild(meta);
    if (product.reason) box.appendChild(el("div", "reason", product.reason));
    box.appendChild(addButtonFor(product));
    grid.appendChild(box);
  });
  card.appendChild(grid);
  return card;
}

// 对比卡：候选并排展示价格/评分/简介/理由；底部显示价差。
function renderComparisonCard(payload) {
  const card = el("div", "card");
  card.appendChild(el("div", "card-title", payload.title || "候选商品对比"));
  const grid = el("div", "compare-grid");
  (payload.items || []).forEach((item) => {
    const col = el("div", "compare-col");
    col.appendChild(el("div", "product-title", item.title));
    const meta = el("div", "product-meta");
    meta.appendChild(el("span", "price", fmtMoney(item.price).slice(1)));
    meta.appendChild(el("span", "card-sub", `评分 ${item.rating}`));
    col.appendChild(meta);
    col.appendChild(el("div", "card-sub", item.short_description || ""));
    if (item.reason) col.appendChild(el("div", "reason", item.reason));
    col.appendChild(addButtonFor(item));
    grid.appendChild(col);
  });
  card.appendChild(grid);
  const delta = payload.price_delta;
  if (delta && delta.amount > 0) {
    card.appendChild(el("div", "card-sub", `价差：最贵比最便宜高 ${fmtMoney(delta.amount)}`));
  }
  return card;
}

// 优惠券卡：当前可用券、下一张可凑券与凑单品；“加入购物车凑单”后会再问一次助手重算。
function renderCouponsCard(payload) {
  const card = el("div", "card");
  card.appendChild(el("div", "card-title", "优惠券与凑单"));
  if (!payload.cart_subtotal) {
    card.appendChild(el("div", "card-sub", "购物车还是空的，先挑选商品再加购就能计算优惠。"));
    return card;
  }
  card.appendChild(el("div", "card-sub", `当前购物车小计：${fmtMoney(payload.cart_subtotal)}`));
  if (payload.applied) {
    const row = el("div", "coupon-row");
    row.appendChild(el("span", "", `可用：${payload.applied.name}`));
    row.appendChild(el("b", "", `减 ${fmtMoney(payload.applied.discount)}`));
    card.appendChild(row);
    card.appendChild(el("div", "card-sub", `预计实付：${fmtMoney(payload.applied.pay_after)}`));
  }
  if (payload.next) {
    const next = payload.next;
    card.appendChild(
      el("div", "card-sub", `还可凑单：再买 ${fmtMoney(next.gap)} 可用「${next.name}」立减 ${fmtMoney(next.discount)}`),
    );
    const addonBox = el("div");
    (next.addons || []).forEach((addon) => {
      const row = el("div", "coupon-addon");
      row.appendChild(el("span", "", `${addon.title} · ${fmtMoney(addon.price)}`));
      const btn = el("button", "btn", "加入购物车凑单");
      btn.type = "button";
      btn.addEventListener("click", async () => {
        const ok = await addToCart(addon.product_id, 1);
        if (ok) sendMessage("帮我更新一下现在最划算的优惠券和凑单情况");
      });
      row.appendChild(btn);
      addonBox.appendChild(row);
    });
    card.appendChild(addonBox);
    card.appendChild(
      el("div", "card-sub", `凑单需多花 ${fmtMoney(next.extra_spend)}，凑后预计实付 ${fmtMoney(next.pay_after)}`),
    );
  }
  if (!payload.applied && !payload.next) {
    card.appendChild(el("div", "card-sub", "当前没有满足或接近门槛的优惠券。"));
  }
  return card;
}

// 结算预览卡：展示购物车与合计；点「微信支付下单」弹出扫码弹窗，确认后真实生成订单。
function renderCheckoutCard(payload) {
  const card = el("div", "card");
  card.appendChild(el("div", "card-title", "结算预览"));
  const cart = payload.cart || { items: [], subtotal: 0, item_count: 0 };
  const list = el("div", "cart-items");
  cart.items.forEach((item) => {
    const row = el("div", "cart-line-top");
    row.appendChild(el("span", "", `${item.title} × ${item.quantity}`));
    row.appendChild(el("b", "", fmtMoney(item.line_total)));
    list.appendChild(row);
  });
  card.appendChild(list);
  const total = el("div", "cart-total");
  total.appendChild(el("span", "", `合计（${cart.item_count} 件）`));
  total.appendChild(el("span", "", fmtMoney(cart.subtotal)));
  card.appendChild(total);
  card.appendChild(el("div", "card-sub", payload.note || "点击下方按钮使用微信扫码支付，确认后生成真实订单。"));
  const btn = el("button", "btn primary", "微信支付下单");
  btn.type = "button";
  btn.addEventListener("click", startWechatPay);
  card.appendChild(btn);
  return card;
}

// 订单状态卡：订单号、状态徽标、下单时间、商品行与预计送达。
function renderOrderStatusCard(payload) {
  const order = payload.order || {};
  const card = el("div", "card");
  const title = el("div", "card-title");
  title.appendChild(el("span", "", `订单 ${order.order_id}`));
  title.appendChild(el("span", "pill " + (order.status === "delayed" ? "danger" : ""), ORDER_STATUS[order.status] || order.status));
  card.appendChild(title);
  const payText = Number(order.discount) > 0
    ? `下单时间：${order.placed_at} · 已优惠 ${fmtMoney(order.discount)}，实付 ${fmtMoney(order.total)}`
    : `下单时间：${order.placed_at} · 合计 ${fmtMoney(order.total)}`;
  card.appendChild(el("div", "card-sub", payText));
  (order.items || []).forEach((item) => {
    card.appendChild(el("div", "cart-line-top", ""));
    const last = card.lastChild;
    last.appendChild(el("span", "", `${item.title} × ${item.quantity}`));
    last.appendChild(el("b", "", fmtMoney(item.price * item.quantity)));
  });
  const shipInfo = order.shipping || {};
  if (shipInfo.receiver_name) {
    card.appendChild(
      el(
        "div",
        "card-sub",
        `收货：${shipInfo.receiver_name} ${shipInfo.receiver_phone} · ${shipInfo.delivery_method_label || ""} · ${shipInfo.address || ""}`,
      ),
    );
  }
  if (order.estimated_delivery) {
    card.appendChild(el("div", "card-sub", `配送：${order.estimated_delivery}`));
  }
  return card;
}

// ------------------------------------------------------------------ 微信扫码支付（模拟）

// 点击「微信支付下单」：先向后端发起支付单（只算金额、不扣库存、不建单），再弹出扫码弹窗。
async function startWechatPay() {
  if (state.busy) return;
  if (!state.sessionId) {
    toast("会话尚未建立，请稍后再试");
    return;
  }
  try {
    // 同时拿支付单与用户的默认收货地址：弹窗打开时自动带出姓名/手机号/校区/宿舍楼/房间。
    const [data, addressData] = await Promise.all([
      jsonRequest("/api/checkout/pay", { method: "POST", body: {} }, state.sessionId),
      jsonRequest("/api/me/address").catch(() => ({ address: null })),
    ]);
    openWechatPayModal(data.payment, addressData.address || null);
  } catch (error) {
    toast(error.message);
  }
}

// 画一张仿真二维码（canvas 本地绘制，不请求外部图片）：三个定位角 + 由内容哈希决定的点阵。
function drawPseudoQr(canvas, content) {
  const modules = 29;
  const cell = 8;
  const quiet = 2;
  const size = (modules + quiet * 2) * cell;
  canvas.width = size;
  canvas.height = size;
  const ctx = canvas.getContext("2d");
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, size, size);
  // 用内容做 FNV-1a 哈希当随机种子：同一支付单每次画出来一样，不同支付单图案不同。
  let seed = 2166136261;
  for (let i = 0; i < content.length; i += 1) {
    seed ^= content.charCodeAt(i);
    seed = Math.imul(seed, 16777619) >>> 0;
  }
  const random = () => {
    seed ^= seed << 13;
    seed >>>= 0;
    seed ^= seed >>> 17;
    seed ^= seed << 5;
    seed >>>= 0;
    return seed / 4294967296;
  };
  const inFinder = (x, y) =>
    (x < 8 && y < 8) || (x >= modules - 8 && y < 8) || (x < 8 && y >= modules - 8);
  ctx.fillStyle = "#111111";
  for (let y = 0; y < modules; y += 1) {
    for (let x = 0; x < modules; x += 1) {
      if (inFinder(x, y)) continue;
      if (random() < 0.47) ctx.fillRect((quiet + x) * cell, (quiet + y) * cell, cell, cell);
    }
  }
  const finder = (ox, oy) => {
    ctx.fillStyle = "#111111";
    ctx.fillRect((quiet + ox) * cell, (quiet + oy) * cell, 7 * cell, 7 * cell);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect((quiet + ox + 1) * cell, (quiet + oy + 1) * cell, 5 * cell, 5 * cell);
    ctx.fillStyle = "#111111";
    ctx.fillRect((quiet + ox + 2) * cell, (quiet + oy + 2) * cell, 3 * cell, 3 * cell);
  };
  finder(0, 0);
  finder(modules - 7, 0);
  finder(0, modules - 7);
  // 中央留白 + 绿色 ¥ 标识。
  ctx.fillStyle = "#ffffff";
  ctx.fillRect((quiet + 11) * cell, (quiet + 11) * cell, 7 * cell, 7 * cell);
  ctx.fillStyle = "#07c160";
  ctx.fillRect((quiet + 12) * cell, (quiet + 12) * cell, 5 * cell, 5 * cell);
  ctx.fillStyle = "#ffffff";
  ctx.font = `bold ${cell * 3.2}px sans-serif`;
  ctx.textAlign = "center";
  ctx.textBaseline = "middle";
  ctx.fillText("¥", (quiet + 14.5) * cell, (quiet + 14.6) * cell);
}

// 弹出微信支付扫码弹窗：金额、优惠、支付单号、二维码、倒计时与收货信息。
// defaultAddress 是用户的默认地址（GET /api/me/address），用来预填收货人/手机号/校区/宿舍楼/房间。
// 点「我已完成支付」→ POST /api/checkout/confirm，服务端扣库存、写订单、清购物车并保存默认地址。
function openWechatPayModal(payment, defaultAddress) {
  const mask = el("div", "pay-mask");
  const modal = el("div", "pay-modal");
  const head = el("div", "pay-header");
  head.appendChild(el("span", "pay-logo", "微"));
  head.appendChild(el("span", "", "微信支付"));
  modal.appendChild(head);

  const body = el("div", "pay-body");
  body.appendChild(el("div", "pay-amount", fmtMoney(payment.amount)));
  const couponLine =
    Number(payment.discount) > 0
      ? `商品小计 ${fmtMoney(payment.subtotal)} · ${payment.coupon_name || "优惠券"}已减 ${fmtMoney(payment.discount)}`
      : "未使用优惠券";
  body.appendChild(el("div", "pay-sub", couponLine));
  body.appendChild(el("div", "pay-merchant", "郑大二手集市 · 校园二手交易"));

  const qrWrap = el("div", "pay-qr");
  const canvas = document.createElement("canvas");
  drawPseudoQr(canvas, payment.qr_content || payment.payment_id);
  qrWrap.appendChild(canvas);
  body.appendChild(qrWrap);
  body.appendChild(el("div", "pay-tip", "请使用微信「扫一扫」扫描二维码"));
  body.appendChild(el("div", "pay-meta", `支付单号 ${payment.payment_id}`));
  const countdown = el("div", "pay-countdown", "");
  body.appendChild(countdown);

  // 收货信息表单：姓名 + 手机号 + 配送方式；快递配送填「校区 / 宿舍楼 / 房间号」三项。
  // 打开弹窗时用用户的默认地址预填；确认支付成功后本次收货信息会自动保存为默认地址。
  const defaults = defaultAddress || {};
  const hasDefaultAddress = Boolean(defaults.campus && defaults.building);
  const shipBox = el("div", "pay-ship");
  const shipHead = el("div", "pay-ship-title");
  shipHead.append("收货信息");
  shipHead.appendChild(el("span", "pay-ship-hint", "确认支付后保存为默认地址"));
  shipBox.appendChild(shipHead);
  const shipRow = el("div", "pay-ship-row");
  const nameInput = el("input", "pay-input");
  nameInput.placeholder = "收货人姓名";
  nameInput.maxLength = 20;
  nameInput.autocomplete = "name";
  nameInput.value = defaults.receiver_name || "";
  const phoneInput = el("input", "pay-input");
  phoneInput.placeholder = "手机号（11 位）";
  phoneInput.maxLength = 11;
  phoneInput.inputMode = "numeric";
  phoneInput.autocomplete = "tel";
  phoneInput.value = defaults.receiver_phone || "";
  shipRow.append(nameInput, phoneInput);
  shipBox.appendChild(shipRow);

  const methodRow = el("div", "pay-ship-methods");
  const pickupLabel = el("label", "pay-radio");
  const pickupRadio = document.createElement("input");
  pickupRadio.type = "radio";
  pickupRadio.name = "payDelivery";
  pickupRadio.value = "pickup";
  pickupLabel.append(pickupRadio, " 校园自提（免运费）");
  const expressLabel = el("label", "pay-radio");
  const expressRadio = document.createElement("input");
  expressRadio.type = "radio";
  expressRadio.name = "payDelivery";
  expressRadio.value = "express";
  expressLabel.append(expressRadio, " 快递配送");
  methodRow.append(pickupLabel, expressLabel);
  shipBox.appendChild(methodRow);

  // 校区下拉 + 宿舍楼 + 房间号（仅快递配送时显示；默认地址有校区楼栋时默认选快递）。
  const addrBox = el("div", "pay-addr-box");
  const campusSelect = el("select", "pay-input");
  ["主校区", "南校区", "北校区", "东校区"].forEach((name) => {
    const option = document.createElement("option");
    option.value = name;
    option.textContent = name;
    campusSelect.appendChild(option);
  });
  campusSelect.value = defaults.campus || "主校区";
  const buildingInput = el("input", "pay-input");
  buildingInput.placeholder = "宿舍楼（例：松园 8 号楼）";
  buildingInput.maxLength = 30;
  buildingInput.value = defaults.building || "";
  const roomInput = el("input", "pay-input");
  roomInput.placeholder = "房间号（可选）";
  roomInput.maxLength = 10;
  roomInput.value = defaults.room || "";
  const campusField = el("label", "pay-field");
  campusField.append("校区", campusSelect);
  const buildingField = el("label", "pay-field");
  buildingField.append("宿舍楼", buildingInput);
  const roomField = el("label", "pay-field");
  roomField.append("房间号", roomInput);
  addrBox.append(campusField, buildingField, roomField);
  shipBox.appendChild(addrBox);
  const pickupTip = el("div", "pay-pickup-tip", "自提点：郑大二手集市校内自提点（菜鸟驿站旁）");
  shipBox.appendChild(pickupTip);
  body.appendChild(shipBox);

  // 有默认地址时默认用快递配送（地址已填好）；否则默认校园自提。
  expressRadio.checked = hasDefaultAddress;
  pickupRadio.checked = !hasDefaultAddress;
  addrBox.hidden = !hasDefaultAddress;
  pickupTip.hidden = hasDefaultAddress;
  expressRadio.addEventListener("change", () => {
    if (expressRadio.checked) {
      addrBox.hidden = false;
      pickupTip.hidden = true;
    }
  });
  pickupRadio.addEventListener("change", () => {
    if (pickupRadio.checked) {
      addrBox.hidden = true;
      pickupTip.hidden = false;
    }
  });
  const selectedMethod = () => (expressRadio.checked ? "express" : "pickup");

  const errorBox = el("div", "pay-error", "");
  errorBox.hidden = true;
  body.appendChild(errorBox);

  const actions = el("div", "pay-actions");
  const cancelBtn = el("button", "btn", "取消");
  cancelBtn.type = "button";
  const confirmBtn = el("button", "btn pay-confirm", "我已完成支付");
  confirmBtn.type = "button";
  actions.append(cancelBtn, confirmBtn);
  body.appendChild(actions);
  body.appendChild(el("div", "pay-note", "演示环境：模拟微信扫码确认，不会真实扣款"));
  modal.appendChild(body);
  mask.appendChild(modal);
  document.body.appendChild(mask);

  let timer = null;
  let closed = false;
  const deadline = Date.now() + Math.max(0, Number(payment.ttl_seconds) || 0) * 1000;

  function stopTimer() {
    if (timer) {
      clearInterval(timer);
      timer = null;
    }
  }

  function close() {
    if (closed) return;
    closed = true;
    stopTimer();
    mask.remove();
  }

  function tick() {
    const left = Math.max(0, Math.round((deadline - Date.now()) / 1000));
    const mm = String(Math.floor(left / 60)).padStart(2, "0");
    const ss = String(left % 60).padStart(2, "0");
    countdown.textContent = left > 0 ? `支付码有效期 ${mm}:${ss}` : "支付码已过期，请关闭后重新发起支付";
    if (left <= 0) {
      stopTimer();
      confirmBtn.disabled = true;
    }
  }

  async function confirm() {
    errorBox.hidden = true;
    const receiverName = nameInput.value.trim();
    const receiverPhone = phoneInput.value.trim();
    const deliveryMethod = selectedMethod();
    const campus = deliveryMethod === "express" ? campusSelect.value : "";
    const building = deliveryMethod === "express" ? buildingInput.value.trim() : "";
    const room = deliveryMethod === "express" ? roomInput.value.trim() : "";
    // 前端先做一遍便宜校验（后端 checkout.parse_shipping 还会再严格校验一次）。
    let problem = "";
    if (receiverName.length < 2) problem = "请填写收货人姓名（至少 2 个字）";
    else if (!/^1[3-9]\d{9}$/.test(receiverPhone)) problem = "请填写 11 位手机号";
    else if (deliveryMethod === "express" && building.length < 2) problem = "快递配送请填写宿舍楼/楼栋（至少 2 个字）";
    if (problem) {
      errorBox.textContent = problem;
      errorBox.hidden = false;
      return;
    }
    confirmBtn.disabled = true;
    confirmBtn.textContent = "正在确认支付…";
    try {
      const data = await jsonRequest(
        "/api/checkout/confirm",
        {
          method: "POST",
          body: {
            payment_id: payment.payment_id,
            receiver_name: receiverName,
            receiver_phone: receiverPhone,
            delivery_method: deliveryMethod,
            campus,
            building,
            room,
          },
        },
        state.sessionId,
      );
      close();
      await afterOrderPaid(data);
    } catch (error) {
      errorBox.textContent = error.message;
      errorBox.hidden = false;
      confirmBtn.textContent = "我已完成支付";
      // 支付码过期 / 库存不足需要重新发起支付：保持禁用，关闭弹窗后重新点「微信支付下单」。
      confirmBtn.disabled = error.status === 409 && /过期|库存不足/.test(error.message);
    }
  }

  cancelBtn.addEventListener("click", close);
  confirmBtn.addEventListener("click", confirm);
  mask.addEventListener("click", (event) => {
    if (event.target === mask) close();
  });
  tick();
  timer = setInterval(tick, 1000);
}

// 支付成功收尾：刷新购物车（后端已清空），在聊天区追加订单成功卡。
async function afterOrderPaid(data) {
  const order = data.order || {};
  await refreshCart();
  await refreshMemory();
  renderOrderCreatedCard(order);
  chatScroll.scrollTop = chatScroll.scrollHeight;
  toast(`支付成功，已生成订单 ${order.order_id || ""}`);
}

// 下单成功卡：订单号、商品行、优惠/实付、配送信息与「查看我的订单」入口。
function renderOrderCreatedCard(order) {
  const card = el("div", "card order-created");
  const title = el("div", "card-title");
  title.appendChild(el("span", "", `下单成功 · 订单 ${order.order_id || ""}`));
  title.appendChild(el("span", "pill ok", "支付成功"));
  card.appendChild(title);
  (order.items || []).forEach((item) => {
    const row = el("div", "cart-line-top");
    row.appendChild(el("span", "", `${item.title} × ${item.quantity}`));
    row.appendChild(el("b", "", fmtMoney(Number(item.price) * Number(item.quantity))));
    card.appendChild(row);
  });
  const total = el("div", "cart-total");
  total.appendChild(el("span", "", Number(order.discount) > 0 ? `已优惠 ${fmtMoney(order.discount)} · 实付` : "实付"));
  total.appendChild(el("span", "", fmtMoney(order.total)));
  card.appendChild(total);
  const shipInfo = order.shipping || {};
  if (shipInfo.receiver_name) {
    card.appendChild(
      el(
        "div",
        "card-sub",
        `收货：${shipInfo.receiver_name} ${shipInfo.receiver_phone} · ${shipInfo.delivery_method_label || ""} · ${shipInfo.address || ""}`,
      ),
    );
  }
  if (order.estimated_delivery) {
    card.appendChild(el("div", "card-sub", order.estimated_delivery));
  }
  const link = el("a", "link-btn", "查看我的订单 →");
  link.href = "/orders";
  card.appendChild(link);
  chatScroll.appendChild(card);
}

// ------------------------------------------------------------------ 输入事件

sendBtn.addEventListener("click", () => sendMessage(chatInput.value));
chatInput.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    sendMessage(chatInput.value);
  }
});
chatInput.addEventListener("input", () => {
  chatInput.style.height = "auto";
  chatInput.style.height = `${Math.min(chatInput.scrollHeight, 120)}px`;
});

init();
