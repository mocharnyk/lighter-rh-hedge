"""Hourly hedge boost (from 11.12.2026): the boosted side is the one that closes the RH/Core funding gap."""
import os
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app import engine  # noqa: E402
from app.feeds import Book  # noqa: E402
from app.settings import CONFIG  # noqa: E402

CONFIG.update({"boost_hourly_from": "2026-12-11T00:00:00Z", "boost_equal_any": True,
               "taker_fee_pct": {"rh": 0, "core": 0}})
CONFIG["boost_direction"]["etf"] = "long_rh"
BEFORE, AFTER = 1796947199, 1796947200        # 10.12 23:59:59 and 11.12 00:00:00 UTC


class Inst:
    def __init__(self, bid, ask, rate):
        self.books, self.rate, self.stats = {"SPY": Book()}, rate, {}
        self.books["SPY"].apply({"bids": [{"price": str(bid), "size": "1e6"}],
                                 "asks": [{"price": str(ask), "size": "1e6"}]}, True)

    taker_fee = lambda self, sym: 0.0
    mid = lambda self, sym: sum(self.books[sym].best()) / 2
    fill = lambda self, sym, side, qty: self.books[sym].walk(side, qty)
    funding_pct_hour = lambda self, sym: self.rate


rh, core = Inst(99.99, 100.01, 0.0012), Inst(99.99, 100.01, 0.0004)
side = lambda now: engine.boost_side(rh, core, "SPY", now)
assert side(BEFORE) == "long_rh" and side(AFTER) == "short_rh"      # weekly side, then the higher rate is shorted
rh.rate = -0.0002
assert side(AFTER) == "long_rh"
rh.rate = core.rate
assert side(AFTER) is None and side(BEFORE) == "long_rh"

CONFIG["boost_hourly_from"] = "2020-01-01T00:00:00Z"                # the scanner reads the real clock
hist = [0.0005 + i * 1e-6 for i in range(60)]                       # RH usually 5 bps over Core, now level: RH is cheap
store = SimpleNamespace(window=lambda sym, h: ([time.time()] * 60, hist))
scan = lambda: engine.scanner(rh, core, store, ["SPY"], 500, 1)[0]
r = scan()
assert not r["boosted"] and r["any_side"] and r["direction"] == "long_rh"      # equal rates: the cheaper side
CONFIG["boost_equal_any"] = False
assert not scan()["any_side"]                                       # or no trade at all
rh.rate = 0.0012
r = scan()
assert r["boosted"] and not r["any_side"] and r["direction"] == "short_rh"     # a known side wins over a cheaper one
print("ok")
