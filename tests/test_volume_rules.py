"""Volume rules (11.12.2026): no entries or adds while an hour's boost side settles, the daily cost limit,
the exit after an hour at a small minus. Run: python -m tests.test_volume_rules"""
import asyncio
import datetime as dt
import tempfile
from pathlib import Path

from app.autotrader import AutoTrader, cfg
from app.feeds import Book
from app.settings import CONFIG
from app.store import Store

CONFIG["boost_hourly_from"] = "2026-12-11T00:00:00Z"
CONFIG["display_tz"] = "Europe/Rome"
CONFIG["auto"].update({"entries_paused_until": "", "chunk_usd": 2000, "max_usd": 6000, "normal_chunk_usd": 0,
                       "dry_rh_latency_sec": 0, "dry_core_latency_sec": 0, "exit_hold_sec": 0, "stop_hold_sec": 0,
                       "jolt_bps": 0, "min_hold_min": 0, "min_odds": 0, "exit_cushion_per_1k": 0,
                       "min_expected_bps_by_symbol": {}, "reserve_symbols": [], "exclude_symbols": [],
                       "hour_settle_min": 15, "day_loss_limit_usd": 25})
UTC = dt.timezone.utc
T = dt.datetime(2026, 12, 11, 10, 5, tzinfo=UTC).timestamp()      # 10:05 UTC: the hourly boost is on


class Inst:
    def __init__(self, bid, ask):
        self.books = {"CRWV": Book()}
        self.books["CRWV"].apply({"bids": [{"price": str(bid), "size": "1000"}],
                                  "asks": [{"price": str(ask), "size": "1000"}]}, True)

    taker_fee = lambda self, sym: 0.0
    mid = lambda self, sym: sum(self.books[sym].best()) / 2
    funding_pct_hour = lambda self, sym: 0.0
    fill = lambda self, sym, side, qty: self.books[sym].walk(side, qty)


class Boosts:
    premium = {}
    this_week = lambda self: ["CRWV"]


sent = []


class Bot:
    async def send(self, text, **_):
        sent.append(text)


row = {"sym": "CRWV", "boosted": True, "direction": "long_rh", "pct": 0.95, "expected_bps": 1.5, "expected_usd": 0.3,
       "entry_bps": 0.0, "spread_bps": -10.0, "now_rt_bps": -4.0, "depth_usd": 1e6, "max_usd": 1e6}


def make(store=None):
    store = store or Store(Path(tempfile.mkdtemp()) / "v.db")
    store.db.execute("""CREATE TABLE IF NOT EXISTS cycles (
        id INTEGER PRIMARY KEY AUTOINCREMENT, sym TEXT, direction TEXT, opened INTEGER, closed INTEGER,
        volume_usd REAL, pnl_usd REAL, fees_usd REAL, max_notional REAL, entry_spread_bps REAL,
        exit_spread_bps REAL, fills INTEGER)""")   # the journal's table: the day's costs come from it
    a = AutoTrader(Inst(99.98, 100.0), Inst(100.0, 100.02), store, Bot(), Boosts(), lambda size, w: [dict(row)],
                   lambda: [])
    a.set_mode("dry")
    return a, store


def cycle(store, closed: float, pnl: float) -> None:
    store.db.execute("INSERT INTO cycles (sym, direction, opened, closed, volume_usd, pnl_usd) VALUES (?, ?, ?, ?, ?, ?)",
                     ("CRWV", "long_rh", int((closed - 3600) * 1000), int(closed * 1000), 4000, pnl))
    store.db.commit()


# 1. the first minutes of an hour: the funding rates, so the boosted side, still move
assert AutoTrader.settling(T, cfg())                                  # 10:05
assert AutoTrader.settling(T + 600, cfg()) == ""                      # 10:15
assert AutoTrader.settling(T - 11 * 3600, cfg()) == ""                # 10.12 23:05: weekly side, nothing to settle
assert AutoTrader.settling(T, cfg() | {"hour_settle_min": 0}) == ""   # off


async def settle():
    a, _ = make()
    await a.tick(T); await a.tick(T + 3)
    assert not a.positions and "хв години" in next(w["why"] for w in a.watch if w["sym"] == "CRWV"), a.watch[:1]
    await a.tick(T + 600); await a.tick(T + 603)                      # 10:15: in
    assert len(a.positions["CRWV"]["chunks"]) == 1, a.positions
    await a.tick(T + 3600); await a.tick(T + 3603)                    # 11:05: no adds either
    assert len(a.positions["CRWV"]["chunks"]) == 1
    assert "без доборів" in next(w["why"] for w in a.watch if w["sym"] == "CRWV")
    await a.tick(T + 4200); await a.tick(T + 4203)                    # 11:15: adds again
    assert len(a.positions["CRWV"]["chunks"]) == 2, a.positions


async def day_limit():
    t = dt.datetime(2026, 12, 11, 10, 20, tzinfo=UTC).timestamp()     # 11:20 in Rome
    a, store = make()
    cycle(store, t - 86400, -50.0)                                    # yesterday: not today's costs
    cycle(store, t - 4000, -20.0)
    cycle(store, t - 3000, -6.0)                                      # today: $26 ≥ $25
    n = len(sent)
    await a.tick(t); await a.tick(t + 3)
    assert not a.positions and "денний ліміт витрат $25" in a.blocked, a.blocked
    stop = [m for m in sent[n:] if m.startswith("⛔")]
    assert len(stop) == 1 and "сьогодні $26.00" in stop[0], sent[n:]
    await a.tick(t + 40); await a.tick(t + 43)
    assert not a.positions and len([m for m in sent[n:] if m.startswith("⛔")]) == 1    # told once a day
    # a later win brings the day to -$23: still closed until midnight, also after a restart
    cycle(store, t + 50, 3.0)
    await a.tick(t + 100)
    assert abs(a.day_spent(t + 100) - 23.0) < 1e-9 and "денний ліміт" in a.blocked and not a.positions
    b, _ = make(store)
    await b._day_limit(t + 100, cfg())
    assert "денний ліміт" in b.blocked and len([m for m in sent[n:] if m.startswith("⛔")]) == 1
    # a higher limit reopens entries the same day
    CONFIG["auto"]["day_loss_limit_usd"] = 30
    await a.tick(t + 200); await a.tick(t + 203)
    assert "CRWV" in a.positions and "денний ліміт" not in a.blocked
    assert any(m.startswith("▶️") and "тепер $30" in m for m in sent[n:]), sent[n:]
    # next day: a fresh limit
    CONFIG["auto"]["day_loss_limit_usd"] = 25
    b.blocked = ""
    await b._day_limit(t + 300, cfg())
    assert "денний ліміт" in b.blocked                                # $26 at the peak ≥ $25 again
    b.blocked = ""
    await b._day_limit(t + 86400, cfg())
    assert b.blocked == "" and any("Новий день" in m for m in sent[n:]), sent[n:]
    # 0 = off
    a2, store2 = make()
    cycle(store2, t - 60, -100.0)
    a2.blocked = ""
    await a2._day_limit(t, cfg() | {"day_loss_limit_usd": 0})
    assert a2.blocked == ""


asyncio.run(settle())
asyncio.run(day_limit())

# 2. past an hour in the position the cycle may close at a small minus (-$0.20 per $1k of leg)
s = {"exit_min_usd": 0.0, "profit_bps": 0.0, "min_hold_min": 60, "early_exit_usd": 0.5,
     "stale_hours": 1, "stale_loss_per_1k": 0.2}
assert AutoTrader._target_usd(2000, s, held_sec=30 * 60) == 0.5                   # quick exits not earned: +$0.50
assert AutoTrader._target_usd(2000, s, held_sec=30 * 60, quick_ok=True) == 0.0    # the average hold is fine: a plus
assert abs(AutoTrader._target_usd(2000, s, held_sec=61 * 60) + 0.4) < 1e-9        # 61 min: down to -$0.40 on $2k

# 3. the Premium share (points only come from Premium makers) is tracked for the bot's crypto markets too
from app.boosts import Boosts as RealBoosts  # noqa: E402
CONFIG["auto"]["extra_symbols"] = ["AAPL", "BTC", "ETH"]
bo = RealBoosts(None, ["AAPL", "BTC", "ETH", "SOL", "XAU"], None)
assert bo.symbols == ["AAPL", "XAU"] and bo.premium_symbols() == ["AAPL", "XAU", "BTC", "ETH"], bo.premium_symbols()

# 4. equal funding rates: the dashboard says why there is no entry
a, _ = make()
flat = dict(row, boosted=False, any_side=False)
assert "однакові" in a._watch_row("CRWV", flat, set(), T + 1000, cfg())["why"]
print("ok")
