"""Offline checks for the limit (maker) exit test. Run: python -m tests.test_maker"""
import asyncio
import tempfile
import time
from pathlib import Path

from app.autotrader import AutoTrader
from app.feeds import Book
from app.rh_orders import RhOrders
from app.settings import CONFIG
from app.store import Store

CONFIG["auto"].update({"entries_paused_until": "", "hour_settle_min": 0, "day_loss_limit_usd": 0, "exit_hold_sec": 0, "stop_hold_sec": 0, "jolt_bps": 0, "min_hold_min": 0,
                       "exit_cushion_per_1k": 0, "live_chunk_usd": 300, "live_max_usd": 300, "chunk_usd": 300,
                       "max_usd": 300, "exclude_symbols": [], "thin_depth_usd": 0,
                       "maker_exit_on": True, "maker_exit_symbols": ["CRWV"], "maker_exit_wait_sec": 20,
                       "maker_exit_improve_ticks": 1, "maker_exit_cooldown_sec": 0, "live_tight_bps": 0.5})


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


class Signer:
    ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

    def __init__(self):
        self.orders = []

    async def create_order(self, **kw):
        self.orders.append(kw)
        return None, None, None


class Hedger:
    mode = "live"


class Orders(RhOrders):
    """RhOrders with the maker calls faked: a book of our resting orders."""
    def __init__(self, rh):
        super().__init__(rh)
        self.signer = Signer()
        self.resting = {}          # coi -> {"price", "qty", "is_buy"}
        self.log = []              # ("place"|"cancel", ...)
        self.n = 0

    async def place_maker(self, sym, is_buy, qty, price):
        self.n += 1
        self.resting[self.n] = {"price": price, "qty": qty, "is_buy": is_buy}
        self.log.append(("place", round(price, 4), round(qty, 4)))
        return None, self.n

    async def active_order(self, sym, coi, price=None, is_buy=None):
        o = self.resting.get(coi)
        return {"order_index": coi, "price": o["price"], "remaining": o["qty"], "filled": 0} if o else None

    async def cancel_maker(self, sym, coi, price=None, is_buy=None):
        if self.resting.pop(coi, None):
            self.log.append(("cancel", coi))
        return None


rh, core = Inst(99.98, 100.0), Inst(100.0, 100.02)
rh.markets = {"CRWV": {"market_id": 7, "supported_size_decimals": 2, "supported_price_decimals": 2}}
pos = {"q": 0.0}
rh.position_qty = lambda sym: pos["q"]
rh.last_pos_ts = time.time()
row = {"sym": "CRWV", "boosted": True, "direction": "long_rh", "pct": 0.95, "expected_bps": 1.5, "expected_usd": 0.3,
       "entry_bps": 0.0, "spread_bps": -10.0, "now_rt_bps": -4.0, "depth_usd": 1e6, "max_usd": 1e6}
lp, lf = [], []
ro = Orders(rh)
e = AutoTrader(rh, core, Store(Path(tempfile.mkdtemp()) / "m.db"), Bot(), Boosts(), lambda size, w: [row],
               lambda: lp, hedger_fn=lambda: Hedger(), orders=ro,
               fills_fn=lambda t0, t1: [f for f in lf if t0 <= f["ts"] < t1])


async def odds(r, c, now):
    return 0.9
e.odds = odds
ms = lambda x: int(x * 1000)


async def enter(t):
    lp.clear()                                     # the last cycle is flat on the exchange
    row["pct"] = 0.95
    rh.set(99.98, 100.0)
    e.closed_at.clear()
    await e.tick(t); await e.tick(t + 1)
    pos["q"] = 3.0
    await e.tick(t + 2)
    assert e.positions["CRWV"]["live"], e.positions
    lp[:] = [{"sym": "CRWV", "status": "хедж", "rh": {"qty": 3.0}, "core": {"qty": -3.0}, "locked_usd": 0.3,
              "exit_now_usd": -0.06}]


async def main():
    assert "ЖИВИЙ" in e.set_mode("live")
    t = time.time()

    # 1. exit in plus → a post-only limit one tick under the ask, no market order
    await enter(t)
    n_ioc = len(ro.signer.orders)
    row["pct"] = 0.5
    rh.set(100.5, 100.6)
    await e.tick(t + 10); await e.tick(t + 11)
    assert "CRWV" in e.mk.active and ro.log[-1] == ("place", 100.59, 3.0), ro.log
    assert len(ro.signer.orders) == n_ioc and "CRWV" in e.positions
    assert e.watch and e.watch[0]["state"] == "busy" and "лімітний" in e.watch[0]["why"], e.watch
    # the ask moves: re-placed at the new top (cancel first)
    rh.set(100.5, 100.55)
    await e.tick(t + 14)
    assert ro.log[-2][0] == "cancel" and ro.log[-1] == ("place", 100.54, 3.0), ro.log
    # one-tick book: rests at the ask itself (one tick under would cross the bid)
    rh.set(100.53, 100.54)
    await e.tick(t + 17)
    assert ro.log[-1] == ("place", 100.54, 3.0), ro.log   # unchanged: already at the ask
    # 2 of 3 fill, then the time runs out with the exit still in plus → the rest goes by market order
    pos["q"] = 1.0
    lf.append({"inst": "rh", "ts": ms(t + 18), "sym": "CRWV", "side": "sell", "price": 100.54, "size": 2.0,
               "usd": 201.08, "fee_usd": 0, "taker": 0})
    lf.append({"inst": "core", "ts": ms(t + 18.6), "sym": "CRWV", "side": "buy", "price": 100.03, "size": 2.0,
               "usd": 200.06, "fee_usd": 0, "taker": 1})
    await e.tick(t + 32)
    assert "CRWV" not in e.mk.active and not ro.resting
    p = e.positions["CRWV"]
    assert abs(sum(x["qty"] for x in p["chunks"]) - 1.0) < 1e-9, p
    assert any("Лімітка на RH виконалась частково" in s for s in sent[-3:]), sent[-3:]
    o = ro.signer.orders[-1]
    assert len(ro.signer.orders) == n_ioc + 1 and o["reduce_only"] and o["base_amount"] == 100, o
    pos["q"] = 0.0
    await e.tick(t + 35)
    assert "CRWV" not in e.positions
    # the attempt is valued from the fills 15 s later: RH 100.54 vs the bid 100.5 at the start, Core vs its ask
    await e.tick(t + 50)
    msg = [s for s in sent if "Лімітний вихід" in s][-1]
    assert "67%" in msg and "+$0.08" in msg and "−$0.02" in msg.replace("-$", "−$"), msg
    assert e.mk.stats["part"] == 1 and abs(e.mk.stats["rh_gain"] - 0.08) < 1e-9 and abs(e.mk.stats["core_cost"] - 0.02) < 1e-9

    # 2. fully filled → the cycle is booked as an exit in plus, no market order at all
    await enter(t + 100)
    n_ioc = len(ro.signer.orders)
    row["pct"] = 0.5
    rh.set(100.5, 100.6)
    await e.tick(t + 110); await e.tick(t + 111)
    assert "CRWV" in e.mk.active
    pos["q"] = 0.0
    lf.append({"inst": "rh", "ts": ms(t + 112), "sym": "CRWV", "side": "sell", "price": 100.59, "size": 3.0,
               "usd": 301.77, "fee_usd": 0, "taker": 0})
    await e.tick(t + 114)
    assert "CRWV" not in e.positions and "CRWV" not in e.mk.active and len(ro.signer.orders) == n_ioc
    assert e.cycles()[0]["reason"] == "коло в плюс" and e.cycles()[0]["mode"] == "live"
    sig = e.cycles()[0]["entry_signal"]            # the entry as the bot saw it is kept with the cycle
    assert sig and sig[0]["expected_bps"] == 1.5 and sig[0]["pct"] == 0.95 and sig[0]["usd"] == 300, sig
    assert sig[0]["depth_usd"] == 1e6 and sig[0]["have_usd"] == 0 and "ts" in sig[0], sig

    # 3. the exit stops being in plus while it rests → cancelled, position held, no market order
    await enter(t + 200)
    n_ioc = len(ro.signer.orders)
    row["pct"] = 0.5
    rh.set(100.5, 100.6)
    await e.tick(t + 210); await e.tick(t + 211)
    assert "CRWV" in e.mk.active
    lp[0]["exit_now_usd"] = -1.0                   # cycle now −$0.70
    await e.tick(t + 214)
    assert "CRWV" in e.mk.active                   # one tick may be a blip
    await e.tick(t + 217)
    assert "CRWV" not in e.mk.active and "CRWV" in e.positions and not ro.resting and len(ro.signer.orders) == n_ioc

    # 3b. the exchange dropped the limit (post-only would have crossed): ends the test, never places blind
    lp[0]["exit_now_usd"] = -0.06
    await e.tick(t + 218); await e.tick(t + 219)
    assert "CRWV" in e.mk.active
    n_place = sum(1 for x in ro.log if x[0] == "place")
    ro.resting.clear()
    await e.tick(t + 219.5)
    assert "CRWV" not in e.mk.active and sum(1 for x in ro.log if x[0] == "place") == n_place
    assert "CRWV" in e.positions or "CRWV" in e.pending

    # 4. a stop while it rests → cancelled and closed by the usual market order at once
    lp[0]["exit_now_usd"] = -0.06
    await e.tick(t + 220); await e.tick(t + 221)
    assert "CRWV" in e.mk.active
    lp[0]["exit_now_usd"] = -9.0
    await e.tick(t + 224)
    assert "CRWV" not in e.mk.active and not ro.resting and ro.signer.orders[-1]["reduce_only"] and "CRWV" in e.pending

    # 5. a market not in the test list exits the usual way
    CONFIG["auto"]["maker_exit_symbols"] = ["NVDA"]
    pos["q"] = 0.0
    await e.tick(t + 230)
    await enter(t + 300)
    n_ioc = len(ro.signer.orders)
    row["pct"] = 0.5
    rh.set(100.5, 100.6)
    lp[0]["exit_now_usd"] = -0.06
    await e.tick(t + 310); await e.tick(t + 311)
    assert "CRWV" not in e.mk.active and len(ro.signer.orders) == n_ioc + 1 and "CRWV" in e.pending
    assert "maker" in e.snapshot() and e.snapshot()["maker"]["n"] >= 1
    print("maker exit ok")


asyncio.run(main())
