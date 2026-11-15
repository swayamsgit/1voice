# 1voice

A voice-first AI assistant for independent sellers, built for the **PayPal AI Hackathon**
(paypalaihackathon.devpost.com).

Talk to your shop instead of juggling a billing app, a spreadsheet and a payment dashboard.
Say "sell two candles to Alex" - 1voice understands, drafts the order, waits for your
confirmation, creates the PayPal checkout link, records the sale, and can tell you what you
actually earned on that order.

## What it does

- **Voice-first selling**: browser speech recognition turns speech into commands; text works too.
- **End-to-end transaction flow**: catalog -> draft order -> explicit confirm -> PayPal sandbox
  checkout link -> recorded sale -> stock decrements automatically.
- **Real insights**: revenue, spending, and per-order earnings. Profit is only computed when
  product costs are recorded; missing costs are shown as unknown, never invented.
- **Expense tracking**: "spent $15 on packaging" lands in the ledger and hits the profit line.
- **Insights on demand**: "what's selling best?" answers with the top seller, low-stock items and
  pending payments, straight from the ledger.
- **Customer summaries**: "who are my customers?" reports per-customer paid totals and unpaid
  checkouts. Unpaid checkouts are pending, never counted as sales; orders recorded before the
  customer field existed are shown as unknown, never inferred.
- **Margin comparison**: "which product earns me the most?" ranks products by margin per unit,
  before PayPal fees and other expenses; products with unknown costs are excluded.
- **CSV export**: the full ledger (orders, fees, net proceeds, expenses) downloads as a
  formula-injection-safe CSV, labelled as PayPal sandbox data.
- **Human-in-the-loop**: nothing financial happens without the seller's explicit confirm. The
  confirm button acts on the server-side draft only, never on client-supplied order data.
- **Automatic payment verification**: after the buyer approves on PayPal they return to
  `/paypal/return`, the order is checked, captured and recorded as a paid sale (idempotent, so a
  refresh never double counts). A manual Verify button remains for abandoned tabs.
- **Catalog and ledger management**: edit products inline, add or remove items, delete expenses,
  cancel pending checkouts (reserved stock is released), reset the demo shop.
- **Private demo shops**: every visitor gets their own cookie-scoped sample shop, so the public
  demo never mixes data between people. Idle shops are cleared after 14 days.
- **Last-7-days revenue chart** and low-stock highlighting on the dashboard.

## How AI is used

With a Gemini key configured (`GEMINI_API_KEY`), every command is parsed by **Google Gemini** (free tier) into a strict structured intent
(action, items, quantities, prices, costs, customer). English and Hinglish phrasing both work.
If no key is configured, a deterministic local parser takes over and the UI labels which
engine answered, so the AI contribution is always visible.

## PayPal integration

- **Orders API v2**: creates a real sandbox checkout order per sale, returning the approve link
  the buyer uses to pay.
- OAuth2 client-credentials flow against the **sandbox** environment - no real money moves.
- With no credentials set, the app runs in a clearly-labelled demo mode returning
  sandbox-shaped responses so the full flow is explorable.

## Tests

```bash
pip install -r requirements.txt pytest
pytest -q tests
```

## Run it

```bash
pip install -r requirements.txt
# optional, for live sandbox calls:
export PAYPAL_CLIENT_ID=...       # developer.paypal.com (free sandbox app)
export PAYPAL_CLIENT_SECRET=...
# optional, for Gemini parsing:
export GEMINI_API_KEY=...         # free key from aistudio.google.com
python app.py                     # serves UI + API on http://localhost:8091 (PORT to override)
```

Deployed on Render (free tier) with `gunicorn app:app` (see `render.yaml`). Optional `PUBLIC_BASE_URL` forces the
return URL PayPal sends buyers back to; otherwise it is taken from the request. Voice input needs a browser with the
Web Speech API (Chrome recommended).

## Tools used

- Python + Flask (backend, API, UI serving)
- PayPal Orders API v2 (sandbox)
- Google Gemini API (free tier) for intent parsing
- AG Grid Community (order and expense ledgers)
- PostgreSQL (ledger persistence across restarts)
- Web Speech API for voice input
- Vanilla HTML/JS/CSS frontend

Deployed on Render (free tier).

## License

MIT - see [LICENSE](LICENSE).
