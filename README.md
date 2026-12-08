# Lighter RH ↔ Core hedge

Python bot that scans spreads between Lighter **Robinhood (RH)** markets and **Core** markets, can open and close a hedged pair, and watches liquidation, funding, boosts and points. Lighter pays extra points for a hedge. Local FastAPI dashboard plus optional Telegram alerts.

This is **not** a hosted service. You run it with **your** Lighter API keys. Keep auto-trade in dry mode until you trust the setup. Do not put a wallet key that can withdraw into `.env` — only Lighter API keys.

## Run

```bash
cp .env.example .env
cp config.example.json config.json   # optional; the app falls back to the example
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
python -m app.main
```

Dashboard: `http://127.0.0.1:8810`

Helpers that write keys into `.env` (typed locally, never logged):

- `python -m tools.core_key` — Core API key
- `python -m tools.rh_token` — RH read-only token (points only)

## Safety

- Start with auto-hedge off / dry.
- `.env` is gitignored. Empty names in `.env.example` are placeholders.
- Tune size and bands in `config.json`; treat that as risk, not as advice.

## Tests

```bash
python -m pytest tests
```
