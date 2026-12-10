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

## Hedge boost side (hourly since 11 Dec 2026)

From 2026-12-11 00:00 UTC Lighter sets the 2.5x side [per market and per hour](https://docs.lighter.xyz/programs/lighter-on-robinhood-chain-points): the direction that closes the RH/Core funding gap at the end of the hour. The bot follows the running rates and shorts the venue with the higher one. The rate can still change before the hour ends, so the side is an estimate.

Already have your own `config.json`? Copy these from `config.example.json`, or the bot keeps the old weekly side and the fixed entry size:

- `boost_hourly_from` — when the hourly rule starts
- `boost_equal_any` — rates are equal, so the boosted side is unknown: `true` trades the cheaper side, `false` skips the market
- `auto.regime_start` — spread history before this moment is not used for the odds
- `auto.book_sizing` — enter with as much as the book takes within the bot's price filters, up to `max_order_usd`; remove it for fixed chunks

## Safety

- Start with auto-hedge off / dry.
- `airdrop.mode` is `dry`. Set to `live`, it sells LIT that lands on your Core spot account by itself.
- `.env` is gitignored. Empty names in `.env.example` are placeholders.
- Tune size and bands in `config.json`; treat that as risk, not as advice.

## Tests

```bash
python -m pytest tests
```
