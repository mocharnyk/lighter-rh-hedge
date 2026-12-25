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
- `boost_equal_any` — what to do when the two rates are equal: there is no 2.5x boost that hour. `true` (the example) trades the cheaper side under a stricter threshold, `false` skips the market
- `auto.regime_start` — spread history before this moment is not used for the odds
- `auto.book_sizing` — enter with as much as the book takes within the bot's price filters, up to `max_order_usd`; remove it for fixed chunks

## More boosted volume (11 Dec 2026)

The example config turns the money over faster. Already have your own `config.json`? Copy these from `config.example.json`:

- `auto.hour_settle_min` — no entries or adds in the first minutes of every hour, while the hour's rates still move
- `auto.day_loss_limit_usd` — once the day's closed cycles (from midnight in `display_tz`) cost this much, no new entries until midnight; open positions are managed as usual. `0` turns it off
- `auto.early_exit_usd` — in the first `min_hold_min` minutes a cycle closes at this plus or more
- `auto.stale_hours`, `auto.stale_loss_per_1k` — after this many hours a cycle may close at a small minus (per $1k of leg) to free the money
- `auto.min_expected_bps`, `auto.min_expected_bps_by_symbol` — the entry threshold. Lower means more entries and a higher cost per point; AAPL and SPY stay stricter because in our data they earned about half the points per $ of volume
- `auto.rules_version` — bump it after a rule change: the bot starts a fresh paper record

The bot now also tracks the Premium maker share of every market in `auto.extra_symbols` (crypto included), so `auto.min_premium_pct` applies there too.

## Points forecast, streak and equal-funding hours (25 Dec 2026)

Lighter [stopped live points](https://docs.lighter.xyz/programs/lighter-on-robinhood-chain-points) on 25 Dec 2026 and added a streak boost: every Friday–Thursday week with enough volume in a row raises the multiplier on the next week's points, up to 1.8x on a Standard account. The old forecast was built on live points, so update if you run an older version.

- **Forecast** — RH volume × points per $ over your last drops × streak boost, on the dashboard and in `/summary`. Settings are in the `points` block: `per_1k_low` / `per_1k_high` are only used until your first drop, `rate_weeks` is how many drops to learn from. `streak_start` is our assumption: the docs do not give the launch date.
- **Streak warning** — one Telegram message per points week when `streak_warn_hours` or less are left and RH volume is under `streak_warn_margin` times what the streak needs.
- **Equal-funding hours** — with `boost_equal_any: true` the bot also enters when the RH and Core rates are equal, but only at `auto.min_expected_bps_equal` or better. These hours earn regular points without the 2.5x: more volume, fewer points per $.
- **RH leg first** — `auto.parallel_core: false` sends the Core order only after RH fills, so a missed RH order costs nothing.
- **Liquidation room** — no new entries while an account is closer than `auto.acct_block_pct` % to liquidation. Keep it above the forced-close level.
- **Fee alert** — a Telegram message when an account starts, changes or stops paying a taker fee. Opening perps in the Robinhood Wallet app [switches the account to 0.05% per fill](https://docs.lighter.xyz/trading/trading-fees), API orders included.
- `auto.stale_hours`, `auto.stale_loss_per_1k`, `auto.hour_settle_min` and `auto.day_loss_limit_usd` have new example values: wait longer for a plus, accept a smaller minus, enter later in the hour, stop at $10 a day.

Already have your own `config.json`? Copy the `points` block, `boost_equal_any` and the `auto` keys above from `config.example.json`.

## Safety

- Start with auto-hedge off / dry.
- `airdrop.mode` is `dry`. Set to `live`, it sells LIT that lands on your Core spot account by itself.
- `.env` is gitignored. Empty names in `.env.example` are placeholders.
- Tune size and bands in `config.json`; treat that as risk, not as advice.

## Tests

```bash
python -m pytest tests
```
