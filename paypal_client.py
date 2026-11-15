"""PayPal sandbox REST client: OAuth, Orders v2, Invoicing v2.

Runs in two modes:
  - LIVE  : real sandbox calls when PAYPAL_CLIENT_ID / PAYPAL_CLIENT_SECRET are set
  - DEMO  : deterministic simulated responses (same shapes) so the app is
            fully demonstrable without credentials
"""
import os, base64, time, itertools
import requests

CLIENT_ID = os.environ.get("PAYPAL_CLIENT_ID", "").strip()
CLIENT_SECRET = os.environ.get("PAYPAL_CLIENT_SECRET", "").strip()
BASE = "https://api-m.sandbox.paypal.com"

_token_cache = {"token": None, "exp": 0}
_demo_seq = itertools.count(1000)

MODE = "live" if (CLIENT_ID and CLIENT_SECRET) else "demo"


def _token():
    now = time.time()
    if _token_cache["token"] and _token_cache["exp"] > now + 30:
        return _token_cache["token"]
    r = requests.post(
        f"{BASE}/v1/oauth2/token",
        headers={
            "Authorization": "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode(),
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data="grant_type=client_credentials",
        timeout=20,
    )
    r.raise_for_status()
    body = r.json()
    _token_cache["token"] = body["access_token"]
    _token_cache["exp"] = now + int(body.get("expires_in", 3000))
    return _token_cache["token"]


def _headers():
    return {"Authorization": f"Bearer {_token()}", "Content-Type": "application/json"}


def create_order(amount, currency, description, return_url="", cancel_url=""):
    """Create a checkout order (payment link). The buyer returns to return_url after approving."""
    if MODE == "demo":
        oid = f"DEMO-ORDER-{int(time.time())}-{next(_demo_seq)}"
        sep = "&" if "?" in return_url else "?"
        return {"id": oid, "status": "CREATED",
                "approve_url": f"{return_url}{sep}token={oid}&demo=1" if return_url else "",
                "amount": amount, "currency": currency, "description": description}
    payload = {
        "intent": "CAPTURE",
        "purchase_units": [{"amount": {"currency_code": currency, "value": f"{amount:.2f}"},
                            "description": description[:127]}],
        "payment_source": {"paypal": {"experience_context": {
            "brand_name": "1voice", "landing_page": "LOGIN",
            "user_action": "PAY_NOW",
            "return_url": return_url or "https://example.com/return",
            "cancel_url": cancel_url or "https://example.com/cancel"}}},
    }
    r = requests.post(f"{BASE}/v2/checkout/orders", json=payload, headers=_headers(), timeout=20)
    r.raise_for_status()
    body = r.json()
    approve = next((l["href"] for l in body.get("links", []) if l.get("rel") in ("payer-action", "approve")), "")
    return {"id": body["id"], "status": body["status"], "approve_url": approve,
            "amount": amount, "currency": currency, "description": description}


def create_invoice(recipient_email, recipient_name, amount, currency, description):
    """Create and send an invoice. Returns payer link."""
    if MODE == "demo":
        iid = f"DEMO-INV-{next(_demo_seq)}"
        return {"invoice_id": iid, "invoice_number": iid[-6:], "status": "SENT",
                "payer_url": f"https://www.sandbox.paypal.com/invoice/p/#{iid}",
                "amount": amount, "currency": currency,
                "recipient": recipient_name or recipient_email}
    inv = {
        "detail": {"currency_code": currency, "note": description[:1000]},
        "invoicer": {"name": {"given_name": "1voice", "surname": "Demo"}},
        "primary_recipients": [{"billing_info": {
            "name": {"given_name": (recipient_name or "Customer").split()[0],
                     "surname": (recipient_name or "Customer").split()[-1]},
            "email_address": recipient_email or "customer@example.com"}}],
        "items": [{"name": description[:100] or "Services", "quantity": "1",
                   "unit_amount": {"currency_code": currency, "value": f"{amount:.2f}"}}],
    }
    r = requests.post(f"{BASE}/v2/invoicing/invoices", json=inv, headers=_headers(), timeout=20)
    r.raise_for_status()
    inv_id = r.json()["id"]
    s = requests.post(f"{BASE}/v2/invoicing/invoices/{inv_id}/send",
                      json={"send_to_recipient": True}, headers=_headers(), timeout=20)
    s.raise_for_status()
    payer_url = s.json().get("href", "")
    detail = requests.get(f"{BASE}/v2/invoicing/invoices/{inv_id}", headers=_headers(), timeout=20).json()
    return {"invoice_id": inv_id, "invoice_number": detail.get("detail", {}).get("invoice_number", ""),
            "status": "SENT", "payer_url": payer_url, "amount": amount, "currency": currency,
            "recipient": recipient_name or recipient_email}


def list_orders_summary():
    """Recent activity summary (demo-friendly)."""
    if MODE == "demo":
        return {"mode": "demo", "note": "Sandbox order search needs live credentials.",
                "recent": []}
    r = requests.get(f"{BASE}/v2/checkout/orders", headers=_headers(), timeout=20)
    if r.status_code != 200:
        return {"mode": "live", "note": "Order listing not available for this account.", "recent": []}
    return {"mode": "live", "recent": r.json()}


def get_order(order_id):
    """Fetch current order state."""
    if MODE == "demo":
        return {"id": order_id, "status": _demo_status.get(order_id, "CREATED")}
    r = requests.get(f"{BASE}/v2/checkout/orders/{order_id}", headers=_headers(), timeout=20)
    r.raise_for_status()
    return r.json()


def capture_order(order_id):
    """Capture an approved order. Returns status + fee breakdown when present."""
    if MODE == "demo":
        _demo_status[order_id] = "COMPLETED"
        return {"id": order_id, "status": "COMPLETED", "paypal_fee": 0.0,
                "net": None, "note": "demo capture - no real fee data"}
    r = requests.post(f"{BASE}/v2/checkout/orders/{order_id}/capture",
                      headers=_headers(), timeout=20)
    r.raise_for_status()
    body = r.json()
    fee, net = None, None
    try:
        cap = body["purchase_units"][0]["payments"]["captures"][0]
        br = cap.get("seller_receivable_breakdown", {})
        fee = float(br.get("paypal_fee", {}).get("value", 0))
        net = float(br.get("net_amount", {}).get("value", 0))
    except (KeyError, IndexError, ValueError):
        pass
    return {"id": body["id"], "status": body["status"], "paypal_fee": fee, "net": net}


_demo_status = {}
