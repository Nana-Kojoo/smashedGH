# Smashed GH: online ordering

A Flask website where customers browse the menu, order, pay with Mobile Money or card through Paystack (or cash), and track the order live. The kitchen manages orders from `/admin`.

## Run it locally

```bash
pip install -r requirements.txt
copy .env.example .env        # then edit .env
python app.py
```

Open http://localhost:5000. The kitchen dashboard is at http://localhost:5000/admin (password = `ADMIN_PASSWORD` in `.env`).

## Turn on Mobile Money and card payments

1. Create a Paystack account at https://paystack.com (Ghana) and verify the business.
2. Copy your **secret key** from *Settings → API Keys & Webhooks* into `.env` as `PAYSTACK_SECRET_KEY`.
   Use the `sk_test_...` key first. Paystack's test mode gives you test MoMo numbers and cards.
3. After deploying, set **Webhook URL** in Paystack to `https://YOUR-DOMAIN/webhooks/paystack`
   and set `PUBLIC_URL=https://YOUR-DOMAIN` in `.env`.
4. Switch to the `sk_live_...` key when you're ready to take real money.

Without a Paystack key the site still works, but only accepts cash orders.

### Mobile Money on your own page

Mobile Money is paid on the site's own page (`/pay/<order>`), not Paystack's. The customer picks their network
(MTN MoMo, Telecel Cash or AirtelTigo Money), confirms their number, and approves the request on their phone
with their PIN. Some networks send an SMS code first, which the customer types on the page. Cards still use Paystack's page.

- This uses Paystack's **Charge API**. If your Paystack account doesn't allow it yet, the site automatically
  sends Mobile Money customers to Paystack's page instead, so orders keep working. Ask Paystack support to enable it.
- To stop abuse, each order can send at most 5 payment requests, at least 20 seconds apart.
- Test it with your `sk_test_` key and the Mobile Money test numbers on Paystack's "Test Payments" docs page before using the live key.

## How it fits together

| Path | What it is |
|---|---|
| `app.py` | All routes, pricing, Paystack, admin API |
| `data/menu.json` | Starting menu, loaded into the database on first run only. After that, manage the menu in /admin |
| `data/smashed.db` | SQLite database: orders, products, categories, stock, delivery areas, settings, messages. Created automatically. **Back it up.** |
| `templates/` | Pages (all extend `base.html`) |
| `static/css/style.css` | The one stylesheet |
| `static/js/app.js` | Cart, toast, mobile menu, API helper |

Promo codes and opening hours are at the top of `app.py`. Everything else (menu, prices, categories, stock, delivery areas and fees, free-delivery amount) is managed in the admin area.
Prices are always recalculated on the server, so a customer can't change what they pay.

## Admin area (/admin)

- **Dashboard**: orders, revenue and average order value (7/30/90 days, compared with the period before), sales chart, best sellers, recent orders, notifications.
- **Orders**: search, filter, status tabs. Click an order to open it, then Accept / Reject → Start Preparing → Ready → Out for Delivery / Picked Up → Delivered. Add internal notes, record cash, print the receipt, export CSV.
  Online orders that aren't paid yet can't be accepted, so the kitchen never cooks an unpaid order.
- **Products**: add, edit and delete menu items; switch items off to show "Sold out".
- **Categories**: add, rename, reorder (the order the website uses), hide or delete menu sections, each with an icon.
- **Payments**: every MoMo, card and cash payment, with money received, cash still to collect and pending payments. Re-check a pending payment with Paystack, record cash, refund through Paystack, export CSV.
- **Delivery**: live board of delivery orders with rider name/phone, one-tap "Send to rider" on WhatsApp and a map link. Edit delivery areas, fees and times, pause delivery or pickup, set the free-delivery amount.
- **Inventory**: switch on stock tracking per item, then restock, remove or count stock. Orders use stock automatically (cash orders when placed, online orders when paid) and give it back if cancelled or refunded. Items sell out by themselves at zero, and low stock shows a badge in the sidebar.
- **Reports**: any date range compared with the period before. Revenue and orders per day, sales by category, busiest hours and days, top products, payment methods, delivery vs pickup, delivery areas, promo codes, new vs returning customers. Export CSV or print.
- **Messages**: everything sent from the Contact page.
- Turn on the 🔊 button to hear a chime when a new order arrives. Badges in the sidebar update every 15 seconds.

## Customer flow

Menu → Cart → Checkout → Paystack (MoMo/card) or straight through (cash) → Receipt page, which updates live as the kitchen moves the order along.

## Deploying on Render

The repo is ready for a Render **Web Service**:

- **Build command:** `pip install -r requirements.txt`
- **Start command:** `gunicorn app:app` (settings come from `gunicorn.conf.py`)
- **Python:** pinned to 3.12 by `.python-version`

**Environment variables** (Render → your service → Environment). `.env` is not uploaded, so set these there:

| Key | Value |
|---|---|
| `SECRET_KEY` | a long random string (`python -c "import secrets; print(secrets.token_hex(32))"`) |
| `ADMIN_PASSWORD` | a strong password for /admin |
| `PAYSTACK_SECRET_KEY` | your `sk_live_…` (or `sk_test_…`) key |
| `PUBLIC_URL` | your site address, e.g. `https://smashedgh.onrender.com` |
| `DATABASE_PATH` | `/var/data/smashed.db` (see below) |
| `SHOP_PHONE`, `SHOP_PHONE_LINK`, `SHOP_WHATSAPP`, `SHOP_EMAIL` | your real contact details |

Do **not** set `FLASK_DEBUG` on Render.

**Keep your data: add a disk.** Render wipes a service's files on every deploy and restart. Without a disk,
all orders, menu changes, stock and settings disappear each time. Add a **Persistent Disk**
(Render → your service → Disks; needs a paid instance), mount it at `/var/data`, and set
`DATABASE_PATH=/var/data/smashed.db`. The database is created there automatically on first start.

**Paystack webhook:** in Paystack → Settings → API Keys & Webhooks, set the webhook URL to
`https://<your-domain>/webhooks/paystack`.
