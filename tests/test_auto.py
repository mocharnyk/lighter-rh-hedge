"""Offline checks for the dry-run auto trader. Run: python -m tests.test_auto"""
import asyncio
import time
import tempfile
from pathlib import Path

from app.autotrader import AutoTrader, cfg, leg_cash
from app.guard import LiqGuard
from app.rh_orders import RhOrders
from app.feeds import Book
from app.settings import CONFIG
from app.store import Store

CONFIG["auto"].update({"entries_paused_until": "", "chunk_usd": 2000, "max_usd": 6000, "profit_bps": 0.25, "live_tight_open_bps": 0.5, "normal_chunk_usd": 0,   # the sizes/target these checks were written for
                       "dry_rh_latency_sec": 0, "dry_core_latency_sec": 0,    # instant fills first; delays tested below
                       "exit_hold_sec": 0, "stop_hold_sec": 0, "jolt_bps": 0,   # exit holds and jolts: tested below
                       "min_hold_min": 0, "exit_cushion_per_1k": 0,
                       "min_expected_bps_by_symbol": {}, "stale_hours": 6, "reserve_symbols": [],
                       "hour_settle_min": 0, "day_loss_limit_usd": 0})   # tested in test_volume_rules


class Inst:
    def __init__(self, bid, ask):
        self.books = {"CRWV": Book()}
        self.set(bid, ask)

    def set(self, bid, ask):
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


rh, core = Inst(99.98, 100.0), Inst(100.0, 100.02)
store = Store(Path(tempfile.mkdtemp()) / "a.db")
row = {"sym": "CRWV", "boosted": True, "direction": "long_rh", "pct": 0.95, "expected_bps": 1.5, "expected_usd": 0.3,
       "entry_bps": 0.0, "spread_bps": -10.0, "now_rt_bps": -4.0, "depth_usd": 1e6,
       "max_usd": 1e6}   # the books take any size here; the book cap is checked in book_cap()
rows = [row]
real = []
a = AutoTrader(rh, core, store, Bot(), Boosts(), lambda size, w: rows, lambda: real)
ODDS = {"p": 0.9}


async def fake_odds(r, c, now):
    return ODDS["p"]
a.odds = fake_odds


async def strict():
    """Each strict filter alone blocks the entry."""
    for key, bad in (("pct", 0.8), ("now_rt_bps", -9.0), ("expected_bps", 0.5)):
        keep = row[key]; row[key] = bad
        await a.tick(1); await a.tick(2)
        assert not a.positions, key
        row[key] = keep
    ODDS["p"] = 0.6
    await a.tick(1); await a.tick(2)
    assert not a.positions
    ODDS["p"] = 0.9
    a.in_zone.clear()
asyncio.run(strict())

# long RH: buy RH ask 100, sell Core bid 100 → 0 cash for the entry
cash, p_rh, p_co = leg_cash(rh, core, "CRWV", "long_rh", 20, opening=True)
assert abs(cash) < 1e-9 and p_rh == 100.0 and p_co == 100.0, (cash, p_rh, p_co)


async def main():
    t = 1_000_000.0
    await a.tick(t)                       # first check in the zone: wait
    assert not a.positions
    await a.tick(t + 3)                   # confirmed → virtual entry, $2k
    assert "CRWV" in a.positions and len(a.positions["CRWV"]["chunks"]) == 1, a.positions
    assert "Зайшов $2,000 CRWV" in sent[-1] and "сухий режим" in sent[-1], sent[-1]
    await a.tick(t + 6); await a.tick(t + 9)   # too soon for the next chunk
    assert len(a.positions["CRWV"]["chunks"]) == 1
    await a.tick(t + 70); await a.tick(t + 73)
    assert len(a.positions["CRWV"]["chunks"]) == 2

    # a tiny plus (+$0.10 on $4k) is below the target (1 bps = $0.40): keep holding
    row["pct"] = 0.5
    rh.set(100.0225, 100.03)
    await a.tick(t + 76); await a.tick(t + 78)
    assert "CRWV" in a.positions
    # the spread moves for us: RH up 0.3 → selling RH 100.2, buying Core 100.1 → cycle in plus
    rh.set(100.2, 100.3)
    await a.tick(t + 80)
    assert "CRWV" in a.positions          # exit needs two checks too
    await a.tick(t + 83)
    assert not a.positions and "Закрив CRWV $4,000" in sent[-1] and "сухий режим" in sent[-1], sent[-1]
    cyc = a.cycles()[0]
    assert cyc["reason"] == "коло в плюс" and cyc["max_usd"] == 4000 and cyc["pnl_usd"] > 0, cyc
    s = a.stats()
    assert s["cycles"] == 1 and s["wins"] == 1 and s["volume_usd"] == 16000

    # re-entry waits the cooldown; a market with a real (manual) position is left alone
    rh.set(99.98, 100.0); row["pct"] = 0.9
    await a.tick(t + 90); await a.tick(t + 93)
    assert not a.positions
    real.append({"sym": "CRWV", "rh": {"value": 1}})
    await a.tick(t + 1000); await a.tick(t + 1003)
    assert not a.positions
    real.clear()
    await a.tick(t + 1006); await a.tick(t + 1009)
    assert a.positions

    # stop: the spread runs against us
    rh.set(99.5, 99.6)
    await a.tick(t + 1012); await a.tick(t + 1015)
    assert not a.positions and "стоп" in sent[-1], sent[-1]

    # off: nothing happens; live is refused until it is built
    assert "Не можу" in a.set_mode("live") and a.mode == "dry"   # no RH key in tests
    a.set_mode("off")
    rh.set(99.98, 100.0)
    await a.tick(t + 5000); await a.tick(t + 5003)
    assert not a.positions
    a.set_mode("dry")
    assert "АВТО-ТРЕЙДЕР" in a.status_text()
    # positions survive a restart
    await a.tick(t + 5006); await a.tick(t + 5009)
    b = AutoTrader(rh, core, store, Bot(), Boosts(), lambda size, w: rows, lambda: real)
    assert "CRWV" in b.positions

    # liquidation guard: at 5x a leg is liquidated after ~17%; RH −8% leaves < 10% → close, even at a loss
    CONFIG["auto"]["stop_usd"] = 1000   # so the stop does not fire first
    p0 = a.positions["CRWV"]
    assert a.liq_distance(p0) > 15
    rh.set(91.98, 92.0)
    await a.tick(t + 5012); await a.tick(t + 5015)
    assert not a.positions and "ліквідації" in sent[-1], sent[-1]
    CONFIG["auto"]["stop_usd"] = 5
    rh.set(99.98, 100.0)

    # margin budget: $1.5k accounts with $700 already used by manual trades → no room for a $2k chunk at 5x
    accounts = [{"label": "RH", "total": 1500, "margin_used_pct": 46.7}, {"label": "Core", "total": 1500, "margin_used_pct": 10}]
    c = AutoTrader(rh, core, store, Bot(), Boosts(), lambda size, w: rows, lambda: real, lambda: accounts)
    c.odds = fake_odds
    c.closed_at.clear()
    await c.tick(t + 9000); await c.tick(t + 9003)
    assert not c.positions and "мало маржі на RH" in c.blocked, c.blocked
    accounts[0]["margin_used_pct"] = 10            # manual position closed → room again ($150 + $400 ≤ 60%)
    await c.tick(t + 9006); await c.tick(t + 9009)
    assert c.positions and not c.blocked

    # a manual position near liquidation pauses new entries
    real.append({"sym": "AAPL", "rh": {"value": 1}, "liq_dist_rh_pct": 8, "liq_dist_core_pct": 40})
    await c.tick(t + 9100)
    assert "AAPL 8%" in c.blocked
    real.clear()
    await latency()
    await book_cap()
    await steady()
    await manual()
    await cushion()
    await live()
    print("ok")


async def cushion():
    """Far above the target the 10 s hold is skipped: a short spike is taken at once."""
    CONFIG["auto"].update({"exit_hold_sec": 10, "stop_hold_sec": 0, "jolt_bps": 0, "exit_cushion_per_1k": 0.10})
    st = Store(Path(tempfile.mkdtemp()) / "k.db")
    rh.set(99.98, 100.0); core.set(100.0, 100.02)
    row["pct"] = 0.9
    d = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: [])
    d.odds = fake_odds
    t = 5_000_000.0
    for k in range(25):
        await d.tick(t + 3 * k)
    assert "CRWV" in d.positions
    row["pct"] = 0.5
    rh.set(100.04, 100.05)                          # +2 bps on $2k ≈ +$0.4 over a ~$0.05 target, cushion $0.2
    await d.tick(t + 100)
    assert "CRWV" not in d.positions, d.exit_since  # out on the first check, no 10 s wait
    rh.set(99.98, 100.0)
    CONFIG["auto"].update({"exit_hold_sec": 0, "exit_cushion_per_1k": 0})
    row["pct"] = 0.9


async def manual():
    """The dashboard closes one position; a second click (or the tick) can't send a second close."""
    CONFIG["auto"].update({"exit_hold_sec": 0, "stop_hold_sec": 0, "jolt_bps": 0})
    st = Store(Path(tempfile.mkdtemp()) / "m.db")
    rh.set(99.98, 100.0); core.set(100.0, 100.02)
    row["pct"] = 0.9
    d = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: [])
    d.odds = fake_odds
    t = 4_000_000.0
    for k in range(25):
        await d.tick(t + 3 * k)
    assert "CRWV" in d.positions
    assert await d.close_one("NOPE") == "у бота немає такої позиції"
    got = await asyncio.gather(d.close_one("CRWV"), d.close_one("CRWV"))
    assert got.count(None) == 1, got
    await d.tick(t + 100)
    assert "CRWV" not in d.positions
    cyc = st.db.execute("SELECT reason FROM auto_cycles").fetchone()
    assert cyc[0] == "вручну з дашборду", cyc


async def book_cap():
    """The bot never holds more than the books take within the cycle cost cap (the scanner's "до $X")."""
    st = Store(Path(tempfile.mkdtemp()) / "b.db")
    rh.set(99.98, 100.0); core.set(100.0, 100.02)
    d = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: [])
    d.odds = fake_odds
    t = 2_500_000.0
    row["max_usd"] = 1500                          # less than one $2k chunk: no entry at all
    await d.tick(t); await d.tick(t + 3)
    assert not d.positions and not d.pending
    w = d.snapshot()["watch"][0]                   # the dashboard says why
    assert w["sym"] == "CRWV" and w["state"] == "wait" and "стакан тримає лише $1,500" in w["why"], w
    row["max_usd"] = 3000                         # room for one chunk, not two
    await d.tick(t + 6); await d.tick(t + 9)
    assert len(d.positions["CRWV"]["chunks"]) == 1
    await d.tick(t + 80); await d.tick(t + 83)
    assert len(d.positions["CRWV"]["chunks"]) == 1
    row["max_usd"] = None                          # not in the scanner row: measured on the books
    assert d.book_room(row | {"adv_bps": 0}) == 0  # 4 bps to cross both books > the 1 bps cap
    row["max_usd"] = 1e6


async def steady():
    """A plus or a stop must hold before the bot acts on it; in a jolt it does nothing (bar the liq guard).
    The cycle keeps what it showed at the signal, so the fill delay is measured."""
    CONFIG["auto"].update({"exit_hold_sec": 10, "stop_hold_sec": 120, "jolt_bps": 8})
    # after 6 h in the position a cycle down to −$0.10 is good enough to leave
    c6 = {"exit_min_usd": 0.0, "profit_bps": 0.25, "stale_hours": 6, "stale_loss_per_1k": 0.25}
    assert AutoTrader._target_usd(500, c6, 5.9 * 3600) > 0
    assert abs(AutoTrader._target_usd(500, c6, 6 * 3600) + 0.125) < 1e-9   # −$0.25 per $1k of leg
    assert abs(AutoTrader._target_usd(1000, c6, 7 * 3600) + 0.25) < 1e-9
    # the first 30 min only a big plus (≥ $0.50) takes it out; after that the usual target
    c30 = c6 | {"min_hold_min": 30, "early_exit_usd": 0.50}
    assert AutoTrader._target_usd(500, c30, 29 * 60) == 0.50
    assert AutoTrader._target_usd(500, c30, 30 * 60) < 0.05
    assert abs(AutoTrader._target_usd(500, c30, 6 * 3600) + 0.125) < 1e-9
    assert AutoTrader._target_usd(500, c30, 10 * 60, quick_ok=True) < 0.05   # the average hold allows a quick plus
    st = Store(Path(tempfile.mkdtemp()) / "s.db")
    rh.set(99.98, 100.0); core.set(100.0, 100.02)
    d = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: [])
    d.odds = fake_odds
    t = 3_000_000.0
    for k in range(25):                             # a calm minute, then the entry
        await d.tick(t + 3 * k)
    assert "CRWV" in d.positions
    t += 75
    row["pct"] = 0.5
    rh.set(100.04, 100.05)                          # +2 bps: the cycle is in plus (target 0.25 bps), calm market
    await d.tick(t); await d.tick(t + 3); await d.tick(t + 6)
    assert "CRWV" in d.positions                    # a blip of 6 s is not enough
    rh.set(99.98, 100.0)                            # gone again: the clock restarts
    await d.tick(t + 9)
    rh.set(100.04, 100.05)
    await d.tick(t + 12); await d.tick(t + 15); await d.tick(t + 18)
    assert "CRWV" in d.positions
    await d.tick(t + 23)                            # held 11 s → out
    assert not d.positions, d.exit_since
    cyc = st.db.execute("SELECT pnl_usd, signal_usd FROM auto_cycles").fetchone()
    assert cyc[1] is not None and abs(cyc[0] - cyc[1]) < 1e-9, cyc   # instant fills: no delay cost
    assert "Закрив CRWV" in sent[-1], sent[-1]
    # a jolt: no entry while the spread swings 30 bps within the minute
    row["pct"] = 0.9
    d.closed_at.clear()
    t += 100
    rh.set(100.28, 100.3)
    await d.tick(t)
    rh.set(99.98, 100.0)
    for k in range(1, 6):
        await d.tick(t + 3 * k)
    assert not d.positions
    for k in range(6, 30):                          # a minute later the swing has left the window
        await d.tick(t + 3 * k)
    assert "CRWV" in d.positions
    # a stop has to hold two minutes (a dislocation that snaps back is not a loss to lock in)
    t += 200
    row["pct"] = 0.5
    CONFIG["auto"]["jolt_bps"] = 0
    rh.set(99.5, 99.52)
    await d.tick(t); await d.tick(t + 3)
    assert "CRWV" in d.positions
    rh.set(99.98, 100.0)
    await d.tick(t + 60)
    rh.set(99.5, 99.52)
    await d.tick(t + 63); await d.tick(t + 120)
    assert "CRWV" in d.positions                    # the clock restarted at t+63
    await d.tick(t + 190)
    assert not d.positions and "стоп" in sent[-1], sent[-1]
    CONFIG["auto"].update({"exit_hold_sec": 0, "stop_hold_sec": 0, "jolt_bps": 0})
    rh.set(99.98, 100.0); row["pct"] = 0.9


async def latency():
    """Paper fills land later: RH 1 s, Core 4 s after the signal, at the book prices of that moment."""
    CONFIG["auto"].update({"dry_rh_latency_sec": 1, "dry_core_latency_sec": 4})
    st = Store(Path(tempfile.mkdtemp()) / "l.db")
    rh.set(99.98, 100.0); core.set(100.0, 100.02)
    d = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: [])
    d.odds = fake_odds
    t = 2_000_000.0
    await d.tick(t); await d.tick(t + 3)          # signal confirmed at t+3: RH would fill at t+4, Core at t+7
    assert not d.positions and "CRWV" in d.pending
    core.set(99.9, 99.92)                         # Core runs away before its leg lands
    await d.tick(t + 4.5)
    assert not d.positions and d.pending["CRWV"]["rh"] == 100.0
    await d.tick(t + 7.5)
    ch = d.positions["CRWV"]["chunks"][0]
    assert ch["core"] == 99.9 and ch["cash"] < 0, ch  # sold Core 0.1 lower: the entry costs the slippage
    CONFIG["auto"].update({"dry_rh_latency_sec": 0, "dry_core_latency_sec": 0})
    core.set(100.0, 100.02)


class Signer:
    ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

    def __init__(self):
        self.orders = []

    async def create_order(self, **kw):
        self.orders.append(kw)
        return None, None, None


class Hedger:
    mode = "live"


async def live():
    """Live: RH order through the API, done once the RH position moves; closing is reduce-only."""
    st = Store(Path(tempfile.mkdtemp()) / "v.db")
    CONFIG["auto"].update({"live_chunk_usd": 300, "live_max_usd": 900})   # the sizes these checks were written for
    rh.markets ={"CRWV": {"market_id": 7, "supported_size_decimals": 2, "supported_price_decimals": 2}}
    pos = {"q": 0.0}
    rh.position_qty = lambda sym: pos["q"]
    import time as _t
    rh.last_pos_ts = _t.time()
    h = Hedger()
    ro = RhOrders(rh)
    lp, lf = [], []                                # the exchange's pairs and our real fills (journal)
    e = AutoTrader(rh, core, st, Bot(), Boosts(), lambda size, w: rows, lambda: lp, hedger_fn=lambda: h, orders=ro,
                   fills_fn=lambda t0, t1: [f for f in lf if t0 <= f["ts"] < t1])
    e.odds = fake_odds
    assert "ключ" in e.set_mode("live")            # no signer → refused
    ro.signer = e.signer = Signer()
    h.mode = "dry"
    assert "авто-хедж" in e.set_mode("live")       # the Core leg needs the hedger in live
    h.mode = "live"
    assert "ЖИВИЙ" in e.set_mode("live") and e.mode == "live"
    assert e.chunk(CONFIG["auto"] | {"live_chunk_usd": 300, "chunk_usd": 2000}) == 300
    big = CONFIG["auto"] | {"live_chunk_usd": 1000, "live_max_usd": 1500, "chunk_usd": 2000, "max_usd": 3000}
    assert e.next_chunk(big, 0) == 1000 and e.next_chunk(big, 1000) == 500 and e.next_chunk(big, 500) == 1000
    assert e.next_chunk(big, 1500) == 0 and e.next_chunk(big, 1460) == 0   # full (under $50 left)
    big["thin_depth_usd"] = 30000
    assert e.next_chunk(big, 0, {"depth_usd": 14000}) == 1000 and e.next_chunk(big, 1000, {"depth_usd": 14000}) == 0
    assert e.next_chunk(big, 1000, {"depth_usd": 50000}) == 500
    assert e.stop_for(1500, big | {"stop_usd": 5, "stop_per_usd": 1000}) == 7.5
    assert e.stop_for(500, big | {"stop_usd": 5, "stop_per_usd": 1000}) == 5
    assert e.no_entry({"sym": "ANTHROPIC", "depth_usd": 90000}, big | {"exclude_symbols": ["ANTHROPIC"]})
    assert e.no_entry({"sym": "ORCL", "depth_usd": 12000}, big)
    assert e.no_entry({"sym": "NVDA", "depth_usd": 200000}, big) == ""
    # room kept for NVDA while it has no position: a slot, margin and the account guard distance
    rs = big | {"reserve_symbols": ["NVDA"], "extra_symbols": ["NVDA"], "max_positions": 2, "acct_block_pct": 20}
    CONFIG["auto"]["extra_symbols"], keep_x = ["NVDA"], CONFIG["auto"].get("extra_symbols")
    assert e.reserve_block("NVDA", 1000, rs, new=True) == ""             # NVDA itself always may enter
    assert e.reserve_block("CRWV", 1000, rs, new=True) == ""             # 0 + 1 NVDA < 2 slots
    e.positions["X"] = {"chunks": [], "live": True}
    assert "слот" in e.reserve_block("CRWV", 1000, rs, new=True)         # the last slot is NVDA's
    assert e.reserve_block("X", 500, rs, new=False) == ""                # an add needs no new slot
    acct = [{"label": "RH", "total": 1500, "move_to_liq_pct": 30, "net_usd": 3000, "notional": 3000,
             "maint_pct": 9.0, "margin_used_pct": 20}]
    e.accounts_fn = lambda: acct
    assert e.reserve_block("X", 500, rs, new=False) == ""                # $4.5k after: ~28% > 20%
    acct[0]["net_usd"] = acct[0]["notional"] = 5500
    assert "запас рахунку RH" in e.reserve_block("X", 500, rs, new=False)  # $7k after: ~18% < 20%
    e.positions["NVDA"] = {"chunks": [], "live": True}
    assert e.reserve_block("X", 500, rs, new=False) == ""                # NVDA is in: nothing to keep
    e.positions.clear(); e.accounts_fn = lambda: []; CONFIG["auto"]["extra_symbols"] = keep_x
    t = _t.time()
    await e.tick(t); await e.tick(t + 3)
    o = e.signer.orders[-1]
    assert o["market_index"] == 7 and o["is_ask"] is False and not o["reduce_only"] and o["base_amount"] == 300
    assert "CRWV" in e.pending and not e.positions  # waits for the fill
    pos["q"] = 3.0                                 # the order filled on RH (the Hedger does Core)
    ms = lambda x: int(x * 1000)
    lf.append({"inst": "rh", "ts": ms(t + 3.5), "sym": "CRWV", "side": "buy", "price": 99.9, "size": 3.0, "usd": 299.7, "fee_usd": 0})
    await e.tick(t + 4)
    assert e.positions["CRWV"]["live"] and not e.pending
    assert abs(e.positions["CRWV"]["chunks"][0]["rh"] - 99.9) < 1e-9, e.positions   # the real fill price, not the book after our order
    # valued from the exchange's own entry prices (as on the Positions page), not the chunk's book estimate
    lf.append({"inst": "core", "ts": ms(t + 5), "sym": "CRWV", "side": "sell", "price": 100.0, "size": 3.0, "usd": 300.0, "fee_usd": 0})
    lp.append({"sym": "CRWV", "status": "хедж", "rh": {"qty": 3.0}, "core": {"qty": -3.0}, "locked_usd": 0.3,
               "exit_now_usd": -0.06})
    e.pairs_by = {"CRWV": lp[0]}
    v = e.value(e.positions["CRWV"])
    assert v["entry_usd"] == 0.3 and v["exit_now_usd"] == -0.06 and abs(v["if_closed_usd"] - 0.24) < 1e-9, v
    # cycle in plus → reduce-only sell on RH
    row["pct"] = 0.5
    rh.set(100.5, 100.6)
    await e.tick(t + 6); await e.tick(t + 7)
    o = e.signer.orders[-1]
    assert o["is_ask"] is True and o["reduce_only"] and "CRWV" in e.pending
    assert o["price"] == 10050, o                  # the signal's bid 100.5 (0.5 bps slack < a tick), not 0.15 % below
    pos["q"] = 0.0
    await e.tick(t + 10)
    assert not e.positions and e.cycles()[0]["mode"] == "live" and e.cycles()[0]["pnl_usd"] > 0
    # Telegram: the entry line came once the pair showed hedged; the close says nothing until the exact result
    assert "Зайшов і захеджив $300 CRWV" in sent[-1], sent[-1]
    # the exact result: once Core is closed too, from our fills on both venues
    lf.append({"inst": "rh", "ts": ms(t + 10), "sym": "CRWV", "side": "sell", "price": 100.2, "size": 3.0, "usd": 300.6, "fee_usd": 0})
    await e.tick(t + 31)                           # Core still open: wait
    assert e.finalize
    lf.append({"inst": "core", "ts": ms(t + 12), "sym": "CRWV", "side": "buy", "price": 100.05, "size": 3.0, "usd": 300.15, "fee_usd": 0})
    lp.clear()
    await e.tick(t + 50)
    cyc = e.cycles()[0]
    # RH: −299.7 + 300.6 = +0.9 · Core: +300 − 300.15 = −0.15 → +0.75 (+ the funding estimate)
    assert not e.finalize and abs(cyc["pnl_usd"] - 0.75) < 0.01, cyc
    assert "Закрив CRWV $300" in sent[-1] and "+$0.75" in sent[-1], sent[-1]   # one line, the exact result
    # an entry whose price is gone fills nothing: dropped quietly, no retry during the pause
    row["pct"] = 0.95; rh.set(99.98, 100.0)
    e.closed_at.clear()
    await e.tick(t + 700); await e.tick(t + 703)
    assert "CRWV" in e.pending and e.signer.orders[-1]["price"] == 10000
    n_sent, n_orders = len(sent), len(e.signer.orders)
    await e.tick(t + 706)
    assert "CRWV" not in e.pending and not e.positions and e.miss_count == 1 and len(sent) == n_sent
    await e.tick(t + 709); await e.tick(t + 712)
    assert len(e.signer.orders) == n_orders        # paused after the miss
    e.missed.clear()
    # a wide order (manual close) that never fills still warns
    CONFIG["auto"]["live_tight_bps"] = 0
    await e.tick(t + 750); await e.tick(t + 753)
    assert "CRWV" in e.pending
    await e.tick(t + 753 + CONFIG["auto"].get("live_fill_wait_sec", 10) + 1)
    assert "CRWV" not in e.pending and not e.positions and "не виконався" in sent[-1]
    CONFIG["auto"]["live_tight_bps"] = 0.5
    # closed by hand on the exchange: the bot books it from the fills and frees the slot, sends no order
    await e.tick(t + 800); await e.tick(t + 801)
    pos["q"] = 3.0
    lf.append({"inst": "rh", "ts": ms(t + 803.5), "sym": "CRWV", "side": "buy", "price": 100.0, "size": 3.0, "usd": 300.0, "fee_usd": 0})
    await e.tick(t + 804)
    assert e.positions["CRWV"]["live"]
    n_orders = len(e.signer.orders)
    pos["q"] = 0.0
    lf.append({"inst": "rh", "ts": ms(t + 900), "sym": "CRWV", "side": "sell", "price": 100.1, "size": 3.0, "usd": 300.3, "fee_usd": 0})
    for k in range(6):
        await e.tick(t + 930 + 3 * k)
    assert "CRWV" not in e.positions and len(e.signer.orders) == n_orders, e.positions
    assert e.cycles()[0]["reason"] == "закрито вручну на біржі" and e.finalize
    # account guard: all positions together close to liquidating one account
    e.closed_at.clear()
    await e.tick(t + 1100); await e.tick(t + 1101)
    pos["q"] = 3.0
    lf.append({"inst": "rh", "ts": ms(t + 1103.5), "sym": "CRWV", "side": "buy", "price": 100.0, "size": 3.0, "usd": 300.0, "fee_usd": 0})
    await e.tick(t + 1104)
    assert "CRWV" in e.positions
    guard_cfg = cfg()          # the levels come from the config, so a new threshold there does not break this check
    between = (guard_cfg["acct_close_pct"] + guard_cfg["acct_block_pct"]) / 2   # entries pause, nothing is closed yet
    acct = [{"label": "RH", "move_to_liq_pct": between, "age_sec": 1}, {"label": "Core", "move_to_liq_pct": 40.0, "age_sec": 1}]
    e.accounts_fn = lambda: acct
    n_orders = len(e.signer.orders)
    await e.tick(t + 1110)
    assert "рахунок RH" in e.blocked and "Входи на паузі: RH" in sent[-1] and len(e.signer.orders) == n_orders   # pause only
    await e.tick(t + 1111)
    assert sent[-1].count("Входи на паузі") == 1 and "Входи на паузі" not in sent[-2]   # said once, not every tick
    acct[0]["move_to_liq_pct"] = guard_cfg["acct_close_pct"] - 2.0
    await e.tick(t + 1113)
    o = e.signer.orders[-1]
    assert e.acct_cut and o["reduce_only"] and "CRWV" in e.pending and "Захист рахунку" in sent[-1], sent[-1]
    pos["q"] = 0.0
    await e.tick(t + 1116)
    assert not e.positions and e.cycles()[0]["reason"] == "захист рахунку"
    acct[0]["move_to_liq_pct"] = guard_cfg["acct_resume_pct"] + 1.0
    await e.tick(t + 1120)
    assert not e.acct_cut and "знову з запасом" in sent[-1]
    e.accounts_fn = lambda: []
    # a tight exit that fills only part: the rest stays open (smaller) and leaves on a later signal
    e.closed_at.clear(); e.finalize.clear()
    row["pct"] = 0.95; rh.set(99.98, 100.0)
    await e.tick(t + 1200); await e.tick(t + 1201)
    pos["q"] = 3.0
    await e.tick(t + 1204)
    assert "CRWV" in e.positions
    lp.append({"sym": "CRWV", "status": "хедж", "rh": {"qty": 3.0}, "core": {"qty": -3.0}, "locked_usd": 0.3,
               "exit_now_usd": -0.06})
    row["pct"] = 0.5; rh.set(100.5, 100.6)
    await e.tick(t + 1206); await e.tick(t + 1207)
    assert e.signer.orders[-1]["reduce_only"] and e.signer.orders[-1]["base_amount"] == 300
    pos["q"] = 1.0                                 # 2 of 3 sold at the signal's price
    await e.tick(t + 1210)
    p = e.positions["CRWV"]
    assert "CRWV" not in e.pending and abs(sum(x["qty"] for x in p["chunks"]) - 1.0) < 1e-9, p
    assert "ЧАСТКОВИЙ" not in "".join(sent[-3:]) and abs(p["partial_signal"] - 0.16) < 1e-9, p   # quiet
    await e.tick(t + 1213)
    assert len([x for x in e.signer.orders if x["reduce_only"]]) and "CRWV" not in e.pending   # paused after it
    await e.tick(t + 1221); await e.tick(t + 1222)
    assert e.signer.orders[-1]["base_amount"] == 100, e.signer.orders[-1]
    pos["q"] = 0.0
    await e.tick(t + 1225)
    cyc = e.cycles()[0]
    assert "CRWV" not in e.positions and cyc["max_usd"] == 300 and abs(cyc["signal_usd"] - 0.40) < 1e-9, cyc
    lp.clear()
    # off keeps live positions (they are hedged); close is manual
    assert "вимкнено" in e.set_mode("off")
    await guard(ro, h)


async def guard(ro, h):
    """The liquidation guard is its own function: closes manual positions 5% from liquidation, whatever the
    auto trader does, and never touches the auto trader's own positions."""
    import time as _t
    st = Store(Path(tempfile.mkdtemp()) / "g.db")
    pairs = [{"sym": "CRWV", "rh": {"qty": 5.0}, "core": {"qty": -5.0}, "liq_dist_rh_pct": 4.0, "liq_dist_core_pct": 30.0}]
    owned = set()
    g = LiqGuard(st, Bot(), ro, lambda: pairs, lambda: h, lambda: owned)
    h.mode = "live"
    rh.last_pos_ts = _t.time()
    n = len(ro.signer.orders)
    await g.check()
    o = ro.signer.orders[-1]
    assert len(ro.signer.orders) == n + 1 and o["is_ask"] is True and o["reduce_only"] and o["base_amount"] == 500, o
    assert "ЗАХИСТ ВІД ЛІКВІДАЦІЇ" in sent[-1] and "RH за 4.0%" in sent[-1]
    await g.check()                                # no second order within 15 s
    assert len(ro.signer.orders) == n + 1
    pairs[0].update({"liq_dist_rh_pct": 30.0, "liq_dist_core_pct": 4.5})
    g.sent.clear()
    await g.check()                                # Core leg in danger: closed through RH (the hedger follows)
    assert ro.signer.orders[-1]["reduce_only"] and "Core за 4.5%" in sent[-1]
    pairs[0]["liq_dist_core_pct"] = 6.0            # above 5%: leave it
    g.sent.clear()
    n = len(ro.signer.orders)
    await g.check()
    assert len(ro.signer.orders) == n
    pairs[0]["liq_dist_core_pct"] = 3.0            # the auto trader's own position: not the guard's business
    owned.add("CRWV")
    await g.check()
    assert len(ro.signer.orders) == n
    owned.clear()
    assert "вимкнено" in g.set_on(False)           # switched off: nothing happens
    await g.check()
    assert len(ro.signer.orders) == n
    g.set_on(True)
    h.mode = "dry"                                 # can't close (Core would stay open) → loud alert
    await g.check()
    assert "Закрийте позицію вручну" in sent[-1] and len(ro.signer.orders) == n
    assert "ЗАХИСТ ВІД ЛІКВІДАЦІЇ" in g.status_text()
    await confirm()


async def confirm():
    """After an RH order the position is read back over REST and the Hedger woken at once."""
    class R:
        q, calls, woke = 0.0, 0, 0
        position_qty = lambda self, sym: self.q

        async def refresh_account(self):
            self.calls += 1
            if self.calls == 2:
                self.q = -3.0          # the fill shows on the second read
        on_positions = lambda self, inst: setattr(self, "woke", self.woke + 1)
    r = R()
    ro = RhOrders(r)
    assert await ro.confirm("CRWV", 0.0, gap=0.01) and r.calls == 2 and r.woke == 1
    assert not await ro.confirm("CRWV", -3.0, tries=3, gap=0) and r.woke == 1   # nothing moved: stream catches it
    # reads run side by side: a slow read does not hold back the next one
    class Slow(R):
        async def refresh_account(self):
            self.calls += 1
            n = self.calls
            await asyncio.sleep(0.3)           # every read takes 300 ms
            if n == 3:
                self.q = -2.0                  # the third read (sent at ~0.1 s) sees the fill
    sl = Slow()
    t0 = time.time()
    assert await RhOrders(sl).confirm("CRWV", 0.0, gap=0.05) and sl.woke == 1
    assert time.time() - t0 < 0.5, time.time() - t0   # sequential reads would take 0.9 s
    # the account stream got there first: no REST read needed
    st = R(); st.q = -1.0
    assert await RhOrders(st).confirm("CRWV", 0.0) and st.calls == 0 and st.woke == 1
    # order timing: the SDK's send_tx is timed apart from signing
    from app.timing import OrderClock, instrument

    class S:
        async def send_tx(self, **_):
            await asyncio.sleep(0.02)

        async def create_order(self, **_):
            await asyncio.sleep(0.01)            # signing
            return await self.send_tx()
    s = S()
    instrument(s)
    with OrderClock(s) as clk:
        await s.create_order()
    assert clk.send_ms >= 19 and clk.total_ms >= clk.send_ms + 9 and "send" in str(clk), str(clk)
    with OrderClock(Signer()) as clk:            # a signer without the wrapper: total only
        pass
    assert str(clk).startswith("order ") and "send" not in str(clk)

asyncio.run(main())


async def flipped():
    """The weekly boost flipped: an old position never gets a chunk the other way, and the watch row says so."""
    b = AutoTrader(rh, core, Store(Path(tempfile.mkdtemp()) / "f.db"), Bot(), Boosts(), lambda size, w: rows, lambda: [])
    b.odds = fake_odds
    b.positions["CRWV"] = {"sym": "CRWV", "direction": "long_rh", "opened": 0, "live": False,
                           "chunks": [{"ts": 0, "usd": 300, "qty": 3, "cash": 0.0, "entry_bps": 5.0, "rh": 100, "core": 100}]}
    calls = []
    orig = rh.fill
    rh.fill = lambda *x, **k: calls.append(x) or orig(*x, **k)
    r = dict(row, direction="short_rh", entry_bps=50.0)
    c = cfg()
    for i in range(c["confirm_runs"] + 1):
        await b._maybe_enter(r, 10_000 + i, c)
    rh.fill = orig
    assert not calls and len(b.positions["CRWV"]["chunks"]) == 1
    assert "буст тепер на іншому боці" in b._watch_row("CRWV", r, set(), 10_010, c)["why"]
asyncio.run(flipped())
