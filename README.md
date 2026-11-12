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
- **Human-in-the-loop**: nothing financial happens without the seller's explicit confirm.

## How AI is used

Every command is parsed by **Google Gemini** (free tier) into a strict structured intent
(action, items, quantities, prices, costs, customer). English and Hinglish phrasing both work.
If no key is configured, a deterministic local parser takes over and the UI labels which
engine answered, so the AI contribution is always visible.

## PayPal integration

- **Orders API v2**: creates a real sandbox checkout order per sale, returning the approve link
  the buyer uses to pay.
- OAuth2 client-credentials flow against the **sandbox** environment - no real money moves.
- With no credentials set, the app runs in a clearly-labelled demo mode returning
  sandbox-shaped responses so the full flow is explorable.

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

Deployed on Render (free tier) with `gunicorn app:app`. Voice input needs a browser with the
Web Speech API (Chrome recommended).

## Tools used

- Python + Flask (backend, API, UI serving)
- PayPal Orders API v2 (sandbox)
- Google Gemini API (free tier) for intent parsing
- Web Speech API for voice input
- Vanilla HTML/JS/CSS frontend

## License

MIT - see [LICENSE](LICENSE).
