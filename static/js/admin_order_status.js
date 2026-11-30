(() => {
  'use strict';
  if (window.ruchigoAdminOrdersLive) return;
  window.ruchigoAdminOrdersLive = true;

  const selector = '[data-live-order]';
  const orders = (root = document) => Array.from(root.querySelectorAll(selector));
  const icons = {Pending:'⏳', Accepted:'👍', Confirmed:'✔️', Started:'▶️',
    Preparing:'👨‍🍳', Ready:'📦', Assigned:'👤', 'Out for Delivery':'🛵',
    Delivered:'✅', Cancelled:'❌', Refunded:'↩️', 'Not Available':'🚫'};
  const terminal = new Set(['Delivered','Cancelled','Refunded']);
  const joined = new Set();
  const client = typeof io === 'function' ? io() : null;
  function subscribe() {
    if (!client?.connected) return;
    for (const el of orders()) {
      const id = el.dataset.liveOrder;
      if (!id || joined.has(id)) continue;
      client.emit('join_order_room', {order_id:id});
      joined.add(id);
    }
  }
  let revision = 0, fetching = false, queued = false;
  async function reconcile() {
    if (document.hidden || !document.querySelector(selector)) return;
    if (fetching) { queued = true; return; }
    fetching = true;
    const start = revision, url = location.href;
    try {
      const res = await fetch(url, {cache:'no-store',credentials:'same-origin',
        signal:AbortSignal.timeout(15000)});
      if (!res.ok || res.redirected) return;
      const html = await res.text();
      if (revision !== start || location.href !== url) return;
      const fresh = new DOMParser().parseFromString(html,'text/html');
      const key = el => el.tagName + ':' + el.dataset.liveOrder;
      const index = new Map(orders(fresh).map(el => [key(el),el]));
      for (const el of orders()) {
        const next = index.get(key(el));
        if (!next) continue;
        if (el.dataset.renderedStatus === next.dataset.renderedStatus && !el.dataset.liveDirty) continue;
        const select = el.querySelector('.delivery-select');
        const nextSelect = next.querySelector('.delivery-select');
        if (select && nextSelect && select.selectedOptions[0] && !select.selectedOptions[0].defaultSelected &&
            Array.from(nextSelect.options).some(o => o.value === select.value)) nextSelect.value = select.value;
        el.replaceWith(next);
      }
    } catch { /* The next refresh retries when the server is available. */ }
    finally { fetching = false; if (queued) { queued = false; reconcile(); } }
  }
  client?.on('connect', () => { joined.clear(); subscribe(); reconcile(); });
  client?.on('order_status_update', data => {
    if (!data || typeof data.status !== 'string' || data.order_id == null) return;
    const id = String(data.order_id), status = data.status.trim();
    if (!status) return;
    let matched = false;
    for (const el of orders()) {
      if (el.dataset.liveOrder !== id && el.dataset.orderRef !== id) continue;
      matched = true;
      el.dataset.liveDirty = '1';
      const badge = el.querySelector('.status-badge');
      if (badge) {
        badge.className = 'status-badge status-' + status.toLowerCase().replace(/[^a-z0-9]+/g,'-');
        badge.textContent = (icons[status] || 'ℹ️') + ' ' + status;
      }
      if (terminal.has(status)) {
        el.querySelectorAll('.edit-order-btn,.delivery-assign-form').forEach(control => control.hidden = true);
      }
    }
    if (matched) { revision++; reconcile(); }
  });
  new MutationObserver(changes => {
    if (changes.some(c => Array.from(c.addedNodes).some(n =>
      n.nodeType === 1 && (n.matches(selector) || n.querySelector(selector))))) subscribe();
  }).observe(document.body,{subtree:true,childList:true});
  subscribe();
  document.addEventListener('visibilitychange', () => { if (!document.hidden) reconcile(); });
  setInterval(reconcile,30000);
})();
