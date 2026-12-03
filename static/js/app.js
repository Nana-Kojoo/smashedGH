/* Smashed GH: shared front-end helpers (cart, toast, nav, API). */
(function () {
  const CART_KEY = 'smashedgh_cart';
  const ORDERS_KEY = 'smashedgh_orders';
  const config = window.SMASHED || { menu: [] };
  const menuById = new Map(config.menu.map(item => [item.id, item]));

  // ---------- formatting ----------
  const money = n => 'GH₵' + Number(n).toLocaleString('en-GH', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  const escapeHtml = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

  // ---------- cart (only id + quantity stored; prices always come from the menu) ----------
  function readCart() {
    try {
      const raw = JSON.parse(localStorage.getItem(CART_KEY)) || [];
      return raw
        .filter(i => menuById.has(Number(i.id)) && Number(i.quantity) > 0)
        .map(i => ({ id: Number(i.id), quantity: Math.min(50, Math.floor(Number(i.quantity))) }));
    } catch { return []; }
  }
  function writeCart(items) {
    localStorage.setItem(CART_KEY, JSON.stringify(items));
    updateCartCount(true);
    document.dispatchEvent(new CustomEvent('cart:changed'));
  }
  const cart = {
    items: readCart,
    detailed() {
      return readCart().map(i => ({ ...menuById.get(i.id), quantity: i.quantity }));
    },
    count: () => readCart().reduce((s, i) => s + i.quantity, 0),
    subtotal() { return this.detailed().reduce((s, i) => s + i.price * i.quantity, 0); },
    add(id, qty = 1) {
      const items = readCart();
      const found = items.find(i => i.id === id);
      if (found) found.quantity = Math.min(50, found.quantity + qty);
      else items.push({ id, quantity: qty });
      writeCart(items);
    },
    setQty(id, qty) {
      let items = readCart();
      if (qty <= 0) items = items.filter(i => i.id !== id);
      else items.forEach(i => { if (i.id === id) i.quantity = Math.min(50, qty); });
      writeCart(items);
    },
    remove(id) { writeCart(readCart().filter(i => i.id !== id)); },
    clear() { writeCart([]); },
  };

  // ---------- recent orders (for the Track page) ----------
  const recentOrders = {
    list() { try { return JSON.parse(localStorage.getItem(ORDERS_KEY)) || []; } catch { return []; } },
    add(ref, total) {
      const list = this.list().filter(o => o.ref !== ref);
      list.unshift({ ref, total, at: new Date().toISOString() });
      localStorage.setItem(ORDERS_KEY, JSON.stringify(list.slice(0, 10)));
    },
  };

  // ---------- UI ----------
  function updateCartCount(bump) {
    const el = document.getElementById('cartCount');
    const n = cart.count();
    if (el) {
      el.textContent = n;
      el.classList.toggle('empty', n === 0);
      if (bump) { el.classList.remove('bump'); void el.offsetWidth; el.classList.add('bump'); }
    }
    const bar = document.getElementById('cartBar');
    if (bar) {
      bar.classList.toggle('show', n > 0);
      document.getElementById('cartBarCount').textContent = n;
      document.getElementById('cartBarTotal').textContent = money(cart.subtotal());
    }
  }

  let toastTimer;
  function toast(message, link) {
    const el = document.getElementById('toast');
    if (!el) return;
    el.innerHTML = escapeHtml(message) + (link ? ` <a href="${link.href}">${escapeHtml(link.text)}</a>` : '');
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 2600);
  }

  async function api(url, options = {}) {
    const res = await fetch(url, {
      ...options,
      headers: { 'Content-Type': 'application/json', 'X-Requested-With': 'fetch', ...(options.headers || {}) },
      body: options.body && typeof options.body !== 'string' ? JSON.stringify(options.body) : options.body,
    });
    let data = {};
    try { data = await res.json(); } catch { /* non-JSON */ }
    if (!res.ok) throw new Error(data.error || 'Something went wrong. Please try again.');
    return data;
  }

  // Product card HTML (menu page). Same markup as the Jinja macro in _macros.html.
  function productCard(p) {
    const tag = !p.available ? '<span class="dish-tag">Sold out</span>'
      : p.badge ? `<span class="dish-tag">${escapeHtml(p.badge)}</span>` : '';
    return `
      <article class="dish ${p.available ? '' : 'sold-out'}">
        <div class="dish-media"><img src="${escapeHtml(p.image)}" alt="${escapeHtml(p.name)}" loading="lazy">${tag}</div>
        <div class="dish-body">
          <h3 class="dish-name">${escapeHtml(p.name)}</h3>
          <p class="dish-desc">${escapeHtml(p.description)}</p>
          <div class="dish-foot">
            <span class="dish-price">${money(p.price)}</span>
            <button class="dish-add" data-add-to-cart="${p.id}" aria-label="Add ${escapeHtml(p.name)} to cart" ${p.available ? '' : 'disabled'}>
              ${p.available ? '<i class="fas fa-plus" aria-hidden="true"></i> Add' : 'Sold out'}
            </button>
          </div>
        </div>
      </article>`;
  }

  // Delegated "add to cart" for every page
  document.addEventListener('click', e => {
    const btn = e.target.closest('[data-add-to-cart]');
    if (!btn || btn.disabled) return;
    const id = Number(btn.dataset.addToCart);
    const item = menuById.get(id);
    if (!item || !item.available) return;
    cart.add(id);
    btn.classList.add('added');
    btn.innerHTML = '<i class="fas fa-check" aria-hidden="true"></i> Added';
    setTimeout(() => { btn.classList.remove('added'); btn.innerHTML = '<i class="fas fa-plus" aria-hidden="true"></i> Add'; }, 1200);
    if (!document.getElementById('cartBar') || window.innerWidth > 860) {
      toast(`${item.name} added`, { href: config.urls.cart, text: 'View cart' });
    }
  });

  // Phone menu (full-screen drawer under the header)
  document.addEventListener('DOMContentLoaded', () => {
    updateCartCount(false);
    const btn = document.getElementById('menuToggle');
    const drawer = document.getElementById('drawer');
    const header = document.querySelector('.header');
    if (!btn || !drawer) return;
    const setOpen = open => {
      if (open) drawer.style.top = header.getBoundingClientRect().bottom + 'px';
      drawer.classList.toggle('open', open);
      btn.setAttribute('aria-expanded', open);
      btn.setAttribute('aria-label', open ? 'Close menu' : 'Open menu');
      btn.innerHTML = `<i class="fas ${open ? 'fa-xmark' : 'fa-bars'}"></i>`;
      document.body.style.overflow = open ? 'hidden' : '';
    };
    btn.addEventListener('click', () => setOpen(!drawer.classList.contains('open')));
    document.addEventListener('keydown', e => { if (e.key === 'Escape') setOpen(false); });
    window.addEventListener('resize', () => { if (window.innerWidth > 860) setOpen(false); });
  });
  window.addEventListener('storage', e => { if (e.key === CART_KEY) updateCartCount(false); });

  window.Smashed = { config, menuById, cart, recentOrders, money, escapeHtml, toast, api, productCard };
})();
