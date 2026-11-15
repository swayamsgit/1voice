"""Seller data: catalog, orders (pending/paid/cancelled), expenses.

Every visitor gets an isolated workspace (cookie-scoped), seeded with sample data, so
the public demo never mixes one person's shop with another's.

Accounting rules:
- An order is NOT a sale. Revenue and margin count only after verified capture.
- Stock is RESERVED at order creation and restored if the checkout is cancelled/failed.
- Margin shown per order is gross product margin (revenue - product cost), before
  PayPal fees and expenses unless those are recorded.

Persistence: Postgres when DATABASE_URL is set (table kv, keys "ws:<id>"), otherwise
one JSON file per workspace under ONEVOICE_DATA_DIR.
"""
import json, os, re, threading, time, contextvars, copy
from datetime import datetime, timezone, timedelta

DATA_DIR = os.environ.get("ONEVOICE_DATA_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "data"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
WORKSPACE_TTL_DAYS = 14

_ws = contextvars.ContextVar("workspace", default="default")
_lock = threading.RLock()
_pg_ready = False

WID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def set_workspace(wid):
    if not WID_RE.match(wid or ""):
        wid = "default"
    _ws.set(wid)
    return wid


def current_workspace():
    return _ws.get()


def _now():
    return datetime.now(timezone.utc)


def _stamp():
    n = _now()
    return n.strftime("%Y-%m-%d %H:%M"), int(n.timestamp())


def seed():
    """Sample shop. Clearly labelled sample data; nothing here touched PayPal."""
    ts, t = _stamp()
    day = 86400
    def when(days_ago, hm):
        d = _now() - timedelta(days=days_ago)
        d = d.replace(hour=hm[0], minute=hm[1], second=0, microsecond=0)
        return d.strftime("%Y-%m-%d %H:%M"), int(d.timestamp())
    p = [
        {"id": "p1", "name": "candles", "price": 12.0, "cost": 4.0, "stock": 14},
        {"id": "p2", "name": "handmade soaps", "price": 8.0, "cost": 3.0, "stock": 19},
        {"id": "p3", "name": "jars of honey", "price": 18.0, "cost": 9.0, "stock": 6},
        {"id": "p4", "name": "tote bags", "price": 15.0, "cost": None, "stock": 2},
    ]
    orders = []
    def paid(i, days, hm, items, cust, fee):
        total = round(sum(x["qty"] * x["price"] for x in items), 2)
        a, b = when(days, hm)
        gm = round(sum(x["qty"] * (x["price"] - x["cost"]) for x in items), 2)
        orders.append({"id": f"o{i}", "ts": a, "t": b, "items": items, "total": total, "currency": "USD",
                       "gross_margin": gm, "paypal_fee": fee, "net": round(total - fee, 2),
                       "order_id": f"SAMPLE-{i}", "payer_url": "", "status": "paid",
                       "customer": cust, "sample": True})
    paid(1, 5, (11, 20), [{"name": "candles", "qty": 2, "price": 12.0, "cost": 4.0}], "Alex", 1.21)
    paid(2, 4, (16, 5), [{"name": "handmade soaps", "qty": 3, "price": 8.0, "cost": 3.0}], "Riya", 1.21)
    paid(3, 2, (13, 40), [{"name": "jars of honey", "qty": 1, "price": 18.0, "cost": 9.0},
                           {"name": "candles", "qty": 1, "price": 12.0, "cost": 4.0}], "Alex", 1.17)
    paid(4, 1, (10, 10), [{"name": "candles", "qty": 3, "price": 12.0, "cost": 4.0}], "Meera", 1.55)
    exp = []
    for i, (days, note, amt) in enumerate([(5, "packaging", 15.0), (3, "shipping labels", 9.0)], 1):
        a, b = when(days, (9, 0))
        exp.append({"id": f"e{i}", "ts": a, "t": b, "amount": amt, "currency": "USD", "note": note})
    return {"products": p, "orders": orders, "expenses": exp, "draft": None,
            "created": t, "seeded": True}


# ---------------------------------------------------------------- persistence

def _pg():
    global _pg_ready
    import psycopg2
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    if not _pg_ready:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS kv (k text PRIMARY KEY, v jsonb)")
            cur.execute("ALTER TABLE kv ADD COLUMN IF NOT EXISTS upd timestamptz DEFAULT now()")
        conn.commit()
        _pg_ready = True
    return conn


def _file(wid):
    os.makedirs(DATA_DIR, exist_ok=True)
    return os.path.join(DATA_DIR, f"ws-{wid}.json")


def _load():
    wid = current_workspace()
    if DATABASE_URL:
        conn = _pg()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT v FROM kv WHERE k = %s", [f"ws:{wid}"])
                row = cur.fetchone()
            if row:
                return row[0]
        finally:
            conn.close()
        d = seed()
        _save(d)
        _prune()
        return d
    path = _file(wid)
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    d = seed()
    _save(d)
    _prune()
    return d


def _save(d):
    wid = current_workspace()
    if DATABASE_URL:
        conn = _pg()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO kv (k, v, upd) VALUES (%s, %s, now()) "
                    "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v, upd = now()",
                    [f"ws:{wid}", json.dumps(d)])
            conn.commit()
        finally:
            conn.close()
        return
    tmp = _file(wid) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, _file(wid))


def _prune():
    """Drop workspaces untouched for WORKSPACE_TTL_DAYS. Only ever touches ws:* keys."""
    try:
        if DATABASE_URL:
            conn = _pg()
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM kv WHERE k LIKE 'ws:%%' AND upd < now() - interval '%s days'"
                                % WORKSPACE_TTL_DAYS)
                conn.commit()
            finally:
                conn.close()
        else:
            cutoff = time.time() - WORKSPACE_TTL_DAYS * 86400
            for n in os.listdir(DATA_DIR):
                if n.startswith("ws-") and n.endswith(".json"):
                    p = os.path.join(DATA_DIR, n)
                    if os.path.getmtime(p) < cutoff:
                        os.remove(p)
    except Exception:
        pass


def _next_id(prefix, rows):
    n = 0
    for r in rows:
        m = re.match(rf"^{prefix}(\d+)$", str(r.get("id", "")))
        if m:
            n = max(n, int(m.group(1)))
    return f"{prefix}{n + 1}"


def reset():
    with _lock:
        d = seed()
        _save(d)
        return d


# ------------------------------------------------------------------- catalog

def add_product(name, price, cost=None, stock=0):
    """Add a product, or update an existing one by name. Returns (product, is_new)."""
    with _lock:
        d = _load()
        for p in d["products"]:
            if p["name"].lower() == name.lower():
                p["price"] = price
                if cost is not None:
                    p["cost"] = cost
                if stock:
                    p["stock"] = (p.get("stock") or 0) + stock
                _save(d)
                return p, False
        p = {"id": _next_id("p", d["products"]), "name": name, "price": price,
             "cost": cost, "stock": stock}
        d["products"].append(p)
        _save(d)
        return p, True


def update_product(pid, fields):
    with _lock:
        d = _load()
        p = next((x for x in d["products"] if x["id"] == pid), None)
        if not p:
            return None
        for k in ("name", "price", "cost", "stock"):
            if k in fields:
                p[k] = fields[k]
        _save(d)
        return p


def delete_product(pid):
    with _lock:
        d = _load()
        n = len(d["products"])
        d["products"] = [x for x in d["products"] if x["id"] != pid]
        if len(d["products"]) == n:
            return False
        _save(d)
        return True


def _find_in(d, name):
    name = (name or "").strip().lower()
    if not name:
        return None
    for p in d["products"]:
        if p["name"].lower() == name:
            return p
    for p in d["products"]:
        pn = p["name"].lower()
        if name in pn or pn in name or pn.rstrip("s") == name.rstrip("s"):
            return p
    return None


def find_product(name):
    return _find_in(_load(), name)


# -------------------------------------------------------------------- orders

def _margin(items):
    if not all(i.get("cost") is not None for i in items):
        return None
    return round(sum(i["qty"] * (i["price"] - (i.get("cost") or 0)) for i in items), 2)


def create_order_record(items, order_id, currency, payer_url, customer=None):
    """Reserve stock and record a PENDING order. Not revenue yet."""
    with _lock:
        d = _load()
        for i in items:
            p = _find_in(d, i["name"])
            if p and p.get("stock") is not None:
                p["stock"] = max(0, p["stock"] - i["qty"])
        total = round(sum(i["qty"] * i["price"] for i in items), 2)
        ts, t = _stamp()
        o = {"id": _next_id("o", d["orders"]), "ts": ts, "t": t,
             "items": items, "total": total, "currency": currency,
             "gross_margin": _margin(items), "paypal_fee": None, "net": None,
             "order_id": order_id, "payer_url": payer_url, "status": "pending",
             "customer": customer}
        d["orders"].append(o)
        _save(d)
        return o


def _find_order(d, ref):
    for o in d["orders"]:
        if o["order_id"] == ref or o["id"] == ref:
            return o
    return None


def get_order(ref):
    return _find_order(_load(), ref)


def mark_paid(ref, fee=None, net=None):
    with _lock:
        d = _load()
        o = _find_order(d, ref)
        if not o or o["status"] != "pending":
            return o
        o["status"] = "paid"
        o["paypal_fee"] = fee
        o["net"] = net
        _save(d)
        return o


def mark_cancelled(ref):
    """Restore reserved stock; order never becomes revenue. Only pending orders can cancel."""
    with _lock:
        d = _load()
        o = _find_order(d, ref)
        if not o or o["status"] != "pending":
            return None
        o["status"] = "cancelled"
        for i in o["items"]:
            p = _find_in(d, i["name"])
            if p and p.get("stock") is not None:
                p["stock"] += i["qty"]
        _save(d)
        return o


# ------------------------------------------------------------------ expenses

def record_expense(amount, currency, note):
    with _lock:
        d = _load()
        ts, t = _stamp()
        e = {"id": _next_id("e", d["expenses"]), "ts": ts, "t": t,
             "amount": amount, "currency": currency, "note": note}
        d["expenses"].append(e)
        _save(d)
        return e


def delete_expense(eid):
    with _lock:
        d = _load()
        n = len(d["expenses"])
        d["expenses"] = [x for x in d["expenses"] if x["id"] != eid]
        if len(d["expenses"]) == n:
            return False
        _save(d)
        return True


# ------------------------------------------------------------- draft (confirm)

def set_draft(draft):
    with _lock:
        d = _load()
        d["draft"] = draft
        _save(d)


def take_draft():
    with _lock:
        d = _load()
        draft = d.get("draft")
        if draft:
            d["draft"] = None
            _save(d)
        return draft


def peek_draft():
    return _load().get("draft")


# ------------------------------------------------------------------- reports

def _summary(d):
    paid = [o for o in d["orders"] if o["status"] == "paid"]
    pending = [o for o in d["orders"] if o["status"] == "pending"]
    rev = round(sum(o["total"] for o in paid), 2)
    exp = round(sum(e["amount"] for e in d["expenses"]), 2)
    known = [o for o in paid if o["gross_margin"] is not None]
    gm = round(sum(o["gross_margin"] for o in known), 2)
    fees = round(sum(o["paypal_fee"] or 0 for o in paid), 2)
    pend_total = round(sum(o["total"] for o in pending), 2)
    return {"revenue": rev, "expenses": exp, "gross_margin_known": gm,
            "profit_known_orders": round(gm - fees, 2), "orders": len(d["orders"]),
            "paypal_fees": fees, "paid_orders": len(paid), "pending_orders": len(pending),
            "pending_total": pend_total,
            "products": len(d["products"]), "unknown_cost_orders": len(paid) - len(known),
            "after_expenses": round(gm - fees - exp, 2)}


def summary():
    return _summary(_load())


def daily_revenue(d, days=7):
    """Paid revenue per UTC day for the last N days (ending today)."""
    today = _now().date()
    out = []
    for k in range(days - 1, -1, -1):
        day = today - timedelta(days=k)
        key = day.strftime("%Y-%m-%d")
        tot = round(sum(o["total"] for o in d["orders"]
                        if o["status"] == "paid" and (o.get("ts") or "").startswith(key)), 2)
        out.append({"day": key, "label": day.strftime("%a"), "revenue": tot})
    return out


def state():
    d = _load()
    return {"products": d["products"], "orders": d["orders"][-50:],
            "expenses": d["expenses"][-50:], "summary": _summary(d),
            "daily": daily_revenue(d), "has_draft": bool(d.get("draft"))}


def full():
    return copy.deepcopy(_load())
