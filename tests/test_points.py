"""Offline checks for points maths. Run: python -m tests.test_points"""
import datetime as dt
import tempfile
import time
from pathlib import Path

from app.boosts import week_bounds
from app.points import Points
from app.store import Store

store = Store(Path(tempfile.mkdtemp()) / "p.db")
p = Points(type("RH", (), {"account_index": 1})(), store, "0xabc")

start, _ = week_bounds()
s = int(dt.datetime.combine(start, dt.time(), dt.timezone.utc).timestamp())
now = int(time.time())


def snap(ts, live, weekly_total):
    store.db.execute("INSERT OR REPLACE INTO points (ts, total, raw, weekly, weekly_total, live_total) VALUES (?,?,?,?,?,?)",
                     (ts, live + weekly_total, None, None, weekly_total, live))
    store.db.commit()


snap(s - 3 * 86400, 1.0, 0.0)          # tracking started last week
snap(s + 3600, 1.2, 0.0)
snap(now - 60, 1.7, 0.0)               # 0.5 live this week (since the week started: 1.0 → 1.7 = 0.7)
assert abs(p.live_between(s, now) - 0.7) < 1e-9

# no drops yet → configured ratio range, forecast for this week
r = p.ratio()
assert not r["calibrated"] and r["low"] == 15 and r["high"] == 20
cycles = [{"closed": (now - 120) * 1000, "opened": (now - 600) * 1000, "pnl_usd": -2.0, "volume_usd": 6000.0}]
w = p.weeks(cycles)[0]
assert w["drop_pending"] and w["forecast"], w
assert abs(w["forecast"]["weekly_low"] - 0.7 * 15) < 1e-9 and abs(w["forecast"]["weekly_high"] - 0.7 * 20) < 1e-9
assert abs(w["forecast"]["cpp_low"] - 2.0 / (0.7 * 21)) < 1e-9 and abs(w["forecast"]["cpp_high"] - 2.0 / (0.7 * 16)) < 1e-9

# last week was fully tracked: live 0.2 → drop of 3.6 makes the ratio 18 (calibrated)
last = (start - dt.timedelta(days=7)).isoformat()
store.db.execute("INSERT INTO point_drops VALUES (?, ?, ?)", (last, 3.6, s + 12 * 3600))
store.db.commit()
snap(s - 3 * 86400 - 1, 0.8, 0.0)      # live at last week's start (tracking began a bit earlier)
store.db.execute("DELETE FROM points WHERE ts = ?", (s - 3 * 86400,))
snap(s - 8 * 86400, 0.8, 0.0)
snap(s - 1, 1.0, 0.0)
r = p.ratio()
assert r["calibrated"] and abs(r["mid"] - 18) < 1e-9, r

# a cycle's live points and estimated value
c = p.cycle_points({"opened": (s + 1800) * 1000, "closed": now * 1000, "pnl_usd": -1.0})
assert abs(c["live_points"] - 0.7) < 1e-9 and abs(c["est_points"] - 0.7 * 19) < 1e-9, c
assert dt.datetime.fromisoformat(p.next_drop()).weekday() == 4

# 06.11: the drop landed in the total while Lighter's weekly fields still said 0 → it was counted as live.
# Stored snapshots get re-split on start; a trade bump on Thursday is not a drop.
st2 = Store(Path(tempfile.mkdtemp()) / "q.db")
Points(type("RH", (), {"account_index": 1})(), st2, "0xabc")          # creates the tables
T = lambda d, h, m=0: int(dt.datetime(2026, 11, d, h, m, tzinfo=dt.timezone.utc).timestamp())
for ts, total in [(T(3, 9), 0.0), (T(4, 12), 0.10), (T(5, 12), 0.15), (T(5, 12, 5), 0.17),   # trade bump +0.02
                  (T(6, 14, 11), 0.2075), (T(6, 14, 16), 4.0347), (T(6, 15), 4.0350)]:
    st2.db.execute("INSERT INTO points (ts, total, raw, weekly, weekly_total, live_total) VALUES (?,?,?,?,?,?)",
                   (ts, total, None, 0.0, 0.0, total))
st2.db.commit()
p2 = Points(type("RH", (), {"account_index": 1})(), st2, "0xabc")   # backfill runs in __init__
drops = st2.db.execute("SELECT week_start, points FROM point_drops").fetchall()
assert len(drops) == 1 and drops[0][0] == "2026-10-30" and abs(drops[0][1] - 3.8272) < 1e-6, drops
lt = p2.latest()
assert abs(lt["weekly_total"] - 3.8272) < 1e-6 and abs(lt["live_total"] - 0.2078) < 1e-6 and lt["last_week"] > 3, lt
assert p2.backfill_drops() == 0                                       # idempotent
# the next Friday: a normal live step is not a drop, a big jump is
assert p2._jump_drop(T(13, 14, 20), 4.0350 + 0.01) is None
assert abs(p2._jump_drop(T(13, 14, 20), 4.0350 + 5.0) - 5.0) < 1e-9
print("ok")
