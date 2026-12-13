// 前端只和“你们自己的后端”通信，从不接触 pt_ 商户密钥。
const $ = (id) => document.getElementById(id);
const state = { config: null, pollers: new Map(), subscription: null };

const STATE_TEXT = {
  submit_failed: '提交未完成，可点“重试”（沿用原订单，不会重复扣款）',
  awaiting_payment: '待付款',
  checkout_expired: '收银台已过期。如果已经付款请稍候刷新，不要重复付款',
  paid_delivering: '已付款，正在开通，请勿重复付款',
  completed: '已开通',
  expired: '未付款，已过期',
  failed: '付款失败',
  rejected: '下单被拒绝',
};
const POLL_STATES = new Set(['awaiting_payment', 'paid_delivering', 'checkout_expired']);

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) {
    if (key === 'onclick') node.addEventListener('click', value);
    else if (value !== undefined && value !== null && value !== false) node.setAttribute(key, value);
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined) node.append(child instanceof Node ? child : String(child));
  }
  return node;
}

async function api(path, { method = 'GET', body } = {}) {
  const init = { method, credentials: 'same-origin', headers: {} };
  if (method !== 'GET') {
    init.headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body ?? {});
  }
  const res = await fetch(path, init);
  let data = null;
  try { data = await res.json(); } catch { /* 非 JSON */ }
  if (!res.ok) {
    const error = new Error(data?.error?.message || `请求失败（HTTP ${res.status}）`);
    error.code = data?.error?.code;
    error.data = data;
    throw error;
  }
  return data;
}

function toast(text, isError = false) {
  const box = $('message');
  box.textContent = text;
  box.className = isError ? 'error' : '';
  box.hidden = false;
  clearTimeout(toast.timer);
  toast.timer = setTimeout(() => { box.hidden = true; }, 5000);
}

const fmtTime = (s) => (s ? new Date(s * 1000).toLocaleString('zh-CN') : '-');

// 额度展示：优先用平台给的人民币等值 quota_cny；不可用时退回原始额度单位。
function quotaText(quota, cny) {
  if (quota.quota_unlimited) return '不限量';
  if (cny && cny.available) {
    const remaining = cny.remaining === '0.000000' && quota.quota_remaining !== '0'
      ? '小于 ¥0.000001' : `¥${Number(cny.remaining).toFixed(2)}`;
    return `剩余 ${remaining} / 共 ¥${Number(cny.total).toFixed(2)}`;
  }
  return `剩余 ${quota.quota_remaining} / 共 ${quota.quota_total}（内部额度单位）`;
}

function planQuotaText(plan) {
  if (plan.total_amount === 0) return '不限量';
  if (plan.quota_cny && plan.quota_cny.available) return `每月 ¥${Number(plan.quota_cny.total).toFixed(2)} 额度`;
  return `每月 ${plan.total_amount} 额度单位`;
}

async function loadSubscription() {
  const box = $('subscription-box');
  try {
    const data = await api('/api/subscription');
    state.subscription = data.subscription ? data : null;
    box.replaceChildren();
    if (!data.subscription) {
      box.append(el('p', { class: 'muted' }, '还没有订阅，请在下方选择套餐购买。'));
      return;
    }
    const sub = data.subscription;
    const keyCode = el('code', {}, data.api_key ? `${data.api_key.slice(0, 8)}••••••••` : '无（订阅已到期）');
    const keyActions = data.api_key ? [
      el('button', { class: 'secondary', onclick: () => { keyCode.textContent = data.api_key; } }, '显示'),
      el('button', { class: 'secondary', onclick: async () => { await navigator.clipboard.writeText(data.api_key); toast('已复制模型 Key'); } }, '复制'),
    ] : [];
    box.append(
      el('dl', { class: 'kv' },
        el('dt', {}, '套餐'), el('dd', {}, sub.plan_title),
        el('dt', {}, '状态'), el('dd', {}, sub.status === 'active' ? '生效中' : sub.status === 'expired' ? '已到期' : '已取消'),
        el('dt', {}, '有效期至'), el('dd', {}, fmtTime(sub.end_time)),
        el('dt', {}, '额度'), el('dd', {}, quotaText(data.quota, data.quota_cny)),
        el('dt', {}, '速率限制'), el('dd', {}, sub.requests_per_minute ? `${sub.requests_per_minute} 次/分钟` : '不限'),
        el('dt', {}, '模型 Key'), el('dd', {}, keyCode, ' ', ...keyActions),
      ),
      el('p', { class: 'hint' }, '模型 Key 用于调用 /v1/chat/completions 等接口，请妥善保管。'),
      data.can_renew ? el('div', { class: 'actions' },
        el('button', { onclick: renew }, '续费一个月')) : null,
    );
  } catch (error) {
    box.textContent = `订阅加载失败：${error.message}`;
  }
}

async function loadPlans() {
  const box = $('plans-box');
  try {
    const { plans } = await api('/api/plans');
    box.replaceChildren();
    if (!plans.length) { box.append(el('p', { class: 'muted' }, '暂无可购买的套餐。')); return; }
    for (const plan of plans) {
      box.append(el('div', { class: 'plan' },
        el('h3', {}, plan.title),
        el('div', { class: 'muted' }, plan.subtitle || ''),
        el('div', { class: 'price' }, `¥${Number(plan.price_amount).toFixed(2)}`, el('span', { class: 'muted' }, ' / 月')),
        el('div', { class: 'muted' }, planQuotaText(plan)),
        el('button', { onclick: (event) => buy(plan, event.currentTarget) }, '购买'),
      ));
    }
  } catch (error) {
    box.textContent = `套餐加载失败：${error.message}`;
  }
}

async function buy(plan, button) {
  if (state.subscription && !confirm('你已经有一份订阅。新购会生成另一份独立订阅；如果只想延长时间，请使用“续费”。继续新购吗？')) return;
  button.disabled = true;
  try {
    const { purchase } = await api('/api/purchases', { method: 'POST', body: { plan_id: plan.id, payment_method: $('payment-method').value } });
    toast('订单已创建，请在新窗口完成付款');
    openCheckout(purchase);
  } catch (error) {
    toast(error.message, true);
  } finally {
    button.disabled = false;
    await loadPurchases();
  }
}

async function renew() {
  try {
    const { purchase } = await api('/api/subscription/renew', { method: 'POST', body: { payment_method: $('payment-method').value } });
    toast('续费订单已创建，请在新窗口完成付款');
    openCheckout(purchase);
  } catch (error) {
    toast(error.message, true);
  } finally {
    await loadPurchases();
  }
}

function openCheckout(purchase) {
  // mock 模式下没有真实收银台，用页面上的“模拟付款”按钮代替。
  if (state.config.mode === 'live' && purchase.checkout_url) {
    window.open(purchase.checkout_url, '_blank', 'noopener,noreferrer');
  }
}

async function retry(purchase) {
  try {
    const { purchase: updated } = await api(`/api/purchases/${purchase.id}/retry`, { method: 'POST' });
    openCheckout(updated);
  } catch (error) {
    toast(error.message, true);
  }
  await loadPurchases();
}

async function mockPay(purchase) {
  await api(`/api/mock/pay/${purchase.id}`, { method: 'POST' });
  toast('已模拟平台收到付款，几秒内自动刷新状态');
  await refreshPurchase(purchase.id);
}

function renderPurchase(p) {
  const actions = [];
  if (p.state === 'awaiting_payment') {
    if (state.config.mode === 'live' && p.checkout_url) {
      actions.push(el('a', { class: 'button', href: p.checkout_url, target: '_blank', rel: 'noopener noreferrer' }, '去付款'));
    }
    if (state.config.mode === 'mock') actions.push(el('button', { onclick: () => mockPay(p) }, '模拟付款（仅 mock）'));
  }
  if (p.state === 'submit_failed') actions.push(el('button', { onclick: () => retry(p) }, '重试'));
  if (p.order_no && p.state !== 'completed') actions.push(el('button', { class: 'secondary', onclick: () => refreshPurchase(p.id) }, '刷新状态'));
  return el('div', { class: 'purchase', id: `purchase-${p.id}` },
    el('span', {}, p.kind === 'renewal' ? '续费' : '新购', ` · 套餐 ${p.plan_id}`),
    el('span', { class: 'state' }, STATE_TEXT[p.state] || p.state),
    p.amount ? el('span', {}, `¥${p.amount}`) : null,
    p.order_no ? el('span', { class: 'muted' }, p.order_no) : null,
    p.state === 'awaiting_payment' ? el('span', { class: 'muted' }, `请在 ${fmtTime(p.expires_at)} 前付款`) : null,
    p.error_code && p.state !== 'completed' ? el('span', { class: 'warn' }, `错误码 ${p.error_code}`) : null,
    el('div', { class: 'actions' }, actions),
  );
}

async function loadPurchases() {
  const { purchases } = await api('/api/purchases');
  const box = $('purchases-box');
  box.replaceChildren(...(purchases.length ? purchases.map(renderPurchase) : [el('p', { class: 'muted' }, '暂无购买记录。')]));
  for (const p of purchases) if (POLL_STATES.has(p.state)) startPolling(p.id);
}

async function refreshPurchase(id) {
  try {
    const { purchase } = await api(`/api/purchases/${id}`);
    const old = $(`purchase-${id}`);
    if (old) old.replaceWith(renderPurchase(purchase));
    if (purchase.state === 'completed') {
      stopPolling(id);
      toast('开通成功');
      await loadSubscription();
    }
    return purchase;
  } catch (error) {
    toast(error.message, true);
    return null;
  }
}

// 每 4 秒经自己的后端查一次，最多 15 分钟；页面关闭即停止。不依赖收银台回跳。
function startPolling(id) {
  if (state.pollers.has(id)) return;
  const deadline = Date.now() + 15 * 60 * 1000;
  const timer = setInterval(async () => {
    if (Date.now() > deadline) { stopPolling(id); return; }
    const purchase = await refreshPurchase(id);
    if (purchase && !POLL_STATES.has(purchase.state)) stopPolling(id);
  }, 4000);
  state.pollers.set(id, timer);
}

function stopPolling(id) {
  clearInterval(state.pollers.get(id));
  state.pollers.delete(id);
}

function renderUser() {
  const box = $('user-box');
  box.replaceChildren();
  if (state.config.user_id) {
    box.append(el('span', {}, `当前用户：${state.config.user_id}`),
      el('button', { class: 'secondary', onclick: async () => { await api('/api/logout', { method: 'POST' }); location.reload(); } }, '退出'));
  }
}

async function boot() {
  state.config = await api('/api/config');
  $('mode-badge').textContent = state.config.mode === 'mock' ? 'MOCK 演示：不联网、不扣款' : 'LIVE';
  $('payment-method').replaceChildren(...state.config.payment_methods.map((m) => el('option', { value: m }, m)));
  renderUser();
  const loggedIn = Boolean(state.config.user_id);
  $('login-section').hidden = loggedIn;
  $('app-section').hidden = !loggedIn;
  if (loggedIn) await Promise.all([loadSubscription(), loadPlans(), loadPurchases()]);
}

$('login-form').addEventListener('submit', async (event) => {
  event.preventDefault();
  try {
    await api('/api/login', { method: 'POST', body: { user_id: $('login-user').value.trim() } });
    location.reload();
  } catch (error) {
    toast(error.message, true);
  }
});

boot().catch((error) => toast(`初始化失败：${error.message}`, true));
