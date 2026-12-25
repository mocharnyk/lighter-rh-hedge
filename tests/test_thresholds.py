"""Per-market entry thresholds (the Core hedge slips little on some markets, a lot on others), the 12-hour
stale exit, and which markets count as the bot's own trades (their hedge card stays out of Telegram)."""
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import AutoTrader  # noqa: E402

c = {"min_expected_bps": -0.35, "min_expected_bps_by_symbol": {"QQQ": -0.5, "MU": 0},
     "entry_pct": 0.65, "max_cost_bps": 6, "thin_depth_usd": 20000, "chunk_usd": 500, "live_chunk_usd": 500,
     "min_premium_pct": 80, "exclude_symbols": []}
assert AutoTrader.min_expected(c, "QQQ") == -0.5 and AutoTrader.min_expected(c, "MU") == 0
assert AutoTrader.min_expected(c, "AAPL") == -0.35                       # not listed: the default
assert AutoTrader.min_expected({"min_expected_bps": -0.35}, "QQQ") == -0.35   # no per-market table at all
# equal funding rates (no boost that hour): a stricter threshold, never looser than the market's own
e = {"min_expected_bps": -1.0, "min_expected_bps_equal": -0.5, "min_expected_bps_by_symbol": {"SPY": -0.35, "MU": 0}}
flat, boost = {"any_side": True, "boosted": False}, {"any_side": False, "boosted": True}
assert [AutoTrader.min_expected(e, s, flat) for s in ("NVDA", "SPY", "MU")] == [-0.5, -0.35, 0]
assert [AutoTrader.min_expected(e, s, boost) for s in ("NVDA", "SPY", "MU")] == [-1.0, -0.35, 0]
assert AutoTrader.min_expected({"min_expected_bps": -1.0}, "NVDA", flat) == -1.0      # key not set: one threshold

a = SimpleNamespace(mode="live", boosts=None, min_expected=AutoTrader.min_expected)
a.chunk = lambda c, sym=None: AutoTrader.chunk(a, c, sym)
a.settling = AutoTrader.settling
a.no_entry = lambda r, c, now=None: AutoTrader.no_entry(a, r, c, now)
row = lambda sym, exp: {"sym": sym, "pct": 0.9, "now_rt_bps": -2.0, "expected_bps": exp, "depth_usd": 1e6}
ok = lambda sym, exp: AutoTrader._entry_ok(a, row(sym, exp), c)
assert ok("QQQ", -0.45) and not ok("QQQ", -0.55)                         # low-slip market: down to -0.5
assert not ok("AAPL", -0.45) and ok("AAPL", -0.30)                       # the rest: -0.35 as before
assert not ok("MU", -0.10) and ok("MU", 0.0)                             # slippery market: needs 0 or better

real_c = c
c = {**c, **e}
hit = lambda exp, kind: AutoTrader._entry_ok(a, {**row("NVDA", exp), **kind}, c)
assert hit(-0.8, boost) and not hit(-0.8, flat) and hit(-0.4, flat)       # the entry check itself uses it
c = real_c

# a position past stale_hours may leave at a small minus; before that only at the target
s = {"exit_min_usd": 0.0, "profit_bps": 0.0, "stale_hours": 12, "stale_loss_per_1k": 0.25}
assert AutoTrader._target_usd(2000, s, held_sec=7 * 3600) == 0.0         # 7 h: no longer stale at 12 h
assert AutoTrader._target_usd(2000, s, held_sec=13 * 3600) == -0.5       # 13 h: -$0.25 per $1k of leg

# the bot's own markets: held, waiting for fills, an entry's RH order in flight, or a close being sent
o = SimpleNamespace(positions={"QQQ": {}}, pending={"AMD": {}}, _entering={"MU"}, _closing={"XAG"})
assert AutoTrader.own_markets(o) == {"QQQ", "AMD", "MU", "XAG"}

# the one Telegram line of a closed cycle
import sqlite3  # noqa: E402
db = sqlite3.connect(":memory:")
db.execute("CREATE TABLE auto_cycles (id INTEGER PRIMARY KEY, max_usd REAL, reason TEXT)")
db.executemany("INSERT INTO auto_cycles VALUES (?, ?, ?)",
               [(1, 500, "коло в плюс"), (2, 2500, "стоп"), (3, 1000, "довго в позиції, коло майже в 0")])
s = SimpleNamespace(store=SimpleNamespace(db=db))
line = lambda *a, **k: AutoTrader.close_line(s, *a, **k)
assert line(1, "NVDA", 0.15) == "✅ Закрив NVDA $500 · результат <b>+$0.15</b>", line(1, "NVDA", 0.15)
assert line(2, "MU", -2.4) == "🔻 Закрив MU $2,500 · результат <b>−$2.40</b> · стоп"
assert line(3, "AMD", -0.06, estimate=True) == "🔻 Закрив AMD $1,000 · результат ≈ <b>−$0.06</b> · довго в позиції"
assert line(1, "NVDA", 0.15, dry=True).endswith("(сухий режим)")
print("ok")
