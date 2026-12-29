// 中文导读：「我的订单」页面逻辑：凭 HttpOnly Cookie 调 GET /api/me/orders 只渲染自己的订单；
// 另外维护「默认收货地址」卡片（GET/PUT /api/me/address），下单弹窗会自动带出默认地址。
// 未登录/令牌过期显示登录引导，新注册用户没有订单时显示空态。

const ordersBody = document.getElementById("ordersBody");
const orderUser = document.getElementById("orderUser");
const orderCount = document.getElementById("orderCount");
const logoutBtn = document.getElementById("logoutBtn");
// 默认收货地址表单节点。
const addressCard = document.getElementById("addressCard");
const addressForm = document.getElementById("addressForm");
const addrName = document.getElementById("addrName");
const addrPhone = document.getElementById("addrPhone");
const addrCampus = document.getElementById("addrCampus");
const addrBuilding = document.getElementById("addrBuilding");
const addrRoom = document.getElementById("addrRoom");
const addrMsg = document.getElementById("addrMsg");

// 把服务端返回的默认地址填入表单；没有默认地址时清空并给提示。
function fillAddress(address) {
  addressCard.hidden = false;
  if (!address) {
    addressForm.reset();
    addrCampus.value = "主校区";
    addrMsg.textContent = "还没有默认地址，填写并保存后下单时会自动带出。";
    return;
  }
  addrName.value = address.receiver_name || "";
  addrPhone.value = address.receiver_phone || "";
  if (address.campus) addrCampus.value = address.campus;
  addrBuilding.value = address.building || "";
  addrRoom.value = address.room || "";
  addrMsg.textContent = address.address ? `当前默认地址：${address.address}` : "已保存，补全校区与宿舍楼后下单可自动带出。";
}

// 登录成功后拉取默认地址（未登录时不显示该卡片）。
async function loadAddress() {
  try {
    const data = await jsonRequest("/api/me/address");
    fillAddress(data.address);
  } catch {
    addressCard.hidden = true;
  }
}

// 保存默认地址：前端先做基本校验，后端 Pydantic 再严格校验（失败返回 422 中文原因）。
async function saveAddress(event) {
  event.preventDefault();
  const payload = {
    receiver_name: addrName.value.trim(),
    receiver_phone: addrPhone.value.trim(),
    campus: addrCampus.value,
    building: addrBuilding.value.trim(),
    room: addrRoom.value.trim(),
  };
  let problem = "";
  if (payload.receiver_name.length < 2) problem = "请填写收货人姓名（至少 2 个字）";
  else if (!/^1[3-9]\d{9}$/.test(payload.receiver_phone)) problem = "请填写 11 位手机号";
  else if (payload.building.length < 2) problem = "请填写宿舍楼/楼栋（至少 2 个字）";
  if (problem) {
    addrMsg.textContent = problem;
    return;
  }
  try {
    const data = await jsonRequest("/api/me/address", { method: "PUT", body: payload });
    fillAddress(data.address);
    addrMsg.textContent = `已保存：${data.address.address}`;
    toast("默认地址已保存，下单时会自动带出");
  } catch (error) {
    addrMsg.textContent = error.message;
  }
}

addressForm.addEventListener("submit", saveAddress);

// 订单状态英文枚举 → [中文文案, 徽标样式]（与店铺页订单卡保持一致的口径）。
const ORDER_STATUS = {
  processing: ["处理中", "muted"],
  shipped: ["已发货", "violet"],
  out_for_delivery: ["配送中", "violet"],
  delivered: ["已送达", ""],
  delayed: ["配送延误", "warn"],
  cancelled: ["已取消", "muted"],
  refunded: ["已退款", "muted"],
};

// 未登录或令牌失效时：清空列表，给出回首页登录的入口。
function showLoginHint() {
  orderUser.textContent = "未登录";
  orderCount.textContent = "—";
  logoutBtn.hidden = true;
  addressCard.hidden = true;
  ordersBody.innerHTML =
    '<div class="empty">请先登录后查看自己的订单。<a class="link-btn" href="/">去登录 →</a></div>';
}

// 单张订单卡：订单号 + 状态徽标 + 商品行 + 配送信息 + 合计。
function orderCard(order) {
  const [label, cls] = ORDER_STATUS[order.status] || [order.status, "muted"];
  const items = (order.items || [])
    .map(
      (item) => `
      <div class="order-line">
        <span class="order-line-title">${esc(item.title)}</span>
        <span class="order-line-meta">${Number(item.quantity)} × ${fmtMoney(item.price)}</span>
        <span class="order-line-total">${fmtMoney(Number(item.price) * Number(item.quantity))}</span>
      </div>`,
    )
    .join("");
  // 收货信息：真实下单订单有；演示/旧订单没有这一项就不显示。
  const ship = order.shipping || {};
  const shippingRow = ship.receiver_name
    ? `<div class="order-shipping">收货：${esc(ship.receiver_name)} ${esc(ship.receiver_phone)} · ${esc(ship.delivery_method_label || "")} · ${esc(ship.address || "")}</div>`
    : "";
  // tracking_url 来自只读 fixtures，仍先 esc 再放进 href，避免被注入 javascript: 协议。
  const tracking = order.tracking_url
    ? `<a class="link-btn" href="${esc(order.tracking_url)}" target="_blank" rel="noopener">查看物流 →</a>`
    : "";
  // 真实下单的订单带折扣：展示「商品小计 + 优惠 + 实付」，演示订单仍显示「合计」。
  const totalText =
    Number(order.discount) > 0
      ? `<span class="card-sub">商品 ${fmtMoney(order.subtotal)} · 优惠 -${fmtMoney(order.discount)}</span> 实付 ${fmtMoney(order.total)}`
      : `合计 ${fmtMoney(order.total)}`;
  return `
    <article class="order-card">
      <div class="order-head">
        <div>
          <b>订单 ${esc(order.order_id)}</b>
          <span class="card-sub"> · 下单于 ${esc(order.placed_at)}</span>
        </div>
        <span class="pill ${cls}">${esc(label)}</span>
      </div>
      <div class="order-items">${items}</div>
      ${shippingRow}
      <div class="order-foot">
        <span class="card-sub">${esc(order.estimated_delivery || "")}</span>
        <span class="order-total">${totalText}</span>
      </div>
      ${tracking ? `<div class="order-foot">${tracking}</div>` : ""}
    </article>`;
}

function renderOrders(orders) {
  orderCount.textContent = `${orders.length} 单`;
  if (!orders.length) {
    ordersBody.innerHTML =
      '<div class="empty">还没有订单。在集市里挑到好物并下单后会出现在这里。<a class="link-btn" href="/">去集市逛逛 →</a></div>';
    return;
  }
  ordersBody.innerHTML = `<div class="order-list">${orders.map(orderCard).join("")}</div>`;
}

// 启动：直接请求 /api/me/orders（登录态由 HttpOnly Cookie 携带）；
// 401 说明未登录、令牌过期或被吊销，清理本地缓存并提示登录。
async function initOrders() {
  try {
    const data = await jsonRequest("/api/me/orders");
    orderUser.textContent = `${data.name || data.user_id} · ${data.user_id}`;
    logoutBtn.hidden = false;
    renderOrders(data.orders || []);
    await loadAddress();
  } catch (error) {
    if (error.status === 401) {
      clearAuth();
      showLoginHint();
      return;
    }
    ordersBody.innerHTML = `<div class="empty">加载失败：${esc(error.message)}</div>`;
  }
}

logoutBtn.addEventListener("click", async () => {
  try {
    await jsonRequest("/api/auth/logout", { method: "POST", body: {} });
  } catch {
    /* 令牌可能已过期，本地清理即可 */
  }
  clearAuth();
  location.href = "/";
});

initOrders();
