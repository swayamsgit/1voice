import os
from flask import Flask, request, jsonify, send_from_directory
import ai_parser, paypal_client, store

LAST_DRAFT = {}  # single-seller app: the most recent unconfirmed sell draft

app = Flask(__name__, static_folder="static", static_url_path="")


@app.get("/")
def index():
    return send_from_directory("static", "index.html")


@app.get("/api/status")
def status():
    return jsonify({"paypal_mode": paypal_client.MODE,
                    "ai_engine": "gemini" if ai_parser.GEMINI_KEY else "fallback"})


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
    d = store.state()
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


@app.post("/api/orders/verify")
def verify_order():
    """Check a pending order against PayPal; capture if approved; mark paid only on success."""
    ref = (request.json or {}).get("order_id")
    d = store.state()
    pending = [o for o in d["orders"] if o["status"] == "pending"]
    o = next((x for x in pending if x["order_id"] == ref or x["id"] == ref),
             pending[-1] if pending else None)
    if not o:
        return jsonify({"message": "No pending order to verify."})
    try:
        remote = paypal_client.get_order(o["order_id"])
        st = remote.get("status")
        if st in ("APPROVED", "CREATED") and paypal_client.MODE == "demo":
            st = "APPROVED"  # demo mode simulates the buyer having paid
        if st == "APPROVED":
            cap = paypal_client.capture_order(o["order_id"])
            if cap["status"] == "COMPLETED":
                store.mark_paid(o["order_id"], fee=cap.get("paypal_fee"),
                                net=cap.get("net"))
                fee_txt = (f" PayPal fee: ${_money(cap['paypal_fee'])}."
                           if cap.get("paypal_fee") is not None else "")
                return jsonify({"message": f"Payment verified and captured - order {o['id']} "
                                           f"is now a PAID sale of ${_money(o['total'])}.{fee_txt}"})
            return jsonify({"message": f"Capture returned {cap['status']} - not marking paid."})
        if st in ("VOIDED", "EXPIRED"):
            store.mark_cancelled(o["order_id"])
            return jsonify({"message": f"Checkout was {st.lower()} - order cancelled, stock released."})
        return jsonify({"message": f"PayPal shows status {st}. The buyer hasn't completed "
                                   "checkout yet - still pending, not a sale."})
    except Exception as e:
        return jsonify({"message": f"Couldn't verify with PayPal right now ({type(e).__name__}). "
                                   "Order stays pending."})


@app.post("/api/orders/cancel")
def cancel_order():
    ref = (request.json or {}).get("order_id")
    d = store.state()
    pending = [o for o in d["orders"] if o["status"] == "pending"]
    o = next((x for x in pending if x["order_id"] == ref or x["id"] == ref), None)
    if not o:
        return jsonify({"message": "No such pending order."})
    store.mark_cancelled(o["order_id"])
    return jsonify({"message": f"Order {o['id']} cancelled, reserved stock released. "
                               "It never counted as revenue."})


def handle(intent, confirmed):
    action = intent.get("action")

    if action == "add_product":
        name = intent.get("name")
        price = intent.get("price")
        if not name or price is None:
            return {"message": "To add a product I need its name and selling price - e.g. "
                               "'add 20 candles at $12, cost me $4'."}
        p, is_new = store.add_product(name, float(price),
                                      float(intent["cost"]) if intent.get("cost") is not None else None,
                                      int(intent.get("stock") or 0))
        cost_txt = f"cost ${_money(p['cost'])}" if p.get("cost") is not None else "cost not recorded"
        verb = "Added" if is_new else "Updated"
        return {"message": f"{verb} {p['name']}: {p['stock']} in stock at "
                           f"${_money(p['price'])} each ({cost_txt})."}

    if action == "record_expense":
        amt = intent.get("amount")
        if not amt:
            return {"message": "How much did you spend, and on what? e.g. 'spent $15 on packaging'."}
        e = store.record_expense(float(amt), intent.get("currency") or "USD",
                                 intent.get("note") or "expense")
        return {"message": f"Recorded ${_money(e['amount'])} on {e['note']}.", "result": e}

    if action == "earnings_query":
        s = store.summary()
        orders = store.state()["orders"]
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
        d = store.state()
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
        d = store.state()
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
        prods = store.state()["products"]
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
                           f"{len(store.state()['expenses'])} expense(s)."}

    if action == "catalog_query":
        prods = store.state()["products"]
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
        for i in items:
            p = store.find_product(i.get("name"))
            qty = int(i.get("qty") or 1)
            price = i.get("price") or (p["price"] if p else None)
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
        desc = ", ".join(f"{i['qty']}x {i['name']}" for i in resolved)
        customer = intent.get("customer")
        if not confirmed:
            LAST_DRAFT.clear()
            LAST_DRAFT.update({"action": "sell", "items": resolved,
                               "customer": customer, "total": total})
            return {"needs_confirm": True,
                    "message": f"Draft order: {desc} for ${ _money(total)}"
                               + (f" to {customer}" if customer else "")
                               + ". Confirm to create the PayPal checkout link. "
                               "It only becomes a sale once the buyer pays.",
                    "pending": {"intent": {"action": "sell", "items": resolved,
                                           "customer": customer, "total": total}}}
        res = paypal_client.create_order(total, "USD", desc)
        o = store.create_order_record(resolved, res["id"], "USD", res["approve_url"], customer=customer)
        LAST_DRAFT.clear()
        gm = o["gross_margin"]
        gm_txt = (f" Gross product margin if paid: ${_money(gm)} (before fees/expenses)."
                  if gm is not None else " Cost not recorded for these item(s), so margin is unknown.")
        return {"message": f"Checkout link created in the PayPal sandbox: {desc}, "
                           f"${_money(total)}. Link: {res['approve_url']} "
                           f"Status: PENDING - stock is reserved, but this is not a sale "
                           f"until payment is verified.{gm_txt}",
                "result": res, "order_ref": o["id"]}

    if action == "confirm_draft":
        if not LAST_DRAFT:
            return {"message": "There's no draft order waiting. Say what you want to sell first, "
                               "e.g. 'sell 2 candles to Alex'."}
        draft = dict(LAST_DRAFT)
        LAST_DRAFT.clear()
        resolved = draft["items"]
        total = draft["total"]
        desc = ", ".join(f"{i['qty']}x {i['name']}" for i in resolved)
        res = paypal_client.create_order(total, "USD", desc)
        o = store.create_order_record(resolved, res["id"], "USD", res["approve_url"], customer=draft.get("customer"))
        return {"message": f"Voice-confirmed. Checkout link created in the PayPal sandbox: {desc}, "
                           f"${_money(total)}. Link: {res['approve_url']} "
                           f"Status: PENDING until the buyer pays on PayPal's page - "
                           f"then say or tap 'verify' to record the sale.",
                "result": res, "order_ref": o["id"]}

    if action == "cancel_order":
        ref = intent.get("order_ref")
        d = store.state()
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
    body = request.json or {}
    text = (body.get("text") or "").strip()
    if not text:
        return jsonify({"error": "empty command"}), 400
    intent, engine = ai_parser.parse(text)
    override = body.get("override") or {}
    if override.get("intent"):
        intent = override["intent"]
        intent["action"] = "sell"
    reply = handle(intent, bool(body.get("confirmed")))
    reply["engine"] = engine
    reply["intent"] = intent
    return jsonify(reply)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8091)))
