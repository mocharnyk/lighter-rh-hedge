"""A live entry that filled >= bad_fill_bps worse than its signal: the slippage is written off and the
position leaves once the rest of the cycle is back at 0. Normal entries are untouched."""
import os
import tempfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import AutoTrader  # noqa: E402

c = {"bad_fill_bps": 2}
slip = AutoTrader.entry_slip

# the SPY case: signal promised -1.54 bps on $2k (-$0.31), the fills gave -$1.42 → $1.11 written off
spy = {"live": True, "chunks": [{"usd": 2000, "entry_bps": -1.5421}]}
s = slip(spy, {"entry_usd": -1.418, "usd": 2000}, c)
assert abs(s - 1.1096) < 1e-3, s
# a fill within 2 bps of the signal: a normal position, no write-off
assert slip(spy, {"entry_usd": -0.60, "usd": 2000}, c) == 0.0
# a fill better than the signal: nothing to write off
assert slip(spy, {"entry_usd": 0.10, "usd": 2000}, c) == 0.0
# two chunks: the plan sums them
two = {"live": True, "chunks": [{"usd": 2000, "entry_bps": -1.0}, {"usd": 1000, "entry_bps": -1.0}]}
assert abs(slip(two, {"entry_usd": -1.5, "usd": 3000}, c) - 1.2) < 1e-9
# paper positions, the rule off, or no real entry yet: never
assert slip({**spy, "live": False}, {"entry_usd": -1.418, "usd": 2000}, c) == 0.0
assert slip(spy, {"entry_usd": -1.418, "usd": 2000}, {}) == 0.0
assert slip(spy, {"entry_usd": None, "usd": 2000}, c) == 0.0

# the write-off exit waits bad_fill_wait_min; before that only a full plus (the usual target) leaves
ex = AutoTrader.bad_fill_exit
w = {"bad_fill_wait_min": 30}
assert not ex(1.11, -0.9, 0.0, 10 * 60, w)       # 10 min in: wait, it may come back
assert ex(1.11, -0.9, 0.0, 31 * 60, w)           # 31 min: written off, leave at the signal's 0
assert not ex(1.11, -1.2, 0.0, 31 * 60, w)       # worse than the slip: not yet
assert not ex(1.11, 0.1, 0.0, 31 * 60, w)        # a full plus: the usual exit takes it, not this rule
assert not ex(0.0, -0.1, 0.0, 99 * 60, w)        # a normal entry: never
assert ex(1.11, -0.9, 0.0, 0, {})                # no wait configured: at once, as before
print("ok")
