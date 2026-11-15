import os, re, secrets, time, threading
from flask import Flask, request, jsonify, send_from_directory, redirect, g, make_response
from werkzeug.middleware.proxy_fix import ProxyFix
import ai_parser, paypal_client, store

app = Flask(__name__, static_folder="static", static_url_path="")
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

COOKIE = "onevoice_ws"
MAX_QTY = 1000
MAX_MONEY = 100000.0

# ----------------------------------------------------------- workspace + limits

_hits = {}
_hits_lock = threading.Lock()


def _limited(key, limit, window=60):
    now = time.time()
    with _hits_lock:
        q = [t for t in _hits.get(key, []) if now - t < window]
        if len(q) >= limit:
            _hits[key] = q
            return True
        q.append(now)
        _hits[key] = q
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > window]:
                _hits.pop(k, None)
    return False


@app.before_request
def _workspace():
    if request.path.startswith("/static") or request.path in ("/healthz", "/mark.png", "/SpaceGrotesk.ttf"):
        return
    wid = request.cookies.get(COOKIE, "")
    g.new_cookie = None
    if not store.WID_RE.match(wid):
        wid = secrets.token_urlsafe(18)
        g.new_cookie = wid
    # PayPal return links carry the workspace so capture works even if cookies are blocked
    if request.path == "/paypal/return" and store.WID_RE.match(request.args.get("ws", "")):
        wid = request.args["ws"]
    g.wid = store.set_workspace(wid)


@app.after_request
def _headers(resp):
    if getattr(g, "new_cookie", None):
        resp.set_cookie(COOKIE, g.new_cookie, max_age=14 * 86400, httponly=True,
                        samesite="Lax", secure=request.is_secure)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def _base():
    return os.environ.get("PUBLIC_BASE_URL", "").rstrip("/") or request.host_url.rstrip("/")


def _num(v, lo=0.0, hi=MAX_MONEY):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    if x != x or x < lo or x > hi:
        return None
    return round(x, 2)


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/healthz")
def healthz():
    return jsonify({"ok": True})


@app.get("/api/status")
def status():
    return jsonify({"paypal_mode": paypal_client.MODE,
                    "ai_engine": "gemini" if ai_parser.GEMINI_KEY else "fallback",
                    "version": "2.0"})


@app.get("/api/state")
def state():
    return jsonify(store.state())


@app.get("/api/export.csv")
def export_csv():
    """Ledger + expenses as CSV. Cells starting with =, +, -, @ are prefixed
    with ' so spreadsheet apps don't treat them as formulas."""
    import csv, io
    def safe(v):
        s = "" if v is None else str(v)
        return "'" + s if s[:1] in ("=", "+", "-", "@") else s
    d = store.full()
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["1voice demo export - PayPal sandbox data, no real money"])
    w.writerow([])
    w.writerow(["ORDERS"])
    w.writerow(["id", "time", "customer", "items", "total", "gross_margin",
                "paypal_fee", "net_proceeds", "status"])
    for o in d["orders"]:
        items = "; ".join(f"{i['qty']}x {i['name']}" for i in o["items"])
        w.writerow([safe(o["id"]), safe(o.get("ts")), safe(o.get("customer") or "unknown"),
                    safe(items), safe(o["total"]), safe(o.get("gross_margin")),
                    safe(o.get("paypal_fee")), safe(o.get("net")), safe(o["status"])])
    w.writerow([])
    w.writerow(["EXPENSES"])
    w.writerow(["time", "note", "amount"])
    for e in d["expenses"]:
        w.writerow([safe(e.get("ts")), safe(e.get("note")), safe(e.get("amount"))])
    from flask import Response
    return Response(buf.getvalue(), mimetype="text/csv",
                    headers={"Content-Disposition": "attachment; filename=1voice-ledger.csv"})


def _money(x):
    return f"{x:,.2f}"


def settle(o):
    """Check one pending order against PayPal; capture if approved; mark paid only on success.
    Returns (message, outcome) where outcome is paid | pending | cancelled | error."""
    try:
        remote = paypal_client.get_order(o["order_id"])
        st = remote.get("status")
        if st in ("APPROVED", "CREATED") and paypal_client.MODE == "demo":
            st = "APPROVED"  # demo mode simulates the buyer having paid
        if st == "APPROVED":
            cap = paypal_client.capture_order(o["order_id"])
            if cap["status"] == "COMPLETED":
                store.mark_paid(o["order_id"], fee=cap.get("paypal_fee"), net=cap.get("net"))
                fee_txt = (f" PayPal fee: ${_money(cap['paypal_fee'])}."
                           if cap.get("paypal_fee") else "")
                return (f"Payment verified and captured - order {o['id']} "
                        f"is now a PAID sale of ${_money(o['total'])}.{fee_txt}"), "paid"
            return f"Capture returned {cap['status']} - not marking paid.", "pending"
        if st == "COMPLETED":
            # already captured (e.g. verify clicked twice, or captured outside this app)
            store.mark_paid(o["order_id"])
            return (f"PayPal shows order {o['id']} already completed - recorded as a PAID sale "
                    f"of ${_money(o['total'])}. Fee details unavailable."), "paid"
        if st in ("VOIDED", "EXPIRED"):
            store.mark_cancelled(o["order_id"])
            return f"Checkout was {st.lower()} - order cancelled, stock released.", "cancelled"
        return (f"PayPal shows status {st}. The buyer hasn't completed "
                "checkout yet - still pending, not a sale."), "pending"
    except Exception as e:
        return (f"Couldn't verify with PayPal right now ({type(e).__name__}). "
                "Order stays pending."), "error"


def _pending(ref=None):
    pending = [o for o in store.full()["orders"] if o["status"] == "pending"]
    if ref:
        return next((x for x in pending if x["order_id"] == ref or x["id"] == ref), None)
    return pending[-1] if pending else None


@app.post("/api/orders/verify")
def verify_order():
    ref = (request.get_json(silent=True) or {}).get("order_id")
    o = _pending(ref)
    if not o:
        return jsonify({"message": "No pending order to verify."})
    msg, outcome = settle(o)
    return jsonify({"message": msg, "outcome": outcome})


@app.post("/api/orders/cancel")
def cancel_order():
    ref = (request.get_json(silent=True) or {}).get("order_id")
    o = _pending(ref)
    if not o:
        return jsonify({"message": "No such pending order."})
    store.mark_cancelled(o["order_id"])
    return jsonify({"message": f"Order {o['id']} cancelled, reserved stock released. "
                               "It never counted as revenue."})


@app.get("/paypal/return")
def paypal_return():
    """The buyer lands here after approving on PayPal. Capture + record, then back to the app."""
    token = request.args.get("token", "")
    o = store.get_order(token) if token else None
    if not o:
        return redirect("/?pp=unknown")
    if o["status"] != "pending":
        return redirect(f"/?pp={o['status']}&o={o['id']}")
    if request.args.get("demo") and paypal_client.MODE != "demo":
        return redirect("/?pp=unknown")
    _, outcome = settle(o)
    return redirect(f"/?pp={outcome}&o={o['id']}")


@app.get("/paypal/cancel")
def paypal_cancel():
    return redirect("/?pp=abandoned")


# ----------------------------------------------------------------- manual CRUD

@app.post("/api/products")
def api_add_product():
    b = request.get_json(silent=True) or {}
    name = str(b.get("name") or "").strip()[:60]
    price = _num(b.get("price"))
    cost = _num(b.get("cost")) if b.get("cost") not in (None, "") else None
    stock = _num(b.get("stock") or 0, 0, 100000)
    if not name or price is None or stock is None:
        return jsonify({"error": "Need a name, a price and a stock count (numbers, not negative)."}), 400
    p, is_new = store.add_product(name, price, cost, int(stock))
    return jsonify({"product": p, "created": is_new})


@app.patch("/api/products/<pid>")
def api_update_product(pid):
    b = request.get_json(silent=True) or {}
    fields = {}
    if "name" in b:
        n = str(b["name"] or "").strip()[:60]
        if not n:
            return jsonify({"error": "Name can't be empty."}), 400
        fields["name"] = n
    if "price" in b:
        v = _num(b["price"])
        if v is None:
            return jsonify({"error": "Price must be a non-negative number."}), 400
        fields["price"] = v
    if "cost" in b:
        v = None if b["cost"] in (None, "") else _num(b["cost"])
        if b["cost"] not in (None, "") and v is None:
            return jsonify({"error": "Cost must be a non-negative number."}), 400
        fields["cost"] = v
    if "stock" in b:
        v = _num(b["stock"], 0, 100000)
        if v is None:
            return jsonify({"error": "Stock must be a non-negative number."}), 400
        fields["stock"] = int(v)
    p = store.update_product(pid, fields)
    return (jsonify({"product": p}) if p else (jsonify({"error": "No such product."}), 404))


@app.delete("/api/products/<pid>")
def api_delete_product(pid):
    return jsonify({"deleted": store.delete_product(pid)})


@app.post("/api/expenses")
def api_add_expense():
    b = request.get_json(silent=True) or {}
    amt = _num(b.get("amount"))
    note = str(b.get("note") or "").strip()[:80]
    if not amt or not note:
        return jsonify({"error": "Need an amount above zero and a note."}), 400
    return jsonify({"expense": store.record_expense(amt, "USD", note)})


@app.delete("/api/expenses/<eid>")
def api_delete_expense(eid):
    return jsonify({"deleted": store.delete_expense(eid)})


@app.post("/api/reset")
def api_reset():
    if _limited("reset:" + g.wid, 10, 3600):
        return jsonify({"error": "Too many resets, try later."}), 429
    store.reset()
    return jsonify({"ok": True})


def _checkout(draft):
    resolved, total = draft["items"], draft["total"]
    desc = ", ".join(f"{i['qty']}x {i['name']}" for i in resolved)
    base = _base()
    try:
        res = paypal_client.create_order(total, "USD", desc,
                                         return_url=f"{base}/paypal/return?ws={g.wid}",
                                         cancel_url=f"{base}/paypal/cancel")
    except Exception as e:
        store.set_draft(draft)  # keep the draft so the seller can retry
        return {"message": f"PayPal sandbox didn't create the checkout ({type(e).__name__}). "
                           "Nothing was recorded - try confirming again."}
    o = store.create_order_record(resolved, res["id"], "USD", res["approve_url"],
                                  customer=draft.get("customer"))
    gm = o["gross_margin"]
    gm_txt = (f" Gross product margin if paid: ${_money(gm)} (before fees/expenses)."
              if gm is not None else " Cost not recorded for these item(s), so margin is unknown.")
    return {"message": f"Checkout link created in the PayPal sandbox: {desc}, ${_money(total)}. "
                       f"Link: {res['approve_url']} Status: PENDING - stock is reserved, but this is "
                       f"not a sale until the buyer pays on PayPal's page. When they return here the "
                       f"payment is verified automatically (or tap Verify).{gm_txt}",
            "result": {"id": res["id"], "approve_url": res["approve_url"]}, "order_ref": o["id"]}


def handle(intent, confirmed):
    action = intent.get("action")

    if action == "add_product":
        name = intent.get("name")
        price = intent.get("price")
        if not name or price is None:
            return {"message": "To add a product I need its name and selling price - e.g. "
                               "'add 20 candles at $12, cost me $4'."}
        price = _num(price)
        cost = _num(intent["cost"]) if intent.get("cost") is not None else None
        stock = _num(intent.get("stock") or 0, 0, 100000)
        if price is None or stock is None or (intent.get("cost") is not None and cost is None):
            return {"message": "Those numbers don't look right - prices and costs must be positive amounts."}
        p, is_new = store.add_product(str(name).strip()[:60], price, cost, int(stock))
        cost_txt = f"cost ${_money(p['cost'])}" if p.get("cost") is not None else "cost not recorded"
        verb = "Added" if is_new else "Updated (stock topped up)"
        return {"message": f"{verb} {p['name']}: {p['stock']} in stock at "
                           f"${_money(p['price'])} each ({cost_txt})."}

    if action == "record_expense":
        amt = intent.get("amount")
        amt = _num(amt)
        if not amt:
            return {"message": "How much did you spend, and on what? e.g. 'spent $15 on packaging'."}
        e = store.record_expense(amt, "USD", str(intent.get("note") or "expense").strip()[:80])
        return {"message": f"Recorded ${_money(e['amount'])} on {e['note']}.", "result": e}

    if action == "earnings_query":
        s = store.summary()
        orders = store.full()["orders"]
        paid = [o for o in orders if o["status"] == "paid"]
        if intent.get("query") == "last_order":
            if paid:
                last = paid[-1]
                items = ", ".join(f"{i['qty']}x {i['name']}" for i in last["items"])
                if last["gross_margin"] is None:
                    return {"message": f"Last paid order ({items}): revenue ${_money(last['total'])}. "
                                       "Product cost isn't recorded, so margin is unknown - "
                                       "tell me the cost and I'll compute it."}
                fee_txt = ""
                if last.get("paypal_fee") is not None:
                    fee_txt = f" PayPal fee was ${_money(last['paypal_fee'])}"
                    if last.get("net") is not None:
                        fee_txt += f"; PayPal net proceeds ${_money(last['net'])}"
                        profit = round(last["gross_margin"] - last["paypal_fee"], 2)
                        fee_txt += (f". Profit after product cost and PayPal fee: "
                                    f"${_money(profit)} (before other expenses)")
                    fee_txt += "."
                return {"message": f"Last paid order ({items}): revenue ${_money(last['total'])}, "
                                   f"gross product margin ${_money(last['gross_margin'])} "
                                   f"(before fees/expenses).{fee_txt}"}
            return {"message": "No paid orders yet. Pending checkouts don't count as earnings "
                               "until the buyer pays."}
        unk = f" {s['unknown_cost_orders']} paid order(s) missing costs, excluded from margin." if s["unknown_cost_orders"] else ""
        pend = f" {s['pending_orders']} checkout(s) still pending - not counted." if s["pending_orders"] else ""
        return {"message": f"Paid so far: ${_money(s['revenue'])} revenue across {s['paid_orders']} "
                           f"paid order(s); ${_money(s['expenses'])} recorded expenses; "
                           f"${_money(s['gross_margin_known'])} gross product margin on "
                           f"cost-known orders (before fees/expenses).{unk}{pend}"}

    if action == "insights_query":
        d = store.full()
        paid = [o for o in d["orders"] if o["status"] == "paid"]
        pending = [o for o in d["orders"] if o["status"] == "pending"]
        prods = d["products"]
        parts = []
        totals = {}
        for o in paid:
            for i in o["items"]:
                q, r = totals.get(i["name"], (0, 0.0))
                totals[i["name"]] = (q + i["qty"], round(r + i["qty"] * i["price"], 2))
        if totals:
            name, (q, r) = max(totals.items(), key=lambda kv: kv[1][0])
            parts.append(f"Top seller: {name} ({q} sold across paid orders, ${_money(r)} revenue).")
        else:
            parts.append("No paid sales yet - pending checkouts don't count as sales.")
        low = [p for p in prods if p.get("stock") is not None and p["stock"] <= 3]
        if low:
            parts.append("Low stock: " + ", ".join(f"{p['name']} ({p['stock']} left)" for p in low)
                         + " - worth restocking.")
        if pending:
            parts.append("Awaiting buyer payment: " + ", ".join(f"{o['id']} (${_money(o['total'])})" for o in pending)
                         + " - not sales yet.")
        return {"message": " ".join(parts)}

    if action == "customer_query":
        name = (intent.get("customer") or intent.get("name") or "").strip()
        if name:
            name = name[:1].upper() + name[1:]
        d = store.full()
        orders = d["orders"]
        def known(o):
            c = (o.get("customer") or "").strip()
            return c if c else "unknown"
        if name:
            mine = [o for o in orders if known(o).lower() == name.lower()]
            if not mine:
                return {"message": f"No orders recorded for {name} yet."}
            paid = [o for o in mine if o["status"] == "paid"]
            pend = [o for o in mine if o["status"] == "pending"]
            parts = []
            if paid:
                tot = round(sum(o["total"] for o in paid), 2)
                items = ", ".join(f"{i['qty']}x {i['name']}" for o in paid for i in o["items"])
                parts.append(f"{name} has paid ${_money(tot)} across {len(paid)} order(s) ({items}).")
            if pend:
                parts.append("Unpaid checkout(s): " + ", ".join(f"{o['id']} (${_money(o['total'])})" for o in pend)
                             + " - pending, not sales yet.")
            return {"message": " ".join(parts) or f"No paid orders for {name} yet."}
        cust = {}
        for o in orders:
            if o["status"] == "cancelled":
                continue
            c = known(o)
            v = cust.setdefault(c, {"paid": 0.0, "pending": 0.0})
            if o["status"] == "paid":
                v["paid"] = round(v["paid"] + o["total"], 2)
            elif o["status"] == "pending":
                v["pending"] = round(v["pending"] + o["total"], 2)
        if not cust:
            return {"message": "No customers yet."}
        lines = [f"{c}: ${_money(v['paid'])} paid"
                 + (f", ${_money(v['pending'])} in unpaid checkout(s)" if v["pending"] else "")
                 for c, v in cust.items()]
        return {"message": "Customers:\n" + "\n".join(lines)
                           + "\nUnpaid checkouts are pending, not sales yet."}

    if action == "profit_query":
        prods = store.full()["products"]
        rows = [p for p in prods if p.get("cost") is not None and p.get("price") is not None]
        unknown = [p["name"] for p in prods if p.get("cost") is None]
        if not rows:
            return {"message": "No product costs recorded yet - tell me one, e.g. 'candles cost me $4', "
                               "and I'll rank margins."}
        ranked = sorted(rows, key=lambda p: p["price"] - p["cost"], reverse=True)
        best = ranked[0]
        lines = [f"{p['name']} ${_money(p['price'] - p['cost'])}/unit" for p in ranked]
        unk = f" Excluded (cost unknown): {', '.join(unknown)}." if unknown else ""
        return {"message": f"Best margin per unit: {best['name']} at ${_money(best['price'] - best['cost'])}. "
                           f"Ranking: " + "; ".join(lines)
                           + ". Per-unit margins, before PayPal fees and other expenses." + unk}

    if action == "spending_query":
        s = store.summary()
        return {"message": f"Recorded spending: ${_money(s['expenses'])} across "
                           f"{len(store.full()['expenses'])} expense(s)."}

    if action == "catalog_query":
        prods = store.full()["products"]
        if not prods:
            return {"message": "Catalog is empty. Add something: 'add 20 candles at $12, cost me $4'."}
        lines = [f"{p['name']} - {p.get('stock',0)} available at ${_money(p['price'])}"
                 + (f" (cost ${_money(p['cost'])})" if p.get("cost") is not None else " (cost unknown)")
                 for p in prods]
        return {"message": "Your catalog:\n" + "\n".join(lines)}

    if action == "sell":
        items = intent.get("items") or []
        if not items:
            return {"message": "What are we selling? e.g. 'sell 2 candles to Alex'."}
        resolved, problems = [], []
        for i in items[:10]:
            p = store.find_product(i.get("name"))
            try:
                qty = int(i.get("qty") or 1)
            except (TypeError, ValueError):
                qty = 1
            qty = max(1, min(qty, MAX_QTY))
            price = _num(i.get("price")) if i.get("price") else (p["price"] if p else None)
            if not p:
                problems.append(f"'{i.get('name')}' isn't in your catalog - add it first "
                                f"('add 10 {i.get('name')} at $8, cost me $3').")
                continue
            if price is None:
                problems.append(f"No price for {p['name']} yet.")
                continue
            if p.get("stock") is not None and qty > p["stock"]:
                problems.append(f"Only {p['stock']} {p['name']} available.")
                continue
            resolved.append({"name": p["name"], "qty": qty, "price": float(price),
                             "cost": p.get("cost")})
        if problems:
            return {"message": "\n".join(problems)}
        total = round(sum(i["qty"] * i["price"] for i in resolved), 2)
        if total <= 0:
            return {"message": "That order totals $0.00 - set a price first."}
        desc = ", ".join(f"{i['qty']}x {i['name']}" for i in resolved)
        customer = (intent.get("customer") or "").strip()[:40] or None
        if customer:
            customer = customer[:1].upper() + customer[1:]
        store.set_draft({"items": resolved, "customer": customer, "total": total})
        return {"needs_confirm": True,
                "message": f"Draft order: {desc} for ${_money(total)}"
                           + (f" to {customer}" if customer else "")
                           + ". Confirm to create the PayPal checkout link. "
                           "It only becomes a sale once the buyer pays."}

    if action == "confirm_draft":
        draft = store.take_draft()
        if not draft:
            return {"message": "There's no draft order waiting. Say what you want to sell first, "
                               "e.g. 'sell 2 candles to Alex'."}
        return _checkout(draft)

    if action == "cancel_order":
        ref = intent.get("order_ref")
        d = store.full()
        pending = [x for x in d["orders"] if x["status"] == "pending"]
        o = next((x for x in pending if x["id"] == ref or x["order_id"] == ref),
                 pending[-1] if (pending and not ref) else None)
        if not o:
            return {"message": "No pending order by that reference."}
        store.mark_cancelled(o["order_id"])
        return {"message": f"Order {o['id']} cancelled - reserved stock released. "
                           "It never counted as revenue."}

    return {"message": "I didn't catch that. Try 'sell 2 candles to Alex', 'add 20 candles at $12 "
                       "cost me $4', 'spent $15 on packaging', or 'what did I earn today?'."}


@app.post("/api/command")
def command():
    if _limited("cmd:" + (request.remote_addr or "?"), 40):
        return jsonify({"error": "Slow down a little - too many commands this minute."}), 429
    body = request.get_json(silent=True) or {}
    text = str(body.get("text") or "").strip()[:300]
    if not text:
        return jsonify({"error": "empty command"}), 400
    if body.get("confirmed"):
        # Confirm button: act only on the server-side draft, never on client-supplied order data.
        intent, engine = {"action": "confirm_draft"}, "button"
    else:
        intent, engine = ai_parser.parse(text)
    try:
        reply = handle(intent, bool(body.get("confirmed")))
    except Exception as e:
        app.logger.exception("command failed")
        reply = {"message": "Something went wrong handling that. Nothing was changed - try rephrasing."}
    reply["engine"] = engine
    return jsonify(reply)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8091)))
