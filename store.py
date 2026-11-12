"""Seller data: catalog, orders (pending/paid/cancelled), expenses. JSON persistence.

Accounting rules:
- An order is NOT a sale. Revenue and margin count only after verified capture.
- Stock is RESERVED at order creation and restored if the checkout is cancelled/failed.
- Margin shown per order is gross product margin (revenue - product cost), before
  PayPal fees and expenses unless those are recorded.
"""
import json, os, time, itertools

DATA = os.environ.get("ONEVOICE_DATA", os.path.join(os.path.dirname(__file__), "data.json"))
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
_seq = itertools.count(1)
_pg_ready = False

EMPTY = {"products": [], "orders": [], "expenses": []}


def _pg():
    global _pg_ready
    import psycopg2
    conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    if not _pg_ready:
        with conn.cursor() as cur:
            cur.execute("CREATE TABLE IF NOT EXISTS kv (k text PRIMARY KEY, v jsonb)")
        conn.commit()
        _pg_ready = True
    return conn


def _load():
    if DATABASE_URL:
        conn = _pg()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT v FROM kv WHERE k = 'store'")
                row = cur.fetchone()
            if row:
                return row[0]
            return dict(EMPTY)
        finally:
            conn.close()
    if os.path.exists(DATA):
        with open(DATA) as f:
            return json.load(f)
    return dict(EMPTY)


def _save(d):
    if DATABASE_URL:
        conn = _pg()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO kv (k, v) VALUES ('store', %s) "
                    "ON CONFLICT (k) DO UPDATE SET v = EXCLUDED.v",
                    [json.dumps(d)])
            conn.commit()
        finally:
            conn.close()
        return
    with open(DATA, "w") as f:
        json.dump(d, f, indent=1)


def add_product(name, price, cost=None, stock=0):
    d = _load()
    for p in d["products"]:
        if p["name"].lower() == name.lower():
            p.update({k: v for k, v in {"price": price, "cost": cost, "stock": stock}.items()
                      if v is not None})
            _save(d)
            return p, False
    p = {"id": f"p{next(_seq)}", "name": name, "price": price, "cost": cost, "stock": stock}
    d["products"].append(p)
    _save(d)
    return p, True


def _find_in(d, name):
    name = (name or "").lower()
    for p in d["products"]:
        if p["name"].lower() == name or name in p["name"].lower():
            return p
    return None


def find_product(name):
    return _find_in(_load(), name)


def _margin(items):
    costs_known = all(i.get("cost") is not None for i in items)
    if not costs_known:
        return None
    return round(sum(i["qty"] * (i["price"] - (i.get("cost") or 0)) for i in items), 2)


def create_order_record(items, order_id, currency, payer_url, customer=None):
    """Reserve stock and record a PENDING order. Not revenue yet."""
    d = _load()
    for i in items:
        p = _find_in(d, i["name"])
        if p and p.get("stock") is not None:
            p["stock"] = max(0, p["stock"] - i["qty"])
    total = round(sum(i["qty"] * i["price"] for i in items), 2)
    o = {"id": f"o{len(d['orders'])+1}", "ts": time.strftime("%Y-%m-%d %H:%M"),
         "items": items, "total": total, "currency": currency,
         "gross_margin": _margin(items), "paypal_fee": None, "net": None,
         "order_id": order_id, "payer_url": payer_url, "status": "pending",
         "customer": customer}
    d["orders"].append(o)
    _save(d)
    return o


def _find_order(d, order_ref):
    for o in d["orders"]:
        if o["order_id"] == order_ref or o["id"] == order_ref:
            return o
    return d["orders"][-1] if d["orders"] else None


def mark_paid(order_ref, fee=None, net=None):
    d = _load()
    o = _find_order(d, order_ref)
    if not o:
        return None
    o["status"] = "paid"
    o["paypal_fee"] = fee
    o["net"] = net
    _save(d)
    return o


def mark_cancelled(order_ref):
    """Restore reserved stock; order never becomes revenue."""
    d = _load()
    o = _find_order(d, order_ref)
    if not o:
        return None
    o["status"] = "cancelled"
    for i in o["items"]:
        p = _find_in(d, i["name"])
        if p and p.get("stock") is not None:
            p["stock"] += i["qty"]
    _save(d)
    return o


def record_expense(amount, currency, note):
    d = _load()
    e = {"id": f"e{len(d['expenses'])+1}", "ts": time.strftime("%Y-%m-%d %H:%M"),
         "amount": amount, "currency": currency, "note": note}
    d["expenses"].append(e)
    _save(d)
    return e


def summary():
    d = _load()
    paid = [o for o in d["orders"] if o["status"] == "paid"]
    pending = [o for o in d["orders"] if o["status"] == "pending"]
    rev = round(sum(o["total"] for o in paid), 2)
    exp = round(sum(e["amount"] for e in d["expenses"]), 2)
    known = [o for o in paid if o["gross_margin"] is not None]
    gm = round(sum(o["gross_margin"] for o in known), 2)
    fees = round(sum(o["paypal_fee"] or 0 for o in paid), 2)
    return {"revenue": rev, "expenses": exp, "gross_margin_known": gm,
            "profit_known_orders": round(gm - fees, 2), "orders": len(d["orders"]),
            "paypal_fees": fees, "paid_orders": len(paid), "pending_orders": len(pending),
            "products": len(d["products"]), "unknown_cost_orders": len(paid) - len(known)}


def state():
    d = _load()
    return {"products": d["products"], "orders": d["orders"][-10:],
            "expenses": d["expenses"][-10:], "summary": summary()}
