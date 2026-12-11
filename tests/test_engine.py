"""Offline checks for the pair/edge maths. Run: python -m tests.test_engine"""
from app import engine
from app.feeds import Book


class FakeInst:
    def __init__(self, label, bid, ask, positions, mark):
        self.label = label
        self.account_index = 1
        self.last_account_ts = 0
        b = Book()
        b.apply({"bids": [{"price": str(bid), "size": "100"}], "asks": [{"price": str(ask), "size": "100"}]}, True)
        self.books = {"AAPL": b}
        self.stats = {"AAPL": {"mark_price": str(mark), "current_funding_rate": "0"}}
        self.account = {"positions": positions, "total_asset_value": "1500", "cross_initial_margin_requirement": "300"}
        self.markets = {"AAPL": {"taker_fee": "0"}}

    positions = lambda self: self.account["positions"]
    taker_fee = lambda self, sym: 0.0
    mid = lambda self, sym: sum(self.books[sym].best()) / 2
    mark = lambda self, sym: float(self.stats[sym]["mark_price"])
    funding_pct_hour = lambda self, sym: 0.0
    fill = lambda self, sym, side, qty: self.books[sym].walk(side, qty)


def pos(sign, qty, entry, liq):
    return {"symbol": "AAPL", "sign": sign, "position": str(qty), "avg_entry_price": str(entry),
            "unrealized_pnl": "0", "liquidation_price": str(liq), "position_value": str(qty * entry)}


# Short 10 AAPL on RH at 101, long 10 on Core at 100 → locked +$10.
# Exit now: buy RH at ask 100.6, sell Core at bid 100.4 → −$2. If closed now: +$8.
rh = FakeInst("RH", 100.5, 100.6, [pos(-1, 10, 101, 150)], 100.55)
core = FakeInst("Core", 100.4, 100.5, [pos(1, 10, 100, 60)], 100.45)
from app.settings import CONFIG, boost_direction  # noqa: E402
hourly_from = CONFIG.get("boost_hourly_from")
CONFIG["boost_hourly_from"] = ""                                   # the weekly rule (before 11.12.2026)
p = engine.pairs(rh, core)[0]
assert p["status"] == "хедж" and p["direction"] == "short_rh", p
assert p["boost_ok"] == (boost_direction("AAPL") == "short_rh"), p   # follows the weekly config, whichever way it points
CONFIG["boost_hourly_from"] = "2026-12-11T00:00:00Z"               # the hourly rule: the funding gap decides
assert engine.pairs(rh, core)[0]["boost_ok"] is None               # equal rates: no boost this hour
rh.funding_pct_hour = lambda sym: 0.001                             # RH pays more: shorting RH closes the gap
assert engine.pairs(rh, core)[0]["boost_ok"] is True
rh.funding_pct_hour = lambda sym: -0.001
assert engine.pairs(rh, core)[0]["boost_ok"] is False
rh.funding_pct_hour = lambda sym: 0.0
CONFIG["boost_hourly_from"] = hourly_from
assert abs(p["locked_usd"] - 10) < 1e-9, p["locked_usd"]
assert abs(p["exit_now_usd"] + 2) < 1e-9, p["exit_now_usd"]
assert abs(p["if_closed_usd"] - 8) < 1e-9
assert abs(p["liq_dist_rh_pct"] - (150 - 100.55) / 100.55 * 100) < 1e-9

# Skewed and one-legged
core.account["positions"] = [pos(1, 9, 100, 60)]
assert engine.pairs(rh, core)[0]["status"] == "перекос"
core.account["positions"] = []
assert engine.pairs(rh, core)[0]["status"] == "одна нога"

# Edges: short_rh entry sells RH bid 100.5, buys Core ask 100.5 → 0; exit sells Core 100.4, buys RH 100.6
e, x = engine.round_trip_edges(rh, core, "AAPL", "short_rh", 5, 100.45)
assert abs(e) < 1e-12 and abs(x - (-0.2 / 100.45)) < 1e-12, (e, x)

acc = engine.account_summary(rh)
assert abs(acc["margin_used_pct"] - 20) < 1e-9

# How big a leg the books take within the cost cap: 30 units at the top of both books, then a 1% gap.
# long RH crosses 1 bps in and 1 bps out at the top; the spread coming back gives 1.5 → −0.5 bps per cycle.
for inst in (rh, core):
    inst.books["AAPL"].apply({"bids": [{"price": "100.00", "size": "30"}, {"price": "99.0", "size": "1000"}],
                              "asks": [{"price": "100.01", "size": "30"}, {"price": "101.0", "size": "1000"}]}, True)
assert engine.max_size_usd(rh, core, "AAPL", "long_rh", 0.00015, 1.0) == 3000      # 30 units ≈ $3,000
assert engine.max_size_usd(rh, core, "AAPL", "long_rh", 0.00015, 0.4) == 0         # −0.5 bps > a 0.4 cap
assert engine.max_size_usd(rh, core, "AAPL", "long_rh", 0.00015, 1.0, hi=1000) == 1000
# the account as a whole: $1,500 equity, $270 maintenance, $4,500 long → ~26% move together liquidates it
class _Acc:
    label = "RH"
    last_account_ts = None
    account_index = 1
    account = {"total_asset_value": "1500", "cross_initial_margin_requirement": "450",
               "cross_maintenance_margin_requirement": "270", "available_balance": "1050"}
    positions = lambda self: [{"position": "10", "sign": 1, "position_value": "2500"},
                              {"position": "5", "sign": 1, "position_value": "2000"}]
from app.engine import account_summary as _summ
_s = _summ(_Acc())
assert abs(_s["move_to_liq_pct"] - (1500 - 270) / (4500 + 270) * 100) < 1e-9 and _s["net_usd"] == 4500, _s
print("ok")
