import os, tempfile
os.environ["ONEVOICE_DATA_DIR"] = tempfile.mkdtemp()
os.environ.pop("DATABASE_URL", None)
os.environ.pop("GEMINI_API_KEY", None)
os.environ.pop("PAYPAL_CLIENT_ID", None)
import pytest
import app as appmod, store


@pytest.fixture()
def c():
    appmod.app.config["TESTING"] = True
    with appmod.app.test_client() as cl:
        yield cl


def cmd(c, text, confirmed=False):
    return c.post("/api/command", json={"text": text, "confirmed": confirmed}).get_json()


def test_new_visitor_gets_private_seeded_shop(c):
    s = c.get("/api/state").get_json()
    assert len(s["products"]) == 4 and s["summary"]["paid_orders"] == 4
    other = appmod.app.test_client()
    cmd(c, "add 5 lamps at $30, cost me $10")
    assert any(p["name"] == "lamps" for p in c.get("/api/state").get_json()["products"])
    assert not any(p["name"] == "lamps" for p in other.get("/api/state").get_json()["products"])


def test_sell_requires_confirm_and_stays_pending_until_paid(c):
    before = c.get("/api/state").get_json()
    stock = next(p["stock"] for p in before["products"] if p["name"] == "candles")
    r = cmd(c, "sell 2 candles to Alex")
    assert r["needs_confirm"] and "Draft order" in r["message"]
    assert len(c.get("/api/state").get_json()["orders"]) == len(before["orders"])  # nothing created yet
    r = cmd(c, "confirm", confirmed=True)
    assert r["order_ref"]
    s = c.get("/api/state").get_json()
    o = next(x for x in s["orders"] if x["id"] == r["order_ref"])
    assert o["status"] == "pending" and s["summary"]["revenue"] == before["summary"]["revenue"]
    assert next(p["stock"] for p in s["products"] if p["name"] == "candles") == stock - 2
    v = c.post("/api/orders/verify", json={"order_id": o["id"]}).get_json()
    assert v["outcome"] == "paid"
    assert c.get("/api/state").get_json()["summary"]["revenue"] == before["summary"]["revenue"] + 24


def test_confirm_ignores_client_supplied_orders(c):
    r = c.post("/api/command", json={"text": "x", "confirmed": True,
               "override": {"intent": {"action": "sell", "items": [{"name": "candles", "qty": 1, "price": 0.01}]}}}).get_json()
    assert "no draft" in r["message"].lower()


def test_cancel_releases_stock(c):
    s0 = c.get("/api/state").get_json()
    cmd(c, "sell 3 handmade soaps to Riya"); r = cmd(c, "confirm", True)
    c.post("/api/orders/cancel", json={"order_id": r["order_ref"]})
    s1 = c.get("/api/state").get_json()
    assert next(p["stock"] for p in s1["products"] if p["name"] == "handmade soaps") == \
           next(p["stock"] for p in s0["products"] if p["name"] == "handmade soaps")
    assert s1["summary"]["revenue"] == s0["summary"]["revenue"]


def test_paypal_return_captures_and_redirects(c):
    cmd(c, "sell 1 candles to Meera"); r = cmd(c, "confirm", True)
    o = next(x for x in c.get("/api/state").get_json()["orders"] if x["id"] == r["order_ref"])
    link = o["payer_url"].split("://", 1)[1].split("/", 1)[1]
    resp = c.get("/" + link)
    assert resp.status_code == 302 and "pp=paid" in resp.headers["Location"]
    again = c.get("/" + link)
    assert "pp=paid" in again.headers["Location"]  # idempotent, no double count
    s = c.get("/api/state").get_json()
    assert sum(1 for x in s["orders"] if x["id"] == o["id"] and x["status"] == "paid") == 1


def test_stock_and_validation(c):
    assert "Only" in cmd(c, "sell 500 candles to Alex")["message"]
    assert c.post("/api/products", json={"name": "x", "price": -1}).status_code == 400
    assert c.post("/api/expenses", json={"amount": 0, "note": "n"}).status_code == 400
    assert c.post("/api/products", json={"name": "mugs", "price": 9, "stock": 4}).status_code == 200


def test_product_crud_and_expense_delete(c):
    pid = c.post("/api/products", json={"name": "mugs", "price": 9, "cost": 3, "stock": 4}).get_json()["product"]["id"]
    assert c.patch(f"/api/products/{pid}", json={"price": 11}).get_json()["product"]["price"] == 11
    assert c.patch(f"/api/products/{pid}", json={"price": "abc"}).status_code == 400
    assert c.delete(f"/api/products/{pid}").get_json()["deleted"]
    e = c.post("/api/expenses", json={"amount": 5, "note": "tape"}).get_json()["expense"]
    assert c.delete(f"/api/expenses/{e['id']}").get_json()["deleted"]


def test_csv_safe_and_reset(c):
    c.post("/api/expenses", json={"amount": 5, "note": "=HYPERLINK(\"x\")"})
    csv = c.get("/api/export.csv").get_data(as_text=True)
    assert "'=HYPERLINK" in csv and "sandbox" in csv
    c.post("/api/reset")
    assert len(c.get("/api/state").get_json()["expenses"]) == 2


def test_queries(c):
    assert "Top seller" in cmd(c, "what's selling best?")["message"]
    assert "Alex" in cmd(c, "who are my customers?")["message"]
    assert "Best margin" in cmd(c, "which product earns me the most?")["message"]
    assert "Paid so far" in cmd(c, "what did I earn today")["message"]


def test_healthz(c):
    assert c.get("/healthz").get_json()["ok"]


def test_cancelled_only_customer_not_listed(c):
    cmd(c, "sell 1 candles to Zed"); r = cmd(c, "confirm", True)
    c.post("/api/orders/cancel", json={"order_id": r["order_ref"]})
    assert "Zed" not in cmd(c, "who are my customers?")["message"]


def test_gemini_daily_cap_falls_back(monkeypatch):
    import ai_parser
    monkeypatch.setattr(ai_parser, "GEMINI_KEY", "k")
    monkeypatch.setattr(ai_parser, "DAILY_CAP", 0)
    ai_parser._day.update({"d": None, "n": 0})
    intent, engine = ai_parser.parse("what did I earn today")
    assert engine == "fallback"
