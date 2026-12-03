"""
Smashed GH: online ordering (Flask).

  Customer pages : /  /menu  /cart  /checkout  /order/<ref>  /track  /about  /contact  /policies
  Kitchen        : /admin  (password from ADMIN_PASSWORD)
  Payments       : Paystack (Mobile Money + cards, GHS); cash on delivery/pickup

Run locally:  python app.py   ->  http://localhost:5000
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path

from dotenv import load_dotenv
from flask import (Flask, abort, flash, g, jsonify, redirect, render_template,
                   request, session, url_for)
from werkzeug.middleware.proxy_fix import ProxyFix

BASE = Path(__file__).resolve().parent
load_dotenv(BASE / ".env")

app = Flask(__name__)
app.config.update(
    SECRET_KEY=os.environ.get("SECRET_KEY") or secrets.token_hex(32),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=100_000,
)
# Hosts like Render sit in front of the app and handle HTTPS. Trust their forwarded headers so
# links (e.g. Paystack's return URL) use https and the right domain.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
if os.environ.get("PUBLIC_URL", "").startswith("https://") or os.environ.get("RENDER"):
    app.config["SESSION_COOKIE_SECURE"] = True

PAYSTACK_SECRET_KEY = os.environ.get("PAYSTACK_SECRET_KEY", "")
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "")
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
DB_PATH = Path(os.environ.get("DATABASE_PATH", BASE / "data" / "smashed.db"))
MENU_PATH = BASE / "data" / "menu.json"
CURRENCY = "GHS"

# ------------------------------------------------------------ business ----
SHOP = {
    "name": "Smashed GH",
    "phone": os.environ.get("SHOP_PHONE", "+233 XX XXX XXXX"),
    "phone_link": os.environ.get("SHOP_PHONE_LINK", "+233000000000"),
    "whatsapp": os.environ.get("SHOP_WHATSAPP", "233000000000"),
    "email": os.environ.get("SHOP_EMAIL", "hello@smashedgh.com"),
    "address": "Madina Market Road, Accra, Ghana",
    "tiktok": "https://www.tiktok.com/@smashed_gh",
    "instagram": os.environ.get("SHOP_INSTAGRAM", ""),
}

# First-run defaults. After that, categories, products, delivery zones and these settings
# live in the database and are managed from the admin area.
DEFAULT_CATEGORIES = [
    ("burgers", "Burgers", "fa-hamburger", "Smashed beef & crispy chicken"),
    ("combos", "Meal Deals", "fa-box", "Burger, fries & a drink"),
    ("sides", "Sides", "fa-drumstick-bite", "Fries, wings & rings"),
    ("drinks", "Drinks", "fa-glass-whiskey", "Shakes, lemonade & sodas"),
]
DEFAULT_ZONES = [  # key, label, fee GH₵, ETA
    ("madina", "Madina", 10.00, "20–30 min"),
    ("adenta", "Adenta", 15.00, "30–40 min"),
    ("legon", "Legon", 15.00, "30–40 min"),
    ("haatso", "Haatso", 18.00, "35–45 min"),
    ("east-legon", "East Legon", 20.00, "35–50 min"),
    ("other", "Other (Accra)", 25.00, "45–60 min"),
]
DEFAULT_SETTINGS = {
    "free_delivery_threshold": "150",
    "delivery_enabled": "1",
    "pickup_enabled": "1",
}

PROMOS = {
    "SMASH10": {"type": "percent", "value": 10, "min_order": 50},
    "GH5OFF": {"type": "fixed", "value": 5, "min_order": 30},
    "FREESIDES": {"type": "fixed", "value": 15, "min_order": 80},
}

# Ghana is UTC+0 all year. weekday(): Mon=0 .. Sun=6 -> (open hour, close hour)
OPENING_HOURS = {0: (10, 22), 1: (10, 22), 2: (10, 22), 3: (10, 22), 4: (10, 22), 5: (10, 23), 6: (12, 21)}

ORDER_STATUSES = {
    "received": "Order Received",
    "confirmed": "Confirmed",
    "preparing": "Preparing",
    "ready": "Ready for Pickup",
    "out_for_delivery": "Out for Delivery",
    "completed": "Completed",
    "cancelled": "Cancelled",
}
PAYMENT_STATUSES = {
    "pending": "Payment Pending",
    "paid": "Paid",
    "failed": "Payment Failed",
    "unpaid": "Pay with Cash",
    "refunded": "Refunded",
}
# An order "counts" as a sale once it is paid, or is a cash order still to be collected.
COUNTED_SQL = ("status != 'cancelled' AND (payment_status = 'paid' "
               "OR (payment_method = 'cash' AND payment_status = 'unpaid'))")

PAYMENT_METHODS = {
    "momo": ("Mobile Money", "fa-mobile-alt", ["mobile_money"]),
    "card": ("Visa / Mastercard", "fa-credit-card", ["card"]),
    "cash": ("Cash on delivery or pickup", "fa-money-bill-wave", None),
}


# ------------------------------------------------------------ database ----
def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=10)
        g.db.row_factory = sqlite3.Row
    return g.db


@app.teardown_appcontext
def close_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db() -> None:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(DB_PATH) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reference TEXT UNIQUE NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT,
                fulfilment TEXT NOT NULL,
                area TEXT,
                address TEXT,
                landmark TEXT,
                instructions TEXT,
                items TEXT NOT NULL,
                subtotal REAL NOT NULL,
                delivery_fee REAL NOT NULL,
                discount REAL NOT NULL DEFAULT 0,
                promo_code TEXT,
                total REAL NOT NULL,
                payment_method TEXT NOT NULL,
                payment_status TEXT NOT NULL,
                pay_ref TEXT,
                paystack_txn TEXT,
                status TEXT NOT NULL,
                events TEXT NOT NULL DEFAULT '[]'
            );
            CREATE INDEX IF NOT EXISTS idx_orders_pay_ref ON orders(pay_ref);
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                name TEXT NOT NULL,
                phone TEXT NOT NULL,
                email TEXT NOT NULL,
                subject TEXT NOT NULL,
                message TEXT NOT NULL,
                handled INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS item_availability (
                item_id INTEGER PRIMARY KEY,
                available INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS categories (
                key TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT 'fa-utensils',
                blurb TEXT NOT NULL DEFAULT '',
                sort INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                price REAL NOT NULL,
                category TEXT NOT NULL,
                image TEXT NOT NULL DEFAULT '',
                badge TEXT,
                featured INTEGER NOT NULL DEFAULT 0,
                bestseller INTEGER NOT NULL DEFAULT 0,
                available INTEGER NOT NULL DEFAULT 1,
                popularity INTEGER NOT NULL DEFAULT 50,
                track_stock INTEGER NOT NULL DEFAULT 0,
                stock INTEGER NOT NULL DEFAULT 0,
                low_stock INTEGER NOT NULL DEFAULT 5,
                deleted INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS inventory_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                product_id INTEGER NOT NULL,
                at TEXT NOT NULL,
                change INTEGER NOT NULL,
                stock_after INTEGER NOT NULL,
                reason TEXT NOT NULL,
                order_ref TEXT
            );
            CREATE TABLE IF NOT EXISTS delivery_zones (
                key TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                fee REAL NOT NULL,
                eta TEXT NOT NULL DEFAULT '',
                sort INTEGER NOT NULL DEFAULT 0,
                active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # Upgrade databases created by earlier versions of the app
        cols = {r[1] for r in conn.execute("PRAGMA table_info(orders)")}
        for col, ddl in [("events", "TEXT NOT NULL DEFAULT '[]'"), ("stock_applied", "INTEGER NOT NULL DEFAULT 0"),
                         ("rider_name", "TEXT"), ("rider_phone", "TEXT"),
                         ("momo_provider", "TEXT"), ("momo_phone", "TEXT"), ("momo_state", "TEXT"),
                         ("momo_message", "TEXT"), ("momo_attempts", "INTEGER NOT NULL DEFAULT 0"),
                         ("momo_last_at", "TEXT")]:
            if col not in cols:
                conn.execute(f"ALTER TABLE orders ADD COLUMN {col} {ddl}")
        seed_defaults(conn)


def seed_defaults(conn: sqlite3.Connection) -> None:
    """Fill empty tables from the defaults and data/menu.json (first run only)."""
    if not conn.execute("SELECT 1 FROM categories LIMIT 1").fetchone():
        conn.executemany("INSERT INTO categories (key, label, icon, blurb, sort) VALUES (?,?,?,?,?)",
                         [(k, l, i, b, n) for n, (k, l, i, b) in enumerate(DEFAULT_CATEGORIES)])
    if not conn.execute("SELECT 1 FROM products LIMIT 1").fetchone() and MENU_PATH.exists():
        overrides = dict(conn.execute("SELECT item_id, available FROM item_availability").fetchall())
        for m in json.loads(MENU_PATH.read_text(encoding="utf-8")):
            conn.execute(
                """INSERT INTO products (id, name, description, price, category, image, badge, featured,
                   bestseller, available, popularity) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (m["id"], m["name"], m.get("description", ""), m["price"], m["category"], m.get("image", ""),
                 m.get("badge"), int(m.get("featured", False)), int(m.get("bestseller", False)),
                 int(overrides.get(m["id"], m.get("available", True))), m.get("popularity", 50)))
    if not conn.execute("SELECT 1 FROM delivery_zones LIMIT 1").fetchone():
        conn.executemany("INSERT INTO delivery_zones (key, label, fee, eta, sort) VALUES (?,?,?,?,?)",
                         [(k, l, f, e, n) for n, (k, l, f, e) in enumerate(DEFAULT_ZONES)])
    conn.executemany("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", DEFAULT_SETTINGS.items())


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------- store data ----
def get_setting(key: str) -> str:
    row = get_db().execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else DEFAULT_SETTINGS.get(key, "")


def set_setting(key: str, value) -> None:
    get_db().execute("INSERT INTO settings (key, value) VALUES (?, ?) "
                     "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, str(value)))


def free_threshold() -> float:
    try:
        return float(get_setting("free_delivery_threshold"))
    except ValueError:
        return 150.0


def fulfilment_options() -> dict:
    return {"delivery": get_setting("delivery_enabled") == "1", "pickup": get_setting("pickup_enabled") == "1"}


def get_categories(active_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM categories" + (" WHERE active = 1" if active_only else "") + " ORDER BY sort, label"
    return [dict(r) for r in get_db().execute(sql)]


def delivery_areas(active_only: bool = True) -> dict:
    """{key: (label, fee)}, the shape the checkout and fee logic use."""
    sql = "SELECT * FROM delivery_zones" + (" WHERE active = 1" if active_only else "") + " ORDER BY sort, label"
    return {r["key"]: (r["label"], r["fee"]) for r in get_db().execute(sql)}


def product_dict(r: sqlite3.Row, labels: dict) -> dict:
    p = dict(r)
    for k in ("featured", "bestseller", "track_stock"):
        p[k] = bool(p[k])
    p["enabled"] = bool(p["available"])                      # the manual on/off switch
    p["soldOutByStock"] = p["track_stock"] and p["stock"] <= 0
    p["available"] = p["enabled"] and not p["soldOutByStock"]  # what customers see
    p["categoryLabel"] = labels.get(p["category"], p["category"].title())
    return p


def load_menu(include_hidden_categories: bool = False) -> list[dict]:
    cats = get_categories()
    labels = {c["key"]: c["label"] for c in cats}
    hidden = {c["key"] for c in cats if not c["active"]}
    rows = get_db().execute("SELECT * FROM products WHERE deleted = 0 ORDER BY id").fetchall()
    menu = [product_dict(r, labels) for r in rows]
    if not include_hidden_categories:
        menu = [m for m in menu if m["category"] not in hidden]
    return menu


def menu_by_id() -> dict[int, dict]:
    return {m["id"]: m for m in load_menu()}


def adjust_stock(db, product_id: int, change: int, reason: str, order_ref: str | None = None) -> None:
    """Change a tracked product's stock and log it. Never goes below zero."""
    p = db.execute("SELECT stock, track_stock FROM products WHERE id = ?", (product_id,)).fetchone()
    if not p or not p["track_stock"] or change == 0:
        return
    new = max(0, p["stock"] + change)
    db.execute("UPDATE products SET stock = ? WHERE id = ?", (new, product_id))
    db.execute("INSERT INTO inventory_log (product_id, at, change, stock_after, reason, order_ref) VALUES (?,?,?,?,?,?)",
               (product_id, now_iso(), new - p["stock"], new, reason, order_ref))


def apply_order_stock(db, order: sqlite3.Row, consume: bool) -> None:
    """Take stock for an order when it becomes a real sale; give it back if cancelled."""
    if bool(order["stock_applied"]) == consume:
        return
    for item in json.loads(order["items"]):
        adjust_stock(db, item["id"], -item["quantity"] if consume else item["quantity"],
                     "Order" if consume else "Order cancelled", order["reference"])
    db.execute("UPDATE orders SET stock_applied = ? WHERE id = ?", (int(consume), order["id"]))


# ------------------------------------------------------------- helpers ----
def is_open_now() -> bool:
    now = datetime.now(timezone.utc)
    start, end = OPENING_HOURS[now.weekday()]
    return start <= now.hour < end


def opening_line() -> str:
    """Short status for the header, e.g. 'Open until 22:00' (Ghana is UTC all year)."""
    now = datetime.now(timezone.utc)
    start, end = OPENING_HOURS[now.weekday()]
    if start <= now.hour < end:
        return f"Open until {end:02d}:00"
    if now.hour < start:
        return f"Closed, opens at {start:02d}:00"
    return f"Closed, opens tomorrow at {OPENING_HOURS[(now.weekday() + 1) % 7][0]:02d}:00"


def hours_table() -> list[tuple[str, str]]:
    """Group days with the same hours: [('Mon – Fri', '10:00 – 22:00'), ...]."""
    names = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    rows, i = [], 0
    while i < 7:
        j = i
        while j + 1 < 7 and OPENING_HOURS[j + 1] == OPENING_HOURS[i]:
            j += 1
        start, end = OPENING_HOURS[i]
        rows.append((names[i] if i == j else f"{names[i]} – {names[j]}", f"{start:02d}:00 – {end:02d}:00"))
        i = j + 1
    return rows


def add_event(db, order_id: int, text: str, kind: str = "event") -> None:
    """Append to an order's history (status changes, payments, staff notes)."""
    row = db.execute("SELECT events FROM orders WHERE id = ?", (order_id,)).fetchone()
    events = json.loads(row["events"] or "[]") if row else []
    events.append({"at": now_iso(), "text": text, "kind": kind})
    db.execute("UPDATE orders SET events = ? WHERE id = ?", (json.dumps(events), order_id))


def money(value) -> str:
    return f"GH₵{float(value):,.2f}"


def fmt_dt(iso: str) -> str:
    dt = datetime.fromisoformat(iso)
    return dt.strftime("%a %d %b %Y, %H:%M")


app.jinja_env.filters["money"] = money
app.jinja_env.filters["dt"] = fmt_dt


@app.context_processor
def inject_globals():
    fields = ("id", "name", "description", "price", "category", "categoryLabel", "image", "available")
    return {
        "client_menu": [{k: m[k] for k in fields} for m in load_menu()],
        "client_pricing": {
            "deliveryFees": {k: fee for k, (_label, fee) in delivery_areas().items()},
            "freeDeliveryThreshold": free_threshold(),
        },
        "free_delivery_threshold": free_threshold(),
        "min_delivery_fee": min((fee for _l, fee in delivery_areas().values()), default=0),
        "fulfilment": fulfilment_options(),
        "opening_line": opening_line(),
        "hours": hours_table(),
        "shop": SHOP,
        "categories": get_categories(active_only=True),
        "year": datetime.now().year,
        "open_now": is_open_now(),
        "order_statuses": ORDER_STATUSES,
        "payment_statuses": PAYMENT_STATUSES,
        "payment_methods": PAYMENT_METHODS,
    }


def compute_discount(code: str | None, subtotal: float) -> tuple[float, str | None, str | None]:
    """Returns (discount, normalised_code, error)."""
    if not code:
        return 0.0, None, None
    code = code.strip().upper()
    promo = PROMOS.get(code)
    if not promo:
        return 0.0, None, "Invalid promo code."
    if subtotal < promo["min_order"]:
        return 0.0, None, f"This code needs a minimum order of {money(promo['min_order'])}."
    if promo["type"] == "percent":
        discount = subtotal * promo["value"] / 100
    else:
        discount = promo["value"]
    return round(min(discount, subtotal), 2), code, None


def delivery_fee_for(fulfilment: str, area: str | None, subtotal: float) -> float:
    if fulfilment != "delivery" or subtotal >= free_threshold():
        return 0.0
    return delivery_areas()[area][1]


def order_dict(row: sqlite3.Row, private: bool = False) -> dict:
    data = {
        "number": row["id"],
        "reference": row["reference"],
        "createdAt": row["created_at"],
        "customerName": row["customer_name"],
        "fulfilment": row["fulfilment"],
        "items": json.loads(row["items"]),
        "subtotal": row["subtotal"],
        "deliveryFee": row["delivery_fee"],
        "discount": row["discount"],
        "total": row["total"],
        "paymentMethod": row["payment_method"],
        "paymentStatus": row["payment_status"],
        "paymentStatusLabel": PAYMENT_STATUSES.get(row["payment_status"], row["payment_status"]),
        "status": row["status"],
        "statusLabel": ORDER_STATUSES.get(row["status"], row["status"]),
    }
    if private:
        area = delivery_areas(active_only=False).get(row["area"] or "", (row["area"], 0))[0]
        data.update(phone=row["phone"], email=row["email"], area=area, address=row["address"],
                    landmark=row["landmark"], instructions=row["instructions"],
                    promoCode=row["promo_code"], updatedAt=row["updated_at"],
                    paymentMethodLabel=PAYMENT_METHODS[row["payment_method"]][0],
                    events=json.loads(row["events"] or "[]"),
                    riderName=row["rider_name"], riderPhone=row["rider_phone"], areaKey=row["area"],
                    paystackTxn=row["paystack_txn"],
                    momoNetwork=MOMO_NETWORKS.get(row["momo_provider"] or "", ("",))[0] or None,
                    momoPhone=row["momo_phone"])
    return data


def get_order(reference: str):
    return get_db().execute("SELECT * FROM orders WHERE reference = ?", (reference,)).fetchone()


class BadRequest(Exception):
    pass


@app.errorhandler(BadRequest)
def handle_bad_request(e):
    return jsonify(error=str(e)), 400


def text_field(data: dict, key: str, label: str, max_len: int, required=True) -> str:
    value = data.get(key)
    value = value.strip() if isinstance(value, str) else ""
    if required and not value:
        raise BadRequest(f"{label} is required.")
    if len(value) > max_len:
        raise BadRequest(f"{label} is too long.")
    return value


def valid_gh_phone(phone: str) -> bool:
    return bool(re.fullmatch(r"(0\d{9}|\+?233\d{9})", re.sub(r"[\s-]", "", phone)))


def valid_email(email: str) -> bool:
    return bool(re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email))


# ------------------------------------------------------------ paystack ----
def paystack(method: str, path: str, payload: dict | None = None) -> dict:
    req = urllib.request.Request(
        "https://api.paystack.co" + path,
        method=method,
        data=json.dumps(payload).encode() if payload is not None else None,
        headers={"Authorization": f"Bearer {PAYSTACK_SECRET_KEY}",
                 "Content-Type": "application/json",
                 "User-Agent": "smashed-ordering/1.0"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"status": False, "message": f"Paystack error {e.code}"}
    except urllib.error.URLError as e:
        return {"status": False, "message": f"Could not reach Paystack ({e.reason})"}


def paystack_metadata(order: sqlite3.Row) -> dict:
    """Order details attached to every Paystack payment (shown in the Paystack dashboard).

    Note: the wording of the Mobile Money prompt on the customer's phone ("Pay GHS X to Paystack?
    Reference: ...") is set by Paystack and the network, not by these fields.
    """
    return {
        "order_reference": order["reference"],
        "customer_name": order["customer_name"],
        "phone": order["phone"],
        "custom_fields": [
            {"display_name": "Order", "variable_name": "order", "value": order["reference"]},
            {"display_name": "Customer", "variable_name": "customer", "value": order["customer_name"]},
            {"display_name": "Phone", "variable_name": "phone", "value": order["phone"]},
        ],
    }


def start_payment(order: sqlite3.Row, channels: list | None = None) -> str:
    """Create a Paystack transaction for this order and return the checkout URL."""
    pay_ref = f"{order['reference']}-{secrets.token_hex(3).upper()}"  # unique per attempt
    callback = (PUBLIC_URL + url_for("payment_callback")) if PUBLIC_URL else url_for("payment_callback", _external=True)
    res = paystack("POST", "/transaction/initialize", {
        "email": order["email"],
        "amount": int(round(order["total"] * 100)),  # pesewas
        "currency": CURRENCY,
        "reference": pay_ref,
        "callback_url": callback,
        "channels": channels or PAYMENT_METHODS[order["payment_method"]][2],
        "metadata": paystack_metadata(order),
    })
    if not res.get("status"):
        raise BadRequest(f"Payment could not be started: {res.get('message', 'unknown error')}")
    db = get_db()
    db.execute("UPDATE orders SET pay_ref = ?, payment_status = 'pending', updated_at = ? WHERE id = ?",
               (pay_ref, now_iso(), order["id"]))
    db.commit()
    return res["data"]["authorization_url"]


def apply_paystack_result(pay_ref: str, data: dict) -> None:
    """Record a verified Paystack transaction against its order (idempotent)."""
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE pay_ref = ?", (pay_ref,)).fetchone()
    if not order or order["payment_status"] == "paid":
        return
    status = data.get("status")
    if status == "success":
        expected = int(round(order["total"] * 100))
        if data.get("currency") != CURRENCY or int(data.get("amount", 0)) != expected:
            app.logger.error("Amount mismatch for %s: got %s %s", pay_ref, data.get("amount"), data.get("currency"))
            return
        db.execute("UPDATE orders SET payment_status = 'paid', paystack_txn = ?, updated_at = ? WHERE id = ?",
                   (str(data.get("id", "")), now_iso(), order["id"]))
        channel = (data.get("channel") or "").replace("_", " ")
        add_event(db, order["id"], f"Payment received{' by ' + channel if channel else ''} (Paystack)")
        if order["status"] != "cancelled":
            apply_order_stock(db, order, consume=True)
    elif status in ("failed", "abandoned", "reversed"):
        if order["payment_status"] != "failed":
            db.execute("UPDATE orders SET payment_status = 'failed', updated_at = ? WHERE id = ?",
                       (now_iso(), order["id"]))
            add_event(db, order["id"], f"Payment {status}")
    db.commit()


def verify_payment(order: sqlite3.Row) -> None:
    if order["payment_method"] == "cash" or order["payment_status"] == "paid" or not order["pay_ref"]:
        return
    if order["payment_method"] == "momo" and order["momo_state"]:
        check_momo_charge(order)  # direct charge: ask the charge endpoint, not the checkout one
        return
    res = paystack("GET", f"/transaction/verify/{order['pay_ref']}")
    if res.get("status"):
        apply_paystack_result(order["pay_ref"], res.get("data", {}))


# ------------------------------------------------- mobile money (direct) ----
# Mobile Money is charged from our own page with Paystack's Charge API: the customer gets a
# prompt on their phone and approves it with their PIN (some networks send an OTP first).
MOMO_NETWORKS = {  # Paystack provider code: (name, phone prefixes)
    "mtn": ("MTN MoMo", ("024", "025", "053", "054", "055", "059")),
    "vod": ("Telecel Cash", ("020", "050")),
    "atl": ("AirtelTigo Money", ("026", "027", "056", "057")),
}
MOMO_MAX_ATTEMPTS = 5
MOMO_MIN_GAP_SECONDS = 20
MOMO_WAITING = {"pay_offline", "pending", "ongoing", "processing"}


class ChargeApiUnavailable(Exception):
    """Paystack won't let this account charge directly; fall back to their checkout page."""


def local_momo_number(phone: str) -> str:
    digits = re.sub(r"\D", "", phone)
    if digits.startswith("233") and len(digits) == 12:
        digits = "0" + digits[3:]
    return digits


def guess_network(phone: str) -> str | None:
    n = local_momo_number(phone)
    return next((k for k, (_n, prefixes) in MOMO_NETWORKS.items() if n.startswith(prefixes)), None)


# Networks reply in their own jargon. Turn the common ones into something a customer can act on.
MOMO_ERRORS = [
    (r"limit", "Your MoMo wallet has reached its transaction limit, so the network blocked this payment. "
               "Pay by card, pay with cash, or use another MoMo number. Your network's customer service can raise the limit."),
    (r"insufficient|not enough|low balance|balance is too low", "There isn't enough money in that MoMo wallet. "
               "Top up and send the request again, or pay another way."),
    (r"time ?out|timed out|expired|not completed in time|abandon", "The request expired before it was approved. "
               "Send it again and approve it within a minute."),
    (r"invalid (pin|otp)|wrong (pin|otp)|incorrect (pin|otp)", "The PIN or code entered was wrong. Send the request again and re-enter it carefully."),
    (r"declin|reject|cancel", "The request was declined on the phone. If that was a mistake, send it again."),
    (r"not registered|not found|invalid (phone|number|msisdn|account)|not active|inactive|does not exist",
               "That number doesn't have an active Mobile Money wallet on the network you picked. Check the number and network."),
]


def friendly_momo_error(message: str | None) -> str:
    text = message or ""
    for pattern, friendly in MOMO_ERRORS:
        if re.search(pattern, text, re.I):
            return friendly
    return text or "The payment didn't go through. Try again, or pay another way."


def save_momo_state(db, order_id: int, state: str, message: str | None) -> None:
    db.execute("UPDATE orders SET momo_state = ?, momo_message = ?, updated_at = ? WHERE id = ?",
               (state, message, now_iso(), order_id))


def handle_charge_response(order: sqlite3.Row, res: dict) -> None:
    """Store what Paystack said about a charge, and record success/failure on the order."""
    db = get_db()
    data = res.get("data") or {}
    state = data.get("status")
    if not state:  # request itself was rejected (bad number, account restriction...)
        msg = res.get("message") or "Paystack couldn't start the payment."
        if re.search(r"not (been )?(enabled|activated|available)|charge api|unauthori[sz]ed", msg, re.I):
            raise ChargeApiUnavailable(msg)
        save_momo_state(db, order["id"], "failed", friendly_momo_error(msg))
        add_event(db, order["id"], f"Mobile Money request rejected: {msg}")
        db.commit()
        return
    message = data.get("display_text") or data.get("gateway_response") or data.get("message") or res.get("message")
    if state == "success":
        save_momo_state(db, order["id"], "success", None)
        db.commit()
        apply_paystack_result(order["pay_ref"], data)
        return
    if state == "failed":
        save_momo_state(db, order["id"], "failed", friendly_momo_error(message))
        db.execute("UPDATE orders SET payment_status = 'failed' WHERE id = ? AND payment_status = 'pending'",
                   (order["id"],))
        add_event(db, order["id"], f"Mobile Money payment failed: {message or 'declined'}")
        db.commit()
        return
    if state in MOMO_WAITING or state == "send_otp":
        save_momo_state(db, order["id"], state, message)
        db.commit()
        return
    # Anything else (open_url, send_pin, send_birthday...) is not handled on our page.
    raise ChargeApiUnavailable(f"Unsupported step: {state}")


def start_momo_charge(order: sqlite3.Row, provider: str, phone: str) -> None:
    """Send a Mobile Money prompt to the customer's phone."""
    db = get_db()
    if order["momo_attempts"] >= MOMO_MAX_ATTEMPTS:
        raise BadRequest("That's the most prompts we can send for one order. Pay on Paystack's page instead, "
                         "or call us.")
    if order["momo_last_at"]:
        waited = (datetime.now(timezone.utc) - datetime.fromisoformat(order["momo_last_at"])).total_seconds()
        if waited < MOMO_MIN_GAP_SECONDS:
            raise BadRequest(f"Please wait {int(MOMO_MIN_GAP_SECONDS - waited) + 1} seconds before sending another prompt.")
    pay_ref = f"{order['reference']}-{secrets.token_hex(3).upper()}"
    db.execute("""UPDATE orders SET pay_ref = ?, payment_status = 'pending', momo_provider = ?, momo_phone = ?,
                  momo_state = 'starting', momo_message = NULL, momo_attempts = momo_attempts + 1,
                  momo_last_at = ?, updated_at = ? WHERE id = ?""",
               (pay_ref, provider, phone, now_iso(), now_iso(), order["id"]))
    add_event(db, order["id"], f"Mobile Money prompt sent to {phone} ({MOMO_NETWORKS[provider][0]})")
    db.commit()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order["id"],)).fetchone()
    res = paystack("POST", "/charge", {
        "email": order["email"],
        "amount": int(round(order["total"] * 100)),
        "currency": CURRENCY,
        "reference": pay_ref,
        "mobile_money": {"phone": phone, "provider": provider},
        "metadata": paystack_metadata(order),
    })
    handle_charge_response(order, res)


def check_momo_charge(order: sqlite3.Row) -> None:
    """Ask Paystack how a waiting Mobile Money charge is going."""
    if order["payment_status"] == "paid" or not order["pay_ref"]:
        return
    if order["momo_state"] in MOMO_WAITING | {"starting"}:
        res = paystack("GET", f"/charge/{order['pay_ref']}")
        if res.get("data"):
            try:
                handle_charge_response(order, res)
            except ChargeApiUnavailable:
                pass


def momo_public_state(order: sqlite3.Row) -> dict:
    phone = order["momo_phone"] or ""
    state = "paid" if order["payment_status"] == "paid" else (order["momo_state"] or "new")
    if order["status"] == "cancelled" and state != "paid":
        state = "cancelled"
    return {
        "state": state,
        "message": order["momo_message"],
        "provider": order["momo_provider"] or guess_network(order["phone"]),
        "phone": phone or local_momo_number(order["phone"]),
        "phoneMasked": (phone[:3] + "•••" + phone[-4:]) if len(phone) >= 7 else phone,
        "total": order["total"],
        "attemptsLeft": max(0, MOMO_MAX_ATTEMPTS - (order["momo_attempts"] or 0)),
        "receiptUrl": url_for("receipt_page", reference=order["reference"]),
        "fulfilment": order["fulfilment"],
    }


def read_momo_details(data: dict) -> tuple[str, str]:
    provider = data.get("momoProvider")
    if provider not in MOMO_NETWORKS:
        raise BadRequest("Choose your Mobile Money network.")
    phone = local_momo_number(str(data.get("momoPhone") or ""))
    if not re.fullmatch(r"0\d{9}", phone):
        raise BadRequest("Enter your 10-digit Mobile Money number, e.g. 024 123 4567.")
    return provider, phone


# --------------------------------------------------------- page routes ----
@app.get("/")
def home():
    menu = load_menu()
    best = sorted([m for m in menu if m["available"]], key=lambda m: -m["popularity"])[:8]
    tiles = []
    for c in get_categories(active_only=True):
        items = sorted([m for m in menu if m["category"] == c["key"] and m["available"]], key=lambda m: -m["popularity"])
        if items:
            tiles.append({**c, "count": len(items), "image": items[0]["image"]})
    return render_template("index.html", products=best, tiles=tiles, page="home",
                           areas=list(delivery_areas().items()))


@app.get("/menu")
def menu_page():
    return render_template("menu.html", products=load_menu(), page="menu")


@app.get("/cart")
def cart_page():
    return render_template("cart.html", page="cart")


@app.get("/checkout")
def checkout_page():
    options = fulfilment_options()
    return render_template("checkout.html", page="checkout", areas=delivery_areas(),
                           online_payments=bool(PAYSTACK_SECRET_KEY), fulfilment=options,
                           start_mode="delivery" if options["delivery"] else "pickup", networks=MOMO_NETWORKS)


@app.get("/order/<reference>")
def receipt_page(reference):
    order = get_order(reference)
    if not order:
        abort(404)
    verify_payment(order)  # catches up if the webhook hasn't arrived yet
    order = get_order(reference)
    return render_template("receipt.html", order=order_dict(order, private=True), page="receipt")


@app.get("/track")
def track_page():
    ref = request.args.get("ref", "").strip().upper()
    if ref:
        if get_order(ref):
            return redirect(url_for("receipt_page", reference=ref))
        flash("We couldn't find an order with that reference. Check it and try again.")
    return render_template("track.html", ref=ref, page="track")


@app.get("/payment/callback")
def payment_callback():
    pay_ref = request.args.get("reference", "")
    order = get_db().execute("SELECT * FROM orders WHERE pay_ref = ?", (pay_ref,)).fetchone()
    if not order:
        abort(404)
    verify_payment(order)
    return redirect(url_for("receipt_page", reference=order["reference"]))


@app.get("/about")
def about_page():
    return render_template("about.html", page="about")


@app.get("/contact")
def contact_page():
    return render_template("contact.html", page="contact")


@app.get("/policies")
def policies_page():
    return render_template("policies.html", page="policies",
                           areas=delivery_areas(), free_threshold=free_threshold())


@app.get("/favicon.ico")
def favicon():
    svg = ("<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'><rect width='64' height='64' rx='12' fill='#FF6B2C'/>"
           "<text x='32' y='46' text-anchor='middle' font-family='Arial Black,Arial,sans-serif' font-weight='900' "
           "font-size='40' fill='#161412'>S</text></svg>")
    return app.response_class(svg, mimetype="image/svg+xml")


@app.errorhandler(404)
def not_found(_e):
    if request.path.startswith("/api/"):
        return jsonify(error="Not found"), 404
    return render_template("404.html"), 404


# ----------------------------------------------------------- public API ----
@app.get("/api/menu")
def api_menu():
    return jsonify(menu=load_menu())


@app.post("/api/promo")
def api_promo():
    data = request.get_json(silent=True) or {}
    try:
        subtotal = float(data.get("subtotal", 0))
    except (TypeError, ValueError):
        subtotal = 0.0
    discount, code, error = compute_discount(str(data.get("code", "")), subtotal)
    if error:
        return jsonify(error=error), 400
    return jsonify(code=code, discount=discount)


@app.post("/api/orders")
def api_create_order():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise BadRequest("Invalid request.")

    name = text_field(data, "name", "Full name", 80)
    phone = text_field(data, "phone", "Phone number", 20)
    if not valid_gh_phone(phone):
        raise BadRequest("Enter a valid Ghanaian phone number (e.g. 0241234567).")
    email = text_field(data, "email", "Email", 120, required=False)
    if email and not valid_email(email):
        raise BadRequest("Enter a valid email address.")

    fulfilment = data.get("fulfilment")
    if fulfilment not in ("delivery", "pickup"):
        raise BadRequest("Choose delivery or pickup.")
    if not fulfilment_options()[fulfilment]:
        raise BadRequest(f"Sorry, {fulfilment} isn't available right now.")
    area = address = landmark = instructions = ""
    if fulfilment == "delivery":
        area = data.get("area")
        if area not in delivery_areas():
            raise BadRequest("Select your delivery area.")
        address = text_field(data, "address", "Delivery address", 300)
        landmark = text_field(data, "landmark", "Landmark", 150, required=False)
        instructions = text_field(data, "instructions", "Delivery instructions", 300, required=False)

    method = data.get("paymentMethod")
    if method not in PAYMENT_METHODS:
        raise BadRequest("Choose a payment method.")
    if method != "cash" and not PAYSTACK_SECRET_KEY:
        raise BadRequest("Online payment isn't available right now. Please choose cash.")
    if method != "cash" and not email:
        raise BadRequest("Email is required for Mobile Money / card payment (your receipt is sent there).")
    if method == "momo":
        momo_provider, momo_phone = read_momo_details(data)

    raw_items = data.get("items")
    if not isinstance(raw_items, list) or not raw_items:
        raise BadRequest("Your cart is empty.")
    menu = menu_by_id()
    quantities: dict[int, int] = {}
    for it in raw_items:
        try:
            pid, qty = int(it["id"]), int(it["quantity"])
        except (KeyError, TypeError, ValueError):
            raise BadRequest("Your cart has an invalid item. Please refresh and try again.")
        if pid not in menu:
            raise BadRequest("An item in your cart no longer exists. Please review your cart.")
        if not menu[pid]["available"]:
            raise BadRequest(f"Sorry, {menu[pid]['name']} is sold out right now. Please remove it from your cart.")
        if not 1 <= qty <= 50:
            raise BadRequest("Invalid quantity.")
        quantities[pid] = quantities.get(pid, 0) + qty
    for pid, qty in quantities.items():
        p = menu[pid]
        if p["track_stock"] and qty > p["stock"]:
            raise BadRequest(f"Sorry, only {p['stock']} {p['name']} left. Please reduce the quantity.")

    # Prices come from the server's menu, never from the browser.
    items = [{"id": pid, "name": menu[pid]["name"], "price": menu[pid]["price"],
              "image": menu[pid]["image"], "quantity": qty} for pid, qty in quantities.items()]
    subtotal = round(sum(i["price"] * i["quantity"] for i in items), 2)
    discount, promo_code, promo_error = compute_discount(data.get("promoCode"), subtotal)
    if promo_error:
        raise BadRequest(promo_error)
    fee = delivery_fee_for(fulfilment, area, subtotal)
    total = round(max(0.0, subtotal - discount + fee), 2)

    reference = "SGH-" + "".join(secrets.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(8))
    ts = now_iso()
    db = get_db()
    db.execute(
        """INSERT INTO orders (reference, created_at, updated_at, customer_name, phone, email, fulfilment,
           area, address, landmark, instructions, items, subtotal, delivery_fee, discount, promo_code, total,
           payment_method, payment_status, status)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'received')""",
        (reference, ts, ts, name, phone, email, fulfilment, area, address, landmark, instructions,
         json.dumps(items), subtotal, fee, discount, promo_code, total, method,
         "unpaid" if method == "cash" else "pending"),
    )
    order = get_order(reference)
    add_event(db, order["id"], "Order placed")
    if method == "cash":
        apply_order_stock(db, order, consume=True)  # online orders take stock when paid
    db.commit()

    result = {"reference": reference, "receiptUrl": url_for("receipt_page", reference=reference)}
    if method == "momo":
        # Prompt goes straight to the customer's phone; our pay page then waits for approval.
        try:
            start_momo_charge(order, momo_provider, momo_phone)
            result["payPageUrl"] = url_for("pay_page", reference=reference)
            return jsonify(result), 201
        except ChargeApiUnavailable as e:
            app.logger.warning("Charge API unavailable, using Paystack checkout: %s", e)
            order = get_order(reference)
    if method != "cash":
        try:
            result["paymentUrl"] = start_payment(order)
        except BadRequest:
            db.execute("UPDATE orders SET status = 'cancelled', payment_status = 'failed' WHERE id = ?",
                       (order["id"],))
            db.commit()
            raise
    return jsonify(result), 201


@app.get("/api/orders/<reference>")
def api_get_order(reference):
    order = get_order(reference)
    if not order:
        return jsonify(error="Order not found"), 404
    return jsonify(order=order_dict(order))


@app.post("/api/orders/<reference>/pay")
def api_retry_payment(reference):
    order = get_order(reference)
    if not order:
        return jsonify(error="Order not found"), 404
    if order["payment_method"] == "cash":
        raise BadRequest("This order is paid on delivery/pickup.")
    if order["payment_status"] == "paid":
        raise BadRequest("This order is already paid.")
    if order["status"] == "cancelled":
        raise BadRequest("This order was cancelled.")
    channels = ["card", "mobile_money"] if order["payment_method"] == "momo" else None
    return jsonify(paymentUrl=start_payment(order, channels))


@app.get("/pay/<reference>")
def pay_page(reference):
    order = get_order(reference)
    if not order:
        abort(404)
    if order["payment_method"] != "momo" or order["payment_status"] == "paid":
        return redirect(url_for("receipt_page", reference=reference))
    return render_template("pay.html", page="pay", order=order_dict(order), momo=momo_public_state(order),
                           networks={k: v[0] for k, v in MOMO_NETWORKS.items()})


def momo_order_or_404(reference: str):
    order = get_order(reference)
    if not order or order["payment_method"] != "momo":
        abort(404)
    return order


@app.get("/api/orders/<reference>/momo")
def api_momo_status(reference):
    order = momo_order_or_404(reference)
    if request.args.get("check") == "1":
        check_momo_charge(order)
        order = get_order(reference)
    return jsonify(momo_public_state(order))


@app.post("/api/orders/<reference>/momo")
def api_momo_send(reference):
    """Send (or resend) the prompt, optionally to a different number/network."""
    order = momo_order_or_404(reference)
    if order["payment_status"] == "paid":
        raise BadRequest("This order is already paid.")
    if order["status"] == "cancelled":
        raise BadRequest("This order was cancelled.")
    provider, phone = read_momo_details(request.get_json(silent=True) or {})
    try:
        start_momo_charge(order, provider, phone)
    except ChargeApiUnavailable:
        return jsonify(paymentUrl=start_payment(get_order(reference)))
    return jsonify(momo_public_state(get_order(reference)))


@app.post("/api/orders/<reference>/cash")
def api_switch_to_cash(reference):
    """Customer gave up on paying online: keep the order, pay cash on delivery/pickup instead."""
    order = get_order(reference)
    if not order:
        return jsonify(error="Order not found"), 404
    if order["payment_method"] == "cash":
        return jsonify(receiptUrl=url_for("receipt_page", reference=reference))
    if order["payment_status"] == "paid":
        raise BadRequest("This order is already paid.")
    if order["status"] == "cancelled":
        raise BadRequest("This order was cancelled.")
    if order["momo_state"] in MOMO_WAITING | {"send_otp", "starting"}:
        check_momo_charge(order)  # make sure a payment didn't just go through
        order = get_order(reference)
        if order["payment_status"] == "paid":
            return jsonify(receiptUrl=url_for("receipt_page", reference=reference))
    db = get_db()
    db.execute("""UPDATE orders SET payment_method = 'cash', payment_status = 'unpaid', momo_state = NULL,
                  momo_message = NULL, updated_at = ? WHERE id = ?""", (now_iso(), order["id"]))
    add_event(db, order["id"], "Customer switched to paying cash")
    apply_order_stock(db, db.execute("SELECT * FROM orders WHERE id = ?", (order["id"],)).fetchone(), consume=True)
    db.commit()
    return jsonify(receiptUrl=url_for("receipt_page", reference=reference))


@app.post("/api/orders/<reference>/momo/otp")
def api_momo_otp(reference):
    order = momo_order_or_404(reference)
    if order["momo_state"] != "send_otp":
        raise BadRequest("No code is needed right now.")
    otp = re.sub(r"\s", "", str((request.get_json(silent=True) or {}).get("otp", "")))
    if not re.fullmatch(r"\d{4,8}", otp):
        raise BadRequest("Enter the code from the SMS (numbers only).")
    res = paystack("POST", "/charge/submit_otp", {"otp": otp, "reference": order["pay_ref"]})
    try:
        handle_charge_response(order, res)
    except ChargeApiUnavailable as e:
        raise BadRequest(str(e))
    return jsonify(momo_public_state(get_order(reference)))


@app.post("/api/contact")
def api_contact():
    data = request.get_json(silent=True) or {}
    name = text_field(data, "name", "Name", 80)
    phone = text_field(data, "phone", "Phone number", 20)
    email = text_field(data, "email", "Email", 120)
    subject = text_field(data, "subject", "Subject", 40)
    message = text_field(data, "message", "Message", 3000)
    if not valid_gh_phone(phone):
        raise BadRequest("Enter a valid Ghanaian phone number.")
    if not valid_email(email):
        raise BadRequest("Enter a valid email address.")
    if len(message) < 10:
        raise BadRequest("Message should be at least 10 characters.")
    db = get_db()
    db.execute("INSERT INTO messages (created_at, name, phone, email, subject, message) VALUES (?,?,?,?,?,?)",
               (now_iso(), name, phone, email, subject, message))
    db.commit()
    return jsonify(ok=True), 201


@app.post("/webhooks/paystack")
def paystack_webhook():
    raw = request.get_data()
    signature = request.headers.get("X-Paystack-Signature", "")
    expected = hmac.new(PAYSTACK_SECRET_KEY.encode(), raw, hashlib.sha512).hexdigest()
    if not PAYSTACK_SECRET_KEY or not hmac.compare_digest(signature, expected):
        return jsonify(error="Bad signature"), 401
    event = json.loads(raw or b"{}")
    if event.get("event") == "charge.success":
        data = event.get("data", {})
        apply_paystack_result(data.get("reference", ""), data)
    return jsonify(ok=True)


# ---------------------------------------------------------------- admin ----
ADMIN_NAME = os.environ.get("ADMIN_NAME", "Admin")

# Which buttons the order pop-up offers: status -> allowed next statuses
STATUS_FLOW = {
    "received": ["confirmed", "cancelled"],
    "confirmed": ["preparing", "cancelled"],
    "preparing": ["ready", "out_for_delivery", "cancelled"],
    "ready": ["out_for_delivery", "completed", "cancelled"],
    "out_for_delivery": ["completed", "cancelled"],
    "completed": [],
    "cancelled": [],
}


def admin_required(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("admin"):
            if request.path.startswith("/admin/api/"):
                return jsonify(error="Please sign in again."), 401
            return redirect(url_for("admin_login", next=request.path))
        if request.method != "GET" and request.headers.get("X-Requested-With") != "fetch":
            return jsonify(error="Bad request"), 400  # blocks cross-site form posts
        return view(*args, **kwargs)
    return wrapper


@app.context_processor
def inject_admin():
    return {"admin_name": ADMIN_NAME,
            "admin_initials": "".join(w[0] for w in ADMIN_NAME.split()[:2]).upper() or "A"}


def needs_attention_sql() -> str:
    """Orders the kitchen should act on: not finished, and paid (or cash)."""
    return ("status NOT IN ('completed','cancelled') "
            "AND (payment_method = 'cash' OR payment_status = 'paid')")


@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    error = None
    if request.method == "POST":
        password = request.form.get("password", "")
        if ADMIN_PASSWORD and hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode()):
            session.clear()
            session["admin"] = True
            session.permanent = True
            nxt = request.args.get("next", "")
            return redirect(nxt if nxt.startswith("/admin") else url_for("admin_dashboard"))
        error = "Wrong password." if ADMIN_PASSWORD else "Set ADMIN_PASSWORD in .env to enable the admin area."
    return render_template("admin/login.html", error=error)


@app.post("/admin/logout")
def admin_logout():
    session.clear()
    return redirect(url_for("admin_login"))


# -- admin pages --
@app.get("/admin")
@admin_required
def admin_dashboard():
    return render_template("admin/dashboard.html", admin_page="dashboard")


@app.get("/admin/orders")
@admin_required
def admin_orders():
    return render_template("admin/orders.html", admin_page="orders", statuses=ORDER_STATUSES,
                           status_flow=STATUS_FLOW, payment_statuses=PAYMENT_STATUSES)


@app.get("/admin/products")
@admin_required
def admin_products():
    return render_template("admin/products.html", admin_page="products")


@app.get("/admin/messages")
@admin_required
def admin_messages():
    return render_template("admin/messages.html", admin_page="messages")


@app.get("/admin/orders.csv")
@admin_required
def admin_orders_csv():
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Order #", "Reference", "Placed (UTC)", "Customer", "Phone", "Email", "Fulfilment", "Area",
                "Address", "Items", "Subtotal", "Delivery", "Discount", "Promo", "Total", "Payment method",
                "Payment status", "Order status"])
    zones = delivery_areas(active_only=False)
    for r in get_db().execute("SELECT * FROM orders ORDER BY id DESC"):
        items = "; ".join(f"{i['quantity']}x {i['name']}" for i in json.loads(r["items"]))
        area = zones.get(r["area"] or "", (r["area"] or "", 0))[0]
        w.writerow([r["id"], r["reference"], r["created_at"], r["customer_name"], r["phone"], r["email"],
                    r["fulfilment"], area, r["address"], items, r["subtotal"], r["delivery_fee"], r["discount"],
                    r["promo_code"], r["total"], PAYMENT_METHODS[r["payment_method"]][0],
                    PAYMENT_STATUSES.get(r["payment_status"], r["payment_status"]),
                    ORDER_STATUSES.get(r["status"], r["status"])])
    filename = f"smashed-orders-{datetime.now(timezone.utc):%Y-%m-%d}.csv"
    return app.response_class("﻿" + buf.getvalue(), mimetype="text/csv",
                              headers={"Content-Disposition": f"attachment; filename={filename}"})


# -- admin API --
@app.get("/admin/api/pulse")
@admin_required
def admin_api_pulse():
    """Cheap poll for sidebar badges and new-order alerts."""
    db = get_db()
    new_orders = db.execute(f"SELECT COUNT(*) FROM orders WHERE status = 'received' "
                            f"AND (payment_method = 'cash' OR payment_status = 'paid')").fetchone()[0]
    active = db.execute(f"SELECT COUNT(*) FROM orders WHERE {needs_attention_sql()}").fetchone()[0]
    latest = db.execute(f"SELECT COALESCE(MAX(id), 0) FROM orders WHERE "
                        f"(payment_method = 'cash' OR payment_status = 'paid')").fetchone()[0]
    unread = db.execute("SELECT COUNT(*) FROM messages WHERE handled = 0").fetchone()[0]
    stock_alerts = db.execute("SELECT COUNT(*) FROM products WHERE deleted = 0 AND track_stock = 1 "
                              "AND stock <= low_stock").fetchone()[0]
    return jsonify(newOrders=new_orders, activeOrders=active, latestOrderId=latest, unreadMessages=unread,
                   stockAlerts=stock_alerts)


@app.get("/admin/api/dashboard")
@admin_required
def admin_api_dashboard():
    from datetime import timedelta
    days = {"7d": 7, "30d": 30, "90d": 90}.get(request.args.get("range", "7d"), 7)
    db = get_db()
    today = datetime.now(timezone.utc).date()
    start = today - timedelta(days=days - 1)
    prev_start = start - timedelta(days=days)

    counted = COUNTED_SQL

    def period(a, b):
        row = db.execute(f"SELECT COUNT(*) AS n, COALESCE(SUM(total), 0) AS revenue FROM orders "
                         f"WHERE {counted} AND created_at >= ? AND created_at < ?",
                         (a.isoformat(), b.isoformat())).fetchone()
        return row["n"], round(row["revenue"], 2)

    tomorrow = today + timedelta(days=1)
    n, revenue = period(start, tomorrow)
    pn, prevenue = period(prev_start, start)

    def trend(cur, prev):
        if not prev:
            return None
        return round((cur - prev) / prev * 100, 1)

    avg = round(revenue / n, 2) if n else 0
    pavg = round(prevenue / pn, 2) if pn else 0
    pending = db.execute(f"SELECT COUNT(*) FROM orders WHERE {needs_attention_sql()}").fetchone()[0]

    # Sales series: daily for 7d, weekly buckets for 30d/90d
    rows = db.execute(f"SELECT substr(created_at, 1, 10) AS day, SUM(total) AS revenue FROM orders "
                      f"WHERE {counted} AND created_at >= ? GROUP BY day", (start.isoformat(),)).fetchall()
    by_day = {r["day"]: r["revenue"] for r in rows}
    labels, values = [], []
    if days == 7:
        for i in range(7):
            d = start + timedelta(days=i)
            labels.append(d.strftime("%a"))
            values.append(round(by_day.get(d.isoformat(), 0), 2))
    else:
        step = 7
        d = start
        while d <= today:
            end = min(d + timedelta(days=step), tomorrow)
            labels.append(d.strftime("%d %b"))
            values.append(round(sum(by_day.get((d + timedelta(days=k)).isoformat(), 0)
                                    for k in range((end - d).days)), 2))
            d = end

    # Best sellers in the period
    sold: dict[int, dict] = {}
    for r in db.execute(f"SELECT items FROM orders WHERE {counted} AND created_at >= ?", (start.isoformat(),)):
        for i in json.loads(r["items"]):
            entry = sold.setdefault(i["id"], {"name": i["name"], "image": i.get("image", ""), "sold": 0, "revenue": 0.0})
            entry["sold"] += i["quantity"]
            entry["revenue"] += i["price"] * i["quantity"]
    best = sorted(sold.values(), key=lambda e: -e["sold"])[:5]

    recent = [order_dict(r, private=True) for r in
              db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 6").fetchall()]

    # Notifications: built from real activity
    notes = []
    for r in db.execute("SELECT * FROM orders ORDER BY updated_at DESC LIMIT 8"):
        if r["payment_status"] == "paid" and r["payment_method"] != "cash":
            notes.append({"type": "payment", "icon": "fa-check-circle", "title": "Payment confirmed",
                          "message": f"{money(r['total'])} from {r['customer_name']} by "
                                     f"{PAYMENT_METHODS[r['payment_method']][0]}",
                          "at": r["updated_at"], "unread": r["status"] == "received"})
        elif r["payment_status"] == "failed":
            notes.append({"type": "alert", "icon": "fa-times-circle", "title": "Payment failed",
                          "message": f"{r['reference']} from {r['customer_name']}, {money(r['total'])}",
                          "at": r["updated_at"], "unread": False})
        elif r["status"] == "received" and r["payment_method"] == "cash":
            notes.append({"type": "order", "icon": "fa-shopping-bag", "title": "New cash order",
                          "message": f"{r['reference']} from {r['customer_name']}, {money(r['total'])}",
                          "at": r["created_at"], "unread": True})
    for m in db.execute("SELECT * FROM messages ORDER BY id DESC LIMIT 4"):
        notes.append({"type": "message", "icon": "fa-envelope", "title": "New contact message",
                      "message": f"{m['name']}: \"{m['message'][:70]}{'…' if len(m['message']) > 70 else ''}\"",
                      "at": m["created_at"], "unread": not m["handled"]})
    menu = load_menu(include_hidden_categories=True)
    out = [m["name"] for m in menu if m["track_stock"] and m["stock"] <= 0]
    low = [f"{m['name']} ({m['stock']} left)" for m in menu if m["track_stock"] and 0 < m["stock"] <= m["low_stock"]]
    switched_off = [m["name"] for m in menu if not m["enabled"]]
    if out:
        notes.append({"type": "alert", "icon": "fa-box-open", "title": "Out of stock",
                      "message": ", ".join(out), "at": None, "unread": True})
    if low:
        notes.append({"type": "stock", "icon": "fa-exclamation-triangle", "title": "Low stock",
                      "message": ", ".join(low), "at": None, "unread": True})
    if switched_off:
        notes.append({"type": "stock", "icon": "fa-ban", "title": "Switched off on the menu",
                      "message": ", ".join(switched_off), "at": None, "unread": False})
    notes.sort(key=lambda x: (x["at"] is None, x["at"] or ""), reverse=True)  # stock alerts first

    return jsonify(
        stats={"orders": n, "ordersTrend": trend(n, pn), "revenue": revenue, "revenueTrend": trend(revenue, prevenue),
               "pending": pending, "avgOrder": avg, "avgTrend": trend(avg, pavg),
               "newOrders": db.execute("SELECT COUNT(*) FROM orders WHERE status = 'received' "
                                       "AND (payment_method = 'cash' OR payment_status = 'paid')").fetchone()[0]},
        chart={"labels": labels, "values": values},
        bestSellers=best, recentOrders=recent, notifications=notes[:6], days=days,
    )


@app.get("/admin/api/orders")
@admin_required
def admin_api_orders():
    rows = get_db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 2000").fetchall()
    return jsonify(orders=[order_dict(r, private=True) for r in rows])


@app.patch("/admin/api/orders/<int:order_id>")
@admin_required
def admin_api_update_order(order_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return jsonify(error="Order not found"), 404
    if "status" in data:
        new = data["status"]
        if new not in ORDER_STATUSES:
            raise BadRequest("Invalid status.")
        if new != order["status"]:
            db.execute("UPDATE orders SET status = ?, updated_at = ? WHERE id = ?", (new, now_iso(), order_id))
            add_event(db, order_id, f"Status → {ORDER_STATUSES[new]}")
            is_sale = order["payment_method"] == "cash" or order["payment_status"] == "paid"
            if new == "cancelled":
                apply_order_stock(db, order, consume=False)       # put the items back on the shelf
            elif order["status"] == "cancelled" and is_sale and order["payment_status"] != "refunded":
                apply_order_stock(db, order, consume=True)        # order re-opened
            order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if data.get("cashCollected") is True:
        if order["payment_method"] != "cash":
            raise BadRequest("Only cash orders can be marked as collected.")
        db.execute("UPDATE orders SET payment_status = 'paid', updated_at = ? WHERE id = ?", (now_iso(), order_id))
        add_event(db, order_id, "Cash collected")
    if "note" in data:
        note = text_field(data, "note", "Note", 500)
        add_event(db, order_id, note, kind="note")
    if "riderName" in data or "riderPhone" in data:
        rider = text_field(data, "riderName", "Rider name", 60, required=False)
        rider_phone = text_field(data, "riderPhone", "Rider phone", 20, required=False)
        if rider_phone and not valid_gh_phone(rider_phone):
            raise BadRequest("Enter a valid phone number for the rider.")
        db.execute("UPDATE orders SET rider_name = ?, rider_phone = ?, updated_at = ? WHERE id = ?",
                   (rider or None, rider_phone or None, now_iso(), order_id))
        add_event(db, order_id, f"Rider: {rider}{' (' + rider_phone + ')' if rider_phone else ''}" if rider else "Rider removed")
    db.commit()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return jsonify(order=order_dict(order, private=True))


@app.get("/admin/api/menu")
@admin_required
def admin_api_menu():
    return jsonify(menu=load_menu(include_hidden_categories=True), categories=get_categories())


# ------------------------------------------------------- admin: products ----
def product_fields(data: dict, partial: bool) -> dict:
    """Validate product fields from the admin forms."""
    out = {}
    if not partial or "name" in data:
        out["name"] = text_field(data, "name", "Name", 80)
    if not partial or "description" in data:
        out["description"] = text_field(data, "description", "Description", 300, required=False)
    if not partial or "price" in data:
        try:
            price = round(float(data.get("price")), 2)
        except (TypeError, ValueError):
            raise BadRequest("Enter a price.")
        if not 0 < price <= 10000:
            raise BadRequest("Price must be between GH₵0.01 and GH₵10,000.")
        out["price"] = price
    if not partial or "category" in data:
        if data.get("category") not in {c["key"] for c in get_categories()}:
            raise BadRequest("Choose a category.")
        out["category"] = data["category"]
    if not partial or "image" in data:
        image = text_field(data, "image", "Image URL", 500, required=False)
        if image and not image.startswith(("https://", "http://", "/")):
            raise BadRequest("Image must be a web address starting with https://")
        out["image"] = image
    if not partial or "badge" in data:
        out["badge"] = text_field(data, "badge", "Badge", 24, required=False) or None
    for flag in ("featured", "bestseller", "available"):
        if flag in data:
            out[flag] = int(bool(data[flag]))
    return out


@app.post("/admin/api/products")
@admin_required
def admin_api_create_product():
    f = product_fields(request.get_json(silent=True) or {}, partial=False)
    f.setdefault("available", 1)
    db = get_db()
    cur = db.execute(f"INSERT INTO products ({', '.join(f)}) VALUES ({', '.join('?' * len(f))})", tuple(f.values()))
    db.commit()
    return jsonify(id=cur.lastrowid), 201


@app.patch("/admin/api/products/<int:pid>")
@admin_required
def admin_api_update_product(pid):
    f = product_fields(request.get_json(silent=True) or {}, partial=True)
    if not f:
        raise BadRequest("Nothing to update.")
    db = get_db()
    cur = db.execute(f"UPDATE products SET {', '.join(k + ' = ?' for k in f)} WHERE id = ? AND deleted = 0",
                     (*f.values(), pid))
    if not cur.rowcount:
        return jsonify(error="Product not found"), 404
    db.commit()
    return jsonify(ok=True)


@app.delete("/admin/api/products/<int:pid>")
@admin_required
def admin_api_delete_product(pid):
    db = get_db()
    db.execute("UPDATE products SET deleted = 1, available = 0 WHERE id = ?", (pid,))  # past orders keep their copy
    db.commit()
    return jsonify(ok=True)


# ----------------------------------------------------- admin: categories ----
CATEGORY_ICONS = ["fa-hamburger", "fa-box", "fa-drumstick-bite", "fa-glass-whiskey", "fa-pizza-slice", "fa-hotdog",
                  "fa-ice-cream", "fa-cookie", "fa-bowl-food", "fa-fish", "fa-pepper-hot", "fa-leaf", "fa-mug-hot",
                  "fa-wine-bottle", "fa-bread-slice", "fa-cheese", "fa-egg", "fa-star", "fa-fire", "fa-utensils"]


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:30] or "item"


def move_row(db, table: str, key: str, direction: int) -> None:
    """Swap a row with its neighbour in the display order (categories / delivery zones)."""
    keys = [r["key"] for r in db.execute(f"SELECT key FROM {table} ORDER BY sort, label")]
    if key not in keys:
        return
    i = keys.index(key)
    j = i + (1 if direction > 0 else -1)
    if 0 <= j < len(keys):
        keys[i], keys[j] = keys[j], keys[i]
    for n, k in enumerate(keys):
        db.execute(f"UPDATE {table} SET sort = ? WHERE key = ?", (n, k))


@app.get("/admin/categories")
@admin_required
def admin_categories():
    return render_template("admin/categories.html", admin_page="categories", icons=CATEGORY_ICONS)


@app.get("/admin/api/categories")
@admin_required
def admin_api_categories():
    db = get_db()
    counts = {r["category"]: (r["n"], r["live"]) for r in db.execute(
        "SELECT category, COUNT(*) AS n, SUM(available) AS live FROM products WHERE deleted = 0 GROUP BY category")}
    cats = get_categories()
    for c in cats:
        c["products"], c["liveProducts"] = counts.get(c["key"], (0, 0))
        c["active"] = bool(c["active"])
    return jsonify(categories=cats)


@app.post("/admin/api/categories")
@admin_required
def admin_api_create_category():
    data = request.get_json(silent=True) or {}
    label = text_field(data, "label", "Name", 40)
    icon = data.get("icon") if data.get("icon") in CATEGORY_ICONS else "fa-utensils"
    blurb = text_field(data, "blurb", "Short description", 80, required=False)
    db = get_db()
    key, n = slugify(label), 2
    while db.execute("SELECT 1 FROM categories WHERE key = ?", (key,)).fetchone():
        key, n = f"{slugify(label)}-{n}", n + 1
    sort = db.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM categories").fetchone()[0]
    db.execute("INSERT INTO categories (key, label, icon, blurb, sort) VALUES (?,?,?,?,?)", (key, label, icon, blurb, sort))
    db.commit()
    return jsonify(key=key), 201


@app.patch("/admin/api/categories/<key>")
@admin_required
def admin_api_update_category(key):
    data = request.get_json(silent=True) or {}
    db = get_db()
    if not db.execute("SELECT 1 FROM categories WHERE key = ?", (key,)).fetchone():
        return jsonify(error="Category not found"), 404
    if "label" in data:
        db.execute("UPDATE categories SET label = ? WHERE key = ?", (text_field(data, "label", "Name", 40), key))
    if "blurb" in data:
        db.execute("UPDATE categories SET blurb = ? WHERE key = ?",
                   (text_field(data, "blurb", "Short description", 80, required=False), key))
    if "icon" in data:
        if data["icon"] not in CATEGORY_ICONS:
            raise BadRequest("Choose an icon from the list.")
        db.execute("UPDATE categories SET icon = ? WHERE key = ?", (data["icon"], key))
    if "active" in data:
        db.execute("UPDATE categories SET active = ? WHERE key = ?", (int(bool(data["active"])), key))
    if data.get("move") in (-1, 1):
        move_row(db, "categories", key, data["move"])
    db.commit()
    return jsonify(ok=True)


@app.delete("/admin/api/categories/<key>")
@admin_required
def admin_api_delete_category(key):
    db = get_db()
    n = db.execute("SELECT COUNT(*) FROM products WHERE category = ? AND deleted = 0", (key,)).fetchone()[0]
    if n:
        raise BadRequest(f"Move or delete its {n} product{'s' if n != 1 else ''} first.")
    db.execute("DELETE FROM categories WHERE key = ?", (key,))
    db.commit()
    return jsonify(ok=True)


# ------------------------------------------------------ admin: inventory ----
@app.get("/admin/inventory")
@admin_required
def admin_inventory():
    return render_template("admin/inventory.html", admin_page="inventory")


@app.get("/admin/api/inventory")
@admin_required
def admin_api_inventory():
    db = get_db()
    products = load_menu(include_hidden_categories=True)
    log = [dict(r) for r in db.execute(
        """SELECT l.*, p.name FROM inventory_log l LEFT JOIN products p ON p.id = l.product_id
           ORDER BY l.id DESC LIMIT 60""")]
    tracked = [p for p in products if p["track_stock"]]
    return jsonify(products=products, log=log, summary={
        "tracked": len(tracked),
        "low": sum(1 for p in tracked if 0 < p["stock"] <= p["low_stock"]),
        "out": sum(1 for p in tracked if p["stock"] <= 0),
        "units": sum(p["stock"] for p in tracked),
        "value": round(sum(p["stock"] * p["price"] for p in tracked), 2),
    })


@app.patch("/admin/api/inventory/<int:pid>")
@admin_required
def admin_api_inventory_settings(pid):
    data = request.get_json(silent=True) or {}
    db = get_db()
    if not db.execute("SELECT 1 FROM products WHERE id = ? AND deleted = 0", (pid,)).fetchone():
        return jsonify(error="Product not found"), 404
    if "trackStock" in data:
        db.execute("UPDATE products SET track_stock = ? WHERE id = ?", (int(bool(data["trackStock"])), pid))
    if "lowStock" in data:
        try:
            low = int(data["lowStock"])
        except (TypeError, ValueError):
            raise BadRequest("Low-stock level must be a number.")
        if not 0 <= low <= 10000:
            raise BadRequest("Low-stock level must be between 0 and 10,000.")
        db.execute("UPDATE products SET low_stock = ? WHERE id = ?", (low, pid))
    db.commit()
    return jsonify(ok=True)


@app.post("/admin/api/inventory/<int:pid>/adjust")
@admin_required
def admin_api_inventory_adjust(pid):
    data = request.get_json(silent=True) or {}
    db = get_db()
    p = db.execute("SELECT * FROM products WHERE id = ? AND deleted = 0", (pid,)).fetchone()
    if not p:
        return jsonify(error="Product not found"), 404
    try:
        qty = int(data.get("quantity"))
    except (TypeError, ValueError):
        raise BadRequest("Enter a quantity.")
    mode = data.get("mode")
    reason = text_field(data, "reason", "Reason", 80, required=False)
    if not p["track_stock"]:
        db.execute("UPDATE products SET track_stock = 1 WHERE id = ?", (pid,))  # adjusting turns tracking on
    if mode == "add":
        if not 1 <= qty <= 10000:
            raise BadRequest("Restock between 1 and 10,000 units.")
        adjust_stock(db, pid, qty, reason or "Restock")
    elif mode == "remove":
        if not 1 <= qty <= 10000:
            raise BadRequest("Remove between 1 and 10,000 units.")
        adjust_stock(db, pid, -qty, reason or "Removed (waste / damage)")
    elif mode == "set":
        if not 0 <= qty <= 100000:
            raise BadRequest("Stock count must be between 0 and 100,000.")
        current = db.execute("SELECT stock FROM products WHERE id = ?", (pid,)).fetchone()["stock"]
        if qty != current:
            adjust_stock(db, pid, qty - current, reason or "Stock count")
    else:
        raise BadRequest("Invalid adjustment.")
    db.commit()
    return jsonify(ok=True)


# ------------------------------------------------------- admin: delivery ----
ACTIVE_DELIVERY_STATUSES = ("received", "confirmed", "preparing", "ready", "out_for_delivery")


@app.get("/admin/delivery")
@admin_required
def admin_delivery():
    return render_template("admin/delivery.html", admin_page="delivery", statuses=ORDER_STATUSES)


@app.get("/admin/api/delivery")
@admin_required
def admin_api_delivery():
    db = get_db()
    zones = [dict(r) | {"active": bool(r["active"])} for r in db.execute("SELECT * FROM delivery_zones ORDER BY sort, label")]
    placeholders = ",".join("?" * len(ACTIVE_DELIVERY_STATUSES))
    active = [order_dict(r, private=True) for r in db.execute(
        f"SELECT * FROM orders WHERE fulfilment = 'delivery' AND status IN ({placeholders}) "
        f"AND (payment_method = 'cash' OR payment_status = 'paid') ORDER BY id", ACTIVE_DELIVERY_STATUSES)]
    today = datetime.now(timezone.utc).date().isoformat()
    t = db.execute(f"""SELECT COUNT(*) AS n, COALESCE(SUM(delivery_fee), 0) AS fees,
                              SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END) AS done
                       FROM orders WHERE fulfilment = 'delivery' AND created_at >= ? AND {COUNTED_SQL}""",
                   (today,)).fetchone()
    by_area = db.execute(f"""SELECT area, COUNT(*) AS n FROM orders WHERE fulfilment = 'delivery' AND {COUNTED_SQL}
                             AND created_at >= ? GROUP BY area ORDER BY n DESC LIMIT 1""",
                         ((datetime.now(timezone.utc) - timedelta(days=30)).date().isoformat(),)).fetchone()
    labels = {z["key"]: z["label"] for z in zones}
    return jsonify(zones=zones, active=active, settings={
        "freeDeliveryThreshold": free_threshold(),
        "deliveryEnabled": get_setting("delivery_enabled") == "1",
        "pickupEnabled": get_setting("pickup_enabled") == "1",
    }, stats={"today": t["n"], "deliveredToday": t["done"] or 0, "feesToday": t["fees"],
              "topArea": labels.get(by_area["area"], by_area["area"]) if by_area else None})


def zone_fields(data: dict, partial: bool) -> dict:
    out = {}
    if not partial or "label" in data:
        out["label"] = text_field(data, "label", "Area name", 40)
    if not partial or "fee" in data:
        try:
            fee = round(float(data.get("fee")), 2)
        except (TypeError, ValueError):
            raise BadRequest("Enter a delivery fee.")
        if not 0 <= fee <= 1000:
            raise BadRequest("Fee must be between GH₵0 and GH₵1,000.")
        out["fee"] = fee
    if not partial or "eta" in data:
        out["eta"] = text_field(data, "eta", "Delivery time", 30, required=False)
    if "active" in data:
        out["active"] = int(bool(data["active"]))
    return out


@app.post("/admin/api/zones")
@admin_required
def admin_api_create_zone():
    f = zone_fields(request.get_json(silent=True) or {}, partial=False)
    db = get_db()
    key, n = slugify(f["label"]), 2
    while db.execute("SELECT 1 FROM delivery_zones WHERE key = ?", (key,)).fetchone():
        key, n = f"{slugify(f['label'])}-{n}", n + 1
    sort = db.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM delivery_zones").fetchone()[0]
    db.execute("INSERT INTO delivery_zones (key, label, fee, eta, sort) VALUES (?,?,?,?,?)",
               (key, f["label"], f["fee"], f["eta"], sort))
    db.commit()
    return jsonify(key=key), 201


@app.patch("/admin/api/zones/<key>")
@admin_required
def admin_api_update_zone(key):
    data = request.get_json(silent=True) or {}
    db = get_db()
    if not db.execute("SELECT 1 FROM delivery_zones WHERE key = ?", (key,)).fetchone():
        return jsonify(error="Area not found"), 404
    f = zone_fields(data, partial=True)
    if f:
        db.execute(f"UPDATE delivery_zones SET {', '.join(k + ' = ?' for k in f)} WHERE key = ?", (*f.values(), key))
    if data.get("move") in (-1, 1):
        move_row(db, "delivery_zones", key, data["move"])
    db.commit()
    return jsonify(ok=True)


@app.delete("/admin/api/zones/<key>")
@admin_required
def admin_api_delete_zone(key):
    db = get_db()
    if db.execute("SELECT COUNT(*) FROM delivery_zones WHERE active = 1 AND key != ?", (key,)).fetchone()[0] == 0 \
            and get_setting("delivery_enabled") == "1":
        raise BadRequest("Keep at least one active area while delivery is switched on.")
    db.execute("DELETE FROM delivery_zones WHERE key = ?", (key,))  # past orders keep their area key
    db.commit()
    return jsonify(ok=True)


@app.patch("/admin/api/settings")
@admin_required
def admin_api_settings():
    data = request.get_json(silent=True) or {}
    if "freeDeliveryThreshold" in data:
        try:
            v = round(float(data["freeDeliveryThreshold"]), 2)
        except (TypeError, ValueError):
            raise BadRequest("Enter an amount for free delivery.")
        if not 0 <= v <= 100000:
            raise BadRequest("Free-delivery amount must be between GH₵0 and GH₵100,000.")
        set_setting("free_delivery_threshold", v)
    opts = fulfilment_options()
    for field, key in (("deliveryEnabled", "delivery"), ("pickupEnabled", "pickup")):
        if field in data:
            opts[key] = bool(data[field])
    if not (opts["delivery"] or opts["pickup"]):
        raise BadRequest("Keep delivery or pickup switched on, or customers can't order.")
    set_setting("delivery_enabled", int(opts["delivery"]))
    set_setting("pickup_enabled", int(opts["pickup"]))
    get_db().commit()
    return jsonify(ok=True)


# ------------------------------------------------------- admin: payments ----
def date_range_args(default_days: int = 30):
    """Read ?from=YYYY-MM-DD&to=YYYY-MM-DD (inclusive). Returns (start_date, end_date)."""
    from datetime import date, timedelta
    today = datetime.now(timezone.utc).date()
    try:
        end = date.fromisoformat(request.args.get("to", "")) if request.args.get("to") else today
        start = date.fromisoformat(request.args.get("from", "")) if request.args.get("from") else end - timedelta(days=default_days - 1)
    except ValueError:
        raise BadRequest("Dates must look like 2026-12-31.")
    if start > end:
        start, end = end, start
    if (end - start).days > 366 * 3:
        raise BadRequest("Pick a range of three years or less.")
    return start, end


def range_sql(start, end) -> tuple[str, tuple]:
    from datetime import timedelta
    return "created_at >= ? AND created_at < ?", (start.isoformat(), (end + timedelta(days=1)).isoformat())


@app.get("/admin/payments")
@admin_required
def admin_payments():
    return render_template("admin/payments.html", admin_page="payments", payment_statuses=PAYMENT_STATUSES,
                           paystack_on=bool(PAYSTACK_SECRET_KEY))


@app.get("/admin/api/payments")
@admin_required
def admin_api_payments():
    start, end = date_range_args()
    where, params = range_sql(start, end)
    rows = get_db().execute(f"SELECT * FROM orders WHERE {where} ORDER BY id DESC", params).fetchall()
    orders = [order_dict(r, private=True) for r in rows]

    def total(pred):
        sel = [o for o in orders if pred(o)]
        return {"count": len(sel), "amount": round(sum(o["total"] for o in sel), 2)}

    online = lambda o: o["paymentMethod"] != "cash"
    summary = {
        "online": total(lambda o: online(o) and o["paymentStatus"] == "paid"),
        "cashCollected": total(lambda o: not online(o) and o["paymentStatus"] == "paid"),
        "cashDue": total(lambda o: not online(o) and o["paymentStatus"] == "unpaid" and o["status"] != "cancelled"),
        "pending": total(lambda o: online(o) and o["paymentStatus"] == "pending" and o["status"] != "cancelled"),
        "failed": total(lambda o: o["paymentStatus"] == "failed"),
        "refunded": total(lambda o: o["paymentStatus"] == "refunded"),
        "byMethod": {m: total(lambda o, m=m: o["paymentMethod"] == m and o["paymentStatus"] == "paid")
                     for m in PAYMENT_METHODS},
    }
    summary["received"] = round(summary["online"]["amount"] + summary["cashCollected"]["amount"], 2)
    return jsonify(orders=orders, summary=summary, range={"from": start.isoformat(), "to": end.isoformat()})


@app.post("/admin/api/payments/<int:order_id>/verify")
@admin_required
def admin_api_verify_payment(order_id):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return jsonify(error="Order not found"), 404
    if order["payment_method"] == "cash":
        raise BadRequest("Cash orders aren't checked with Paystack.")
    if not order["pay_ref"]:
        raise BadRequest("The customer never reached the payment page, so there's nothing to check.")
    if not PAYSTACK_SECRET_KEY:
        raise BadRequest("Add your Paystack key to .env to check payments.")
    before = order["payment_status"]
    verify_payment(order)
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return jsonify(order=order_dict(order, private=True), changed=order["payment_status"] != before)


@app.post("/admin/api/payments/<int:order_id>/refund")
@admin_required
def admin_api_refund(order_id):
    db = get_db()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if not order:
        return jsonify(error="Order not found"), 404
    if order["payment_method"] == "cash":
        raise BadRequest("Cash orders are refunded by hand. Add a note to the order to record it.")
    if order["payment_status"] != "paid" or not order["paystack_txn"]:
        raise BadRequest("Only paid online orders can be refunded.")
    if not PAYSTACK_SECRET_KEY:
        raise BadRequest("Add your Paystack key to .env to send refunds.")
    res = paystack("POST", "/refund", {"transaction": order["paystack_txn"]})
    if not res.get("status"):
        raise BadRequest(f"Paystack refused the refund: {res.get('message', 'unknown error')}")
    refund_state = (res.get("data") or {}).get("status", "pending")
    db.execute("UPDATE orders SET payment_status = 'refunded', updated_at = ? WHERE id = ?", (now_iso(), order_id))
    add_event(db, order_id, f"Refund of {money(order['total'])} sent to Paystack ({refund_state})")
    if order["status"] not in ("completed", "cancelled"):
        db.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (order_id,))
        add_event(db, order_id, f"Status → {ORDER_STATUSES['cancelled']}")
        apply_order_stock(db, order, consume=False)
    db.commit()
    order = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    return jsonify(order=order_dict(order, private=True))


@app.get("/admin/payments.csv")
@admin_required
def admin_payments_csv():
    start, end = date_range_args()
    where, params = range_sql(start, end)
    rows = get_db().execute(f"SELECT * FROM orders WHERE {where} ORDER BY id DESC", params).fetchall()
    return csv_response(
        f"smashed-payments-{start}-to-{end}.csv",
        ["Order #", "Reference", "Date (UTC)", "Customer", "Phone", "Method", "Payment status", "Amount (GH₵)",
         "Paystack reference", "Paystack transaction", "Order status"],
        [[r["id"], r["reference"], r["created_at"], r["customer_name"], r["phone"],
          PAYMENT_METHODS[r["payment_method"]][0], PAYMENT_STATUSES.get(r["payment_status"], r["payment_status"]),
          f"{r['total']:.2f}", r["pay_ref"] or "", r["paystack_txn"] or "",
          ORDER_STATUSES.get(r["status"], r["status"])] for r in rows])


def csv_response(filename: str, header: list, rows: list):
    import csv
    import io
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(header)
    w.writerows(rows)
    return app.response_class("﻿" + buf.getvalue(), mimetype="text/csv",
                              headers={"Content-Disposition": f"attachment; filename={filename}"})


# -------------------------------------------------------- admin: reports ----
@app.get("/admin/reports")
@admin_required
def admin_reports():
    return render_template("admin/reports.html", admin_page="reports")


def build_report(start, end) -> dict:
    from datetime import timedelta
    db = get_db()
    where, params = range_sql(start, end)
    rows = db.execute(f"SELECT * FROM orders WHERE {where}", params).fetchall()
    sales = [r for r in rows if r["status"] != "cancelled" and (
        r["payment_status"] == "paid" or (r["payment_method"] == "cash" and r["payment_status"] == "unpaid"))]
    days = (end - start).days + 1

    # previous period of the same length, for comparison
    pstart, pend = start - timedelta(days=days), start - timedelta(days=1)
    pw, pp = range_sql(pstart, pend)
    prev = db.execute(f"SELECT COUNT(*) AS n, COALESCE(SUM(total), 0) AS revenue FROM orders WHERE {pw} AND {COUNTED_SQL}",
                      pp).fetchone()

    revenue = round(sum(r["total"] for r in sales), 2)
    n = len(sales)
    product_cat = {r["id"]: r["category"] for r in db.execute("SELECT id, category FROM products")}
    cat_labels = {c["key"]: c["label"] for c in get_categories()}
    zone_labels = {k: v[0] for k, v in delivery_areas(active_only=False).items()}

    daily = {(start + timedelta(days=i)).isoformat(): {"revenue": 0.0, "orders": 0} for i in range(days)}
    hours = [0] * 24
    weekdays = [0.0] * 7
    products, categories, areas, promos = {}, {}, {}, {}
    methods = {m: {"orders": 0, "revenue": 0.0} for m in PAYMENT_METHODS}
    fulfil = {"delivery": {"orders": 0, "revenue": 0.0}, "pickup": {"orders": 0, "revenue": 0.0}}
    items_sold = 0
    for r in sales:
        dt = datetime.fromisoformat(r["created_at"])
        d = daily.setdefault(dt.date().isoformat(), {"revenue": 0.0, "orders": 0})
        d["revenue"] += r["total"]
        d["orders"] += 1
        hours[dt.hour] += 1
        weekdays[dt.weekday()] += r["total"]
        methods[r["payment_method"]]["orders"] += 1
        methods[r["payment_method"]]["revenue"] += r["total"]
        fulfil[r["fulfilment"]]["orders"] += 1
        fulfil[r["fulfilment"]]["revenue"] += r["total"]
        if r["fulfilment"] == "delivery":
            a = areas.setdefault(r["area"], {"name": zone_labels.get(r["area"], r["area"] or "Unknown"),
                                             "orders": 0, "revenue": 0.0, "fees": 0.0})
            a["orders"] += 1
            a["revenue"] += r["total"]
            a["fees"] += r["delivery_fee"]
        if r["promo_code"]:
            pr = promos.setdefault(r["promo_code"], {"code": r["promo_code"], "uses": 0, "discount": 0.0})
            pr["uses"] += 1
            pr["discount"] += r["discount"]
        for i in json.loads(r["items"]):
            line = i["price"] * i["quantity"]
            items_sold += i["quantity"]
            p = products.setdefault(i["id"], {"name": i["name"], "image": i.get("image", ""), "qty": 0, "revenue": 0.0})
            p["qty"] += i["quantity"]
            p["revenue"] += line
            ck = product_cat.get(i["id"], "other")
            c = categories.setdefault(ck, {"name": cat_labels.get(ck, ck.title()), "qty": 0, "revenue": 0.0})
            c["qty"] += i["quantity"]
            c["revenue"] += line

    # new vs returning customers (by phone number)
    phones = {re.sub(r"\D", "", r["phone"])[-9:] for r in sales}
    returning = 0
    if phones:
        earlier = {re.sub(r"\D", "", x["phone"])[-9:] for x in db.execute(
            f"SELECT phone FROM orders WHERE created_at < ? AND {COUNTED_SQL}", (start.isoformat(),))}
        returning = len(phones & earlier)

    cancelled = [r for r in rows if r["status"] == "cancelled"]
    rnd = lambda d: {k: (round(v, 2) if isinstance(v, float) else v) for k, v in d.items()}
    return {
        "range": {"from": start.isoformat(), "to": end.isoformat(), "days": days},
        "summary": {
            "revenue": revenue, "orders": n, "avgOrder": round(revenue / n, 2) if n else 0, "itemsSold": items_sold,
            "discounts": round(sum(r["discount"] for r in sales), 2),
            "deliveryFees": round(sum(r["delivery_fee"] for r in sales), 2),
            "cancelled": len(cancelled), "cancelledValue": round(sum(r["total"] for r in cancelled), 2),
            "customers": len(phones), "returningCustomers": returning,
            "prevRevenue": round(prev["revenue"], 2), "prevOrders": prev["n"],
        },
        "daily": [{"date": k, "revenue": round(v["revenue"], 2), "orders": v["orders"]} for k, v in sorted(daily.items())],
        "hours": hours,
        "weekdays": [round(x, 2) for x in weekdays],
        "methods": {k: rnd(v) for k, v in methods.items()},
        "fulfilment": {k: rnd(v) for k, v in fulfil.items()},
        "products": [rnd(p) for p in sorted(products.values(), key=lambda p: -p["revenue"])],
        "categories": [rnd(c) for c in sorted(categories.values(), key=lambda c: -c["revenue"])],
        "areas": [rnd(a) for a in sorted(areas.values(), key=lambda a: -a["orders"])],
        "promos": [rnd(p) for p in sorted(promos.values(), key=lambda p: -p["uses"])],
    }


@app.get("/admin/api/reports")
@admin_required
def admin_api_reports():
    start, end = date_range_args()
    return jsonify(build_report(start, end))


@app.get("/admin/reports.csv")
@admin_required
def admin_reports_csv():
    start, end = date_range_args()
    rep = build_report(start, end)
    rows = [[d["date"], d["orders"], f"{d['revenue']:.2f}"] for d in rep["daily"]]
    rows += [[], ["Product", "Quantity sold", "Revenue (GH₵)"]]
    rows += [[p["name"], p["qty"], f"{p['revenue']:.2f}"] for p in rep["products"]]
    rows += [[], ["Category", "Quantity sold", "Revenue (GH₵)"]]
    rows += [[c["name"], c["qty"], f"{c['revenue']:.2f}"] for c in rep["categories"]]
    s = rep["summary"]
    rows += [[], ["Total revenue", "", f"{s['revenue']:.2f}"], ["Orders", s["orders"]],
             ["Average order", "", f"{s['avgOrder']:.2f}"], ["Discounts given", "", f"{s['discounts']:.2f}"],
             ["Delivery fees", "", f"{s['deliveryFees']:.2f}"], ["Cancelled orders", s["cancelled"]]]
    return csv_response(f"smashed-report-{start}-to-{end}.csv", ["Date", "Orders", "Revenue (GH₵)"], rows)


@app.get("/admin/api/messages")
@admin_required
def admin_api_messages():
    rows = get_db().execute("SELECT * FROM messages ORDER BY id DESC LIMIT 200").fetchall()
    return jsonify(messages=[dict(r) for r in rows])


@app.patch("/admin/api/messages/<int:msg_id>")
@admin_required
def admin_api_message(msg_id):
    db = get_db()
    db.execute("UPDATE messages SET handled = 1 WHERE id = ?", (msg_id,))
    db.commit()
    return jsonify(ok=True)


# ----------------------------------------------------------------- main ----
init_db()

if not os.environ.get("SECRET_KEY"):
    app.logger.warning("SECRET_KEY not set: admin sessions reset on every restart.")

if __name__ == "__main__":
    app.run(host=os.environ.get("HOST", "127.0.0.1"), port=int(os.environ.get("PORT", "5000")),
            debug=os.environ.get("FLASK_DEBUG") == "1")
