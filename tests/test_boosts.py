"""Offline checks for weekly boosts and the auto-watchlist. Run: python -m tests.test_boosts"""
import datetime as dt

from app.boosts import week_bounds
from app.telegram import Watchlist


class Store(dict):
    get = lambda self, k, d=None: dict.get(self, k, d)
    set = dict.__setitem__


# points week runs Friday..Thursday
assert week_bounds(dt.date(2026, 11, 3)) == (dt.date(2026, 10, 30), dt.date(2026, 11, 5))
assert week_bounds(dt.date(2026, 10, 30)) == (dt.date(2026, 10, 30), dt.date(2026, 11, 5))
assert week_bounds(dt.date(2026, 11, 5)) == (dt.date(2026, 10, 30), dt.date(2026, 11, 5))
assert week_bounds(dt.date(2026, 11, 6)) == (dt.date(2026, 11, 6), dt.date(2026, 11, 12))

wl = Watchlist(Store())
wl.set(["MSFT"])                                    # manual pick stays across weeks
added = wl.sync_auto(["AAPL", "AMD", "PLTR"], "2026-10-30")
assert added == ["AAPL", "AMD", "PLTR"] and wl.get() == ["AAPL", "AMD", "MSFT", "PLTR"], wl.get()

wl.set([s for s in wl.get() if s != "PLTR"])        # user drops an auto ticker → not re-added this week
wl.sync_auto(["AAPL", "AMD", "PLTR"], "2026-10-30")
assert "PLTR" not in wl.get(), wl.get()

wl.sync_auto(["NVDA"], "2026-11-06")                # new week: last week's auto tickers rotate out
assert wl.get() == ["MSFT", "NVDA"], wl.get()

wl.auto = False                                     # off: list is left alone
wl.sync_auto(["TSLA"], "2026-11-06")
assert wl.get() == ["MSFT", "NVDA"], wl.get()
print("ok")
