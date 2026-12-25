"""book_sizing: an entry takes as much as the books give while the cycle still passes the entry filters."""
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import AutoTrader  # noqa: E402
from app.feeds import Book  # noqa: E402
from app.settings import CONFIG  # noqa: E402

CONFIG["taker_fee_pct"] = {"rh": 0, "core": 0}


class Inst:
    def __init__(self, bids, asks):
        self.books = {"SPY": Book()}
        self.books["SPY"].apply({"bids": [{"price": str(p), "size": str(s)} for p, s in bids],
                                 "asks": [{"price": str(p), "size": str(s)} for p, s in asks]}, True)

    taker_fee = lambda self, sym: 0.0
    mid = lambda self, sym: sum(self.books[sym].best()) / 2
    fill = lambda self, sym, side, qty: self.books[sym].walk(side, qty)


# RH asks: $2000 at 100.00, then a wall at 100.50; everything else deep. Long RH round trip up to $2000:
# entry (Core bid 99.995 − RH ask 100) = −0.5 bps, exit (RH bid 99.99 − Core ask 100.005) = −1.5 bps → −2 bps
rh = Inst([(99.99, 1e6)], [(100.00, 20), (100.50, 1e6)])
core = Inst([(99.995, 1e6)], [(100.005, 1e6)])
c = {"chunk_usd": 500, "live_chunk_usd": 500, "max_usd": 5000, "live_max_usd": 5000, "thin_depth_usd": 20000,
     "entry_pct": 0.65, "max_cost_bps": 6, "min_expected_bps": -0.35, "min_expected_bps_by_symbol": {},
     "book_sizing": {"max_order_usd": 5000, "step_usd": 250}}
a = SimpleNamespace(mode="live", rh=rh, core=core)
a.chunk = lambda c, sym=None: AutoTrader.chunk(a, c, sym)
a.max_usd = lambda c, sym=None: AutoTrader.max_usd(a, c, sym)
a.min_expected = AutoTrader.min_expected
a.book_chunk = lambda c, r, hi: AutoTrader.book_chunk(a, c, r, hi)
row = lambda **k: {"sym": "SPY", "direction": "long_rh", "depth_usd": 1e6, "pct": 0.9, "adv_bps": 2.0, **k}
nxt = lambda cfg, have, r: AutoTrader.next_chunk(a, cfg, have, r)

assert nxt(c, 0, row()) == 2000                          # the whole cheap level in one order, not 4 × $500
assert nxt(c, 0, row(adv_bps=10.0)) == 2000              # more edge, but past the wall the round trip is over 6 bps
assert nxt(c, 0, row(adv_bps=1.5)) == 500                # at $2000 expected −0.5 < −0.35: back to the base piece
e = {**c, "min_expected_bps": -1.0, "min_expected_bps_equal": -0.5}
assert nxt(e, 0, row(adv_bps=1.2)) == 2000 and nxt(e, 0, row(adv_bps=1.2, any_side=True)) == 500   # no boost: stricter
assert nxt(c, 4000, row()) == 1000                       # never past max_usd
assert nxt(c, 0, row(pct=0.5)) == 500                    # outside the entry zone: the usual piece
assert nxt(c, 0, row(adv_bps=None)) == 500               # no history: the usual piece
assert nxt({**c, "book_sizing": {"max_order_usd": 1500, "step_usd": 250}}, 0, row()) == 1500   # per-order cap
assert nxt({k: v for k, v in c.items() if k != "book_sizing"}, 0, row()) == 500               # off: as before

rh2 = Inst([(99.99, 1e6)], [(100.00, 1e6)])              # deep both sides: up to the order cap
a.rh = rh2
assert nxt(c, 0, row()) == 5000
print("ok")
