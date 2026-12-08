"""Deep-book markets grow to deep_max_usd; the rest stop at the usual max; thin books get no adds."""
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import AutoTrader  # noqa: E402

c = {"chunk_usd": 2000, "live_chunk_usd": 2000, "max_usd": 3000, "live_max_usd": 3000, "thin_depth_usd": 20000,
     "deep_symbols": ["NVDA"], "deep_max_usd": 6000}
a = SimpleNamespace(mode="live")
a.chunk = lambda c, sym=None: AutoTrader.chunk(a, c, sym)
a.max_usd = lambda c, sym=None: AutoTrader.max_usd(a, c, sym)
nxt = lambda have, sym, depth=1e6: AutoTrader.next_chunk(a, c, have, {"sym": sym, "depth_usd": depth})

assert [nxt(h, "NVDA") for h in (0, 2000, 4000, 6000)] == [2000, 2000, 2000, 0]
assert [nxt(h, "AMD") for h in (0, 2000, 3000)] == [2000, 1000, 0]
assert nxt(2000, "NVDA", depth=10000) == 0                  # thin right now: no add even on a deep market
assert AutoTrader.max_usd(a, c) == 3000 and AutoTrader.max_usd(a, {**c, "deep_symbols": []}, "NVDA") == 3000

# sizes from the smaller balance: cap = 1784 × 10 × 60% = 10.7k → normal ¼ = 2.5k, deep ½ = 5k
bal = {"RH": 1784.0, "Core": 1792.0}
cb = {**c, "leverage": 10, "max_margin_pct": 60,
      "balance_sizing": {"normal_share": 0.25, "deep_share": 0.5, "round_usd": 500}}
a.accounts_fn = lambda: [{"total": bal["RH"]}, {"total": bal["Core"]}]
a.balance_cap = lambda c: AutoTrader.balance_cap(a, c)
a._cap_cache = None
assert AutoTrader.max_usd(a, cb, "AMD") == 2500 and AutoTrader.max_usd(a, cb, "NVDA") == 5000
assert [AutoTrader.next_chunk(a, cb, h, {"sym": "AMD", "depth_usd": 1e6}) for h in (0, 2000, 2500)] == [2000, 500, 0]
bal.update(RH=10_000.0, Core=10_000.0); a._cap_cache = None                   # big balances: the configured ceilings hold
assert AutoTrader.max_usd(a, cb, "AMD") == 3000 and AutoTrader.max_usd(a, cb, "NVDA") == 6000
bal["RH"] = 300.0; a._cap_cache = None                       # tiny account: no room, no entries
assert AutoTrader.max_usd(a, cb, "AMD") == 0 and AutoTrader.next_chunk(a, cb, 0, {"sym": "AMD", "depth_usd": 1e6}) == 0
a.accounts_fn = lambda: [{"total": 1784.0}]; a._cap_cache = None   # a balance unknown: ceilings
assert AutoTrader.max_usd(a, cb, "AMD") == 3000
# normal_chunk_usd: normal markets enter and add $1k at a time, deep ones keep the full chunk
cn = {**cb, "normal_chunk_usd": 1000}
bal.update(RH=1784.0, Core=1792.0); a.accounts_fn = lambda: [{"total": bal["RH"]}, {"total": bal["Core"]}]; a._cap_cache = None
assert [AutoTrader.next_chunk(a, cn, h, {"sym": "AMD", "depth_usd": 1e6}) for h in (0, 1000, 2000, 2500)] == [1000, 1000, 500, 0]
assert [AutoTrader.next_chunk(a, cn, h, {"sym": "NVDA", "depth_usd": 1e6}) for h in (0, 2000, 4000, 5000)] == [2000, 2000, 1000, 0]
assert AutoTrader.chunk(a, cn) == 2000 and AutoTrader.chunk(a, cn, "") == 1000 and AutoTrader.chunk(a, cb, "AMD") == 2000
seen = []
a.scanner_fn = lambda size, w: seen.append(size) or [{"sym": "AMD", "size": size}, {"sym": "NVDA", "size": size}]
rows = AutoTrader.scan_rows(a, cn)
assert rows["AMD"]["size"] == 1000 and rows["NVDA"]["size"] == 2000 and seen == [1000, 2000]
seen.clear(); AutoTrader.scan_rows(a, cb); assert seen == [2000]     # rule off: one scan as before
print("ok")
