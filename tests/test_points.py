"""Offline checks for points maths. Run: python -m tests.test_points"""
import datetime as dt
import tempfile
import time
from pathlib import Path

from app.boosts import week_bounds
from app.points import Points, streak_after
from app.settings import CONFIG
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

# --- streak boost: Lighter's own worked example (docs, 25.12.2026), a fee-paying account
W, K = [600e3] * 4 + [3e3, 0, 600e3, 600e3, 600e3], 1000
got = [streak_after(W[:i + 1], max_tier=4) for i in range(9)]
assert [g["boost"] for g in got] == [1.05, 1.15, 1.40, 2.00, 1.64, 1.20, 1.38, 1.68, 2.30], got
assert [g["tier"] for g in got] == [1, 2, 3, 4, 3, 1, 2, 3, 4] and [g["n"] for g in got] == [1, 2, 3, 4, 5, 4, 5, 6, 7]
# a Standard account stops at T3; two missed weeks lose the streak
assert [streak_after([600e3] * n)["boost"] for n in (0, 1, 2, 3, 4, 8, 12)] == [1.0, 1.05, 1.15, 1.40, 1.60, 1.80, 1.80]
assert streak_after([600e3] * 5 + [0, 0]) == {"n": 0, "tier": 0, "boost": 1.0}

# --- forecast: RH volume × rate × streak boost
store.db.execute("""CREATE TABLE fills (inst TEXT, trade_id INTEGER, sym TEXT, ts INTEGER, side TEXT, price REAL,
    size REAL, usd REAL, fee_usd REAL, taker INTEGER, PRIMARY KEY (inst, trade_id))""")
tid = iter(range(10**6))


def fill(ts, usd, inst="rh"):
    store.db.execute("INSERT INTO fills VALUES (?,?,?,?,?,?,?,?,?,?)", (inst, next(tid), "X", ts * 1000, "buy", 1, usd, usd, 0, 1))
    store.db.commit()


cfg = CONFIG["points"]
cfg.update(streak_start=start.isoformat(), live_until="2099-01-01")
fill(s + 60, 100 * K)
fill(s + 60, 100 * K, "core")                     # Core volume earns nothing
r = p.rate()
assert not r["calibrated"] and abs(r["low"] - 0.036 / K) < 1e-12 and abs(r["high"] - 0.05 / K) < 1e-12
cycles = [{"closed": (now - 120) * 1000, "opened": (now - 600) * 1000, "pnl_usd": -2.0, "volume_usd": 6000.0}]
f = p.weeks(cycles)[0]["forecast"]
assert abs(f["weekly_low"] - 3.6) < 1e-9 and abs(f["weekly_high"] - 5.0) < 1e-9 and f["boost"] == 1.0, f
assert abs(f["cpp_low"] - 2.0 / 5.7) < 1e-9 and abs(f["cpp_high"] - 2.0 / 4.3) < 1e-9, f   # 0.7 live points on top

# past drops calibrate the rate, with the streak boost they already had taken out
WEEK = 7 * 86400
iso = lambda k: (start - dt.timedelta(days=7 * k)).isoformat()
cfg["streak_start"] = iso(2)
for k, vol, drop in ((2, 100 * K, 4.0), (1, 100 * K, 4.2)):   # 4.2 came with x1.05
    fill(s - k * WEEK + 60, vol)
    store.db.execute("INSERT INTO point_drops VALUES (?, ?, ?)", (iso(k), drop, s - (k - 1) * WEEK + 50000))
store.db.commit()
r = p.rate()
assert r["calibrated"] and r["weeks"] == 2 and abs(r["low"] - 0.04 / K) < 1e-12 and abs(r["high"] - 0.04 / K) < 1e-12, r
f = p.weeks(cycles)[0]["forecast"]
assert f["boost"] == 1.15 and abs(f["weekly_low"] - 100 * 0.04 * 1.15) < 1e-9, f

# a cycle: live points plus its share of the drop; no live points once Lighter stopped them
cyc = {"opened": (s + 1800) * 1000, "closed": now * 1000, "pnl_usd": -1.0, "volume_usd": 20 * K}
c = p.cycle_points(cyc)
assert abs(c["live_points"] - 0.7) < 1e-9 and abs(c["est_points"] - (0.7 + 10 * 0.04 * 1.15)) < 1e-9, c
old = p.cycle_ctx()["week_rate"](s - WEEK + 100)
assert abs(old - 4.2 / (100 * K)) < 1e-12                       # a settled week uses its actual drop
cfg["live_until"] = start.isoformat()
c = p.cycle_points(cyc)
assert c["live_points"] is None and abs(c["est_points"] - 10 * 0.04 * 1.15) < 1e-9, c
assert p.weeks(cycles)[0]["live_points"] is None

# --- the warning: only in the week's last hours and only with little volume
st = p.streak()
assert (st["n"], st["boost"], st["need_usd"], st["ok"], st["next_boost"]) == (2, 1.15, 50 * K, True, 1.40), st
end = s + WEEK
assert p.streak_risk(end - 10 * 3600) is None                   # 100k: twice what is needed
store.db.execute("DELETE FROM fills WHERE inst = 'rh' AND ts >= ?", (s * 1000,))
fill(s + 60, 30 * K)
assert p.streak_risk(end - 60 * 3600) is None                   # still time
risk = p.streak_risk(end - 10 * 3600)
assert risk and not risk["ok"] and risk["next_boost"] == 1.25 and risk["next_boost_full"] == 1.40, risk
assert abs(risk["hours_left"] - 10) < 1e-9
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
