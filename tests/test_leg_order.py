"""Which leg goes first. parallel_core off: an entry sends only the RH order and the Hedger buys Core after the RH
fill, so an RH miss costs nothing. On: both orders leave together.
Run: python -m tests.test_leg_order"""
import asyncio
import os
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import DEFAULTS, AutoTrader  # noqa: E402
from app.feeds import Book  # noqa: E402
from app.hedger import Hedger  # noqa: E402

MARKET = {"market_id": 10, "supported_size_decimals": 2, "supported_price_decimals": 2,
          "min_base_amount": "0.05", "min_quote_amount": "10"}


class Inst:
    def __init__(self, bid, ask):
        self.markets = {"NVDA": dict(MARKET)}
        self.qty = 0.0
        self.last_pos_ts = time.time()
        self.account_index = 1
        b = Book()
        b.apply({"bids": [{"price": str(bid), "size": "1000"}], "asks": [{"price": str(ask), "size": "1000"}]}, True)
        self.books = {"NVDA": b}

    position_qty = lambda self, s: self.qty
    mid = lambda self, s: sum(self.books[s].best()) / 2
    fill = lambda self, s, side, q: self.books[s].walk(side, q)


class Store(dict):
    get = lambda self, k, d=None: dict.get(self, k, d)
    set = dict.__setitem__


class Bot:
    async def send(self, text):
        raise AssertionError(text)


class Signer:
    ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

    def __init__(self, core, sent):
        self.core, self.sent = core, sent

    async def create_order(self, **kw):
        q = kw["base_amount"] / 100
        self.sent.append(("core", "sell" if kw["is_ask"] else "buy", q))
        self.core.qty += -q if kw["is_ask"] else q
        return None, None, None


async def entry(parallel: bool, rh_fills: bool) -> tuple[list, float]:
    """One short-RH entry through the real _send_rh and Hedger: (orders in the order they left, Core position)."""
    rh, core, sent = Inst(122.62, 122.63), Inst(122.57, 122.58), []
    h = Hedger(rh, core, Store(), Bot(), ["NVDA"])
    h.signer, h.mode, h.quiet_fn = Signer(core, sent), "live", lambda: {"NVDA"}
    await h._step()                                    # first look: both venues flat

    class Orders:
        count_last_hour = staticmethod(lambda: 0)

        async def place(self, sym, is_buy, qty, reduce_only, slip_pct, limit_px=None):
            sent.append(("rh", "buy" if is_buy else "sell", qty))
            assert limit_px is not None                # an entry never goes out without its price limit
            if rh_fills:
                rh.qty += qty if is_buy else -qty
            return None
    a = SimpleNamespace(rh=rh, core=core, bot=Bot(), orders=Orders(), missed={}, blocked="", hedger_fn=lambda: h,
                        live_blocker=lambda: None, stale_feed=lambda *x: "", _log_books=lambda *x: None)
    a._fire_core = lambda *x: AutoTrader._fire_core(a, *x)
    c = {**DEFAULTS, "parallel_core": parallel, "parallel_core_open_only": True, "parallel_core_wait_sec": 0.05,
         "live_tight_open_bps": 1.0}
    act = {"kind": "open", "sym": "NVDA", "direction": "short_rh", "ts": time.time(), "qty": 10.0}
    assert await AutoTrader._send_rh(a, act, True, c)
    for _ in range(3):                                 # the Hedger's next looks, past the wait of a parallel leg
        await asyncio.sleep(0.06)
        await h._step()
    return sent, core.qty


async def main():
    sent, core = await entry(parallel=False, rh_fills=True)      # RH filled: one Core order, after it
    assert sent == [("rh", "sell", 10.0), ("core", "buy", 10.0)] and core == 10.0, sent
    sent, core = await entry(parallel=False, rh_fills=False)     # RH missed: Core is never touched
    assert sent == [("rh", "sell", 10.0)] and core == 0.0, sent
    sent, core = await entry(parallel=True, rh_fills=False)      # together: the Core leg is bought and sold back
    assert [x for x in sent if x[0] == "core"] == [("core", "buy", 10.0), ("core", "sell", 10.0)] and core == 0.0, sent
    print("ok")


asyncio.run(main())
