"""Parse seller commands (voice-transcribed or typed) into structured intents.

Primary: Google Gemini free tier (GEMINI_API_KEY), strict JSON out.
Fallback: deterministic parser. The UI labels which engine answered.
"""
import os, re, json, time, threading
import requests

GEMINI_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-3.1-flash-lite")

PROMPT = """You are the parser inside 1voice, a voice assistant for independent sellers.
Convert the seller's sentence (may be English or Hinglish) into ONE JSON object, no markdown:
  action: "sell" | "add_product" | "record_expense" | "earnings_query" | "spending_query" | "catalog_query" | "insights_query" | "customer_query" | "profit_query" | "confirm_draft" | "cancel_order" | "unknown"
  items: for sell: [{"name": string, "qty": number, "price": number|null}]
  name, price, cost, stock: for add_product (numbers or null)
  amount, note: for record_expense (number or null, string or null)
  order_ref: for confirm_draft/cancel_order, the order id mentioned (e.g. "o1") or null
  customer: string or null
  query: "today" | "total" | "last_order" | null (for earnings/spending questions)
Rules: selling/charging/billing -> sell. Adding stock/products ("I have 20 candles at $12, cost me $4")
-> add_product. "spent/paid X on Y" for shop costs -> record_expense. Questions about
earnings/profit/income -> earnings_query. Questions about spending/expenses -> spending_query. Questions about best sellers, top products,
low stock, restocking, pending/unpaid checkouts, or general business insights -> insights_query.
Questions about a specific customer's orders/payments, or customers in general -> customer_query
(set customer to the name, or null for all customers). Questions about which product is most
profitable or has the best margin -> profit_query.
Sentence: """

CUR = {"rs": "USD", "inr": "USD", "rupees": "USD", "rupee": "USD",
       "$": "USD", "usd": "USD", "dollars": "USD", "eur": "EUR", "gbp": "GBP"}
NUM = r"([\d,]+(?:\.\d{1,2})?)"


def _num(s):
    return float(s.replace(",", "")) if s else None


def _fallback(text):
    t = text.lower().strip()
    m = re.search(r"(?:confirm|authorize|go ahead|yes)(?:\s+order)?\s*(o\d+)?", t)
    if m and re.search(r"confirm|authorize|go ahead", t):
        return {"action": "confirm_draft", "order_ref": m.group(1)}
    m = re.search(r"cancel\s+(?:order\s*)?(o\d+)", t)
    if m:
        return {"action": "cancel_order", "order_ref": m.group(1)}
    m = re.search(r"(?:spent|paid)\s+(?:rs\.?|\$)?\s*" + NUM + r"\s*(?:rs\.?|inr|rupees?|dollars?|usd|eur|gbp)?\s*(?:on|for)\s+(.+)", t)
    if m:
        return {"action": "record_expense", "amount": _num(m.group(1)),
                "note": m.group(2).strip(), "currency": "USD"}
    if re.search(r"\b(earn|profit|income|made|kitna|kamai)\b", t):
        q = "today" if "today" in t or "aaj" in t else ("last_order" if "last" in t or "order" in t else "total")
        return {"action": "earnings_query", "query": q}
    if re.search(r"\b(spend|spent|expense|kharcha)\b", t) and "?" in t or re.search(r"\bhow much (did|have) (i|we) (spend|spent)\b", t):
        return {"action": "spending_query", "query": "total"}
    m = re.search(r"(?:add|have|stock)\s+" + NUM + r"\s+([a-z ]+?)\s+(?:at|@|for)\s+(?:rs\.?|\$)?" + NUM + r"(?:\s+(?:cost|costs?|costing)\s+(?:me\s+)?(?:rs\.?|\$)?" + NUM + ")?", t)
    if m:
        return {"action": "add_product", "name": m.group(2).strip(), "stock": int(_num(m.group(1))),
                "price": _num(m.group(3)), "cost": _num(m.group(4))}
    m = re.search(r"(?:sell|sold|sale|charge|bill)\s+" + NUM + r"?\s*([a-z ]+?)(?:\s+(?:to|for)\s+([a-z]+))?$", t)
    if m and m.group(2):
        qty = int(_num(m.group(1)) or 1)
        return {"action": "sell", "items": [{"name": m.group(2).strip(), "qty": qty, "price": None}],
                "customer": m.group(3)}
    m = re.search(r"(?:sell|sold)\s+([a-z ]+?)\s+(?:to|for)\s+([a-z]+)", t)
    if m:
        return {"action": "sell", "items": [{"name": m.group(1).strip(), "qty": 1, "price": None}],
                "customer": m.group(2)}
    m = re.search(r"what (?:did|has) (\w+) (?:buy|bought|order(?:ed)?)", t) or re.search(r"(\w+)(?:'s|s) orders", t)
    if m:
        return {"action": "customer_query", "customer": m.group(1)}
    if re.search(r"(most profitable|best margin|earns? (?:me )?(?:the )?most|highest margin|margin ranking)", t):
        return {"action": "profit_query"}
    if re.search(r"\bcustomers?\b", t) and re.search(r"(who|list|all|paid|pay)", t):
        return {"action": "customer_query", "customer": None}
    if re.search(r"(best|top|insight|restock|low on|low stock|pending|unpaid|awaiting|selling most|hasn.?t paid|didn.?t pay)", t):
        return {"action": "insights_query"}
    if re.search(r"\b(catalog|stock|inventory|products?)\b", t):
        return {"action": "catalog_query"}
    return {"action": "unknown"}


def _gemini(text):
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent?key={GEMINI_KEY}")
    body = {"contents": [{"parts": [{"text": PROMPT + json.dumps(text)}]}],
            "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
    r = requests.post(url, json=body, timeout=25)
    r.raise_for_status()
    parts = r.json()["candidates"][0]["content"]["parts"]
    txt = next((p["text"] for p in parts if p.get("text")), None)
    if txt is None:
        raise ValueError("no text part in Gemini response")
    data = json.loads(txt)
    data.setdefault("action", "unknown")
    return data


DAILY_CAP = int(os.environ.get("GEMINI_DAILY_CAP", "300"))  # stay well inside the free tier
_day = {"d": None, "n": 0}
_lock = threading.Lock()


def _budget_ok():
    today = time.strftime("%Y-%m-%d", time.gmtime())
    with _lock:
        if _day["d"] != today:
            _day["d"], _day["n"] = today, 0
        if _day["n"] >= DAILY_CAP:
            return False
        _day["n"] += 1
        return True


def parse(text):
    if GEMINI_KEY and _budget_ok():
        try:
            return _gemini(text), "gemini"
        except Exception:
            pass
    return _fallback(text), "fallback"
