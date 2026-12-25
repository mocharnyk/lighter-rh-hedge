"""RH points via the Read Only Token, split into live and weekly (main) points.

Two kinds of points:
  live   — credited right after each trade, small; Lighter stopped them on 25.12.2026 (config live_until);
  weekly — the main points, dropped once a week (Friday afternoon; 06.11 it came 14:16 UTC) for the previous Fri–Thu
           week.
What Lighter returns (authenticated):
  /leaderboard?type=all     → our entry = everything so far (live + weekly)
  /leaderboard?type=weekly  → our entry = the last weekly drop
  /referral/points          → user_total_points (all weekly drops), user_last_week_points
So live total = all − weekly total. Until a week's drop arrives, its weekly points are forecast as
RH volume × rate × streak boost: the rate (points per $1k of RH volume) is the range of the last drops with
their own streak boost taken out (config range until there are any).
Streak boost (docs, 25.12.2026): each Fri–Thu week with enough volume in a row raises next week's multiplier.
Raw responses are kept (never the token) so the parser can follow format changes.
"""
import asyncio
import datetime as dt
import json
import logging
import time

from .boosts import week_bounds
from .settings import CONFIG, RH_READ_TOKEN

log = logging.getLogger("points")

POLL_SEC = 5 * 60
WEEK = 7 * 86400
AFTER_TRADE_SEC = 90   # live points land shortly after a fill: take an extra snapshot then


def _num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


TIER_USD = (2_000, 10_000, 50_000, 500_000)   # weekly volume that qualifies for T1..T4
STREAK = {   # effective tier -> multiplier at n = 1..8+ (None: not reachable with one tier up per week)
    1: (1.05, 1.10, 1.15, 1.20, 1.22, 1.24, 1.26, 1.30),
    2: (None, 1.15, 1.25, 1.35, 1.38, 1.41, 1.44, 1.50),
    3: (None, None, 1.40, 1.60, 1.64, 1.68, 1.72, 1.80),
    4: (None, None, None, 2.00, 2.10, 2.20, 2.30, 2.50),
}


def streak_after(volumes: list[float], max_tier: int = 3) -> dict:
    """Streak state after these consecutive weekly volumes: weeks in a row (n), tier and the boost it gives
    to the NEXT week's points. T4 needs a fee-paying account, so a Standard one stops at max_tier 3."""
    n = tier = missed = 0
    for v in volumes:
        q = min(sum(v >= t for t in TIER_USD), max_tier)
        if q:
            tier = max(tier - 1, min(q, tier + 1))
            n, missed = n + 1, 0
        else:   # a missed week: back to T1 and one step down; two in a row lose the streak
            missed += 1
            n = 0 if missed > 1 else max(n - 1, 0)
            tier = 1 if n else 0
    return {"n": n, "tier": tier, "boost": (STREAK[tier][min(n, 8) - 1] or 1.0) if n else 1.0}


class Points:
    def __init__(self, rh, store, l1: str):
        self.rh, self.store, self.l1 = rh, store, l1
        self.enabled = bool(RH_READ_TOKEN)
        self.error = None if self.enabled else "немає Read Only Token з RH"
        self.on_drop = None   # async callback(week_start, points)
        self._wake = asyncio.Event()
        db = store.db
        db.execute("CREATE TABLE IF NOT EXISTS points (ts INTEGER PRIMARY KEY, total REAL, raw TEXT)")
        cols = {r[1] for r in db.execute("PRAGMA table_info(points)")}
        for col in ("weekly", "weekly_total", "live_total"):
            if col not in cols:
                db.execute(f"ALTER TABLE points ADD COLUMN {col} REAL")
        db.execute("CREATE TABLE IF NOT EXISTS point_drops (week_start TEXT PRIMARY KEY, points REAL, seen INTEGER)")
        # the totals sit after the big raw JSON in each row: without this covering index every "live points
        # at time t" read walked that JSON, and the stats page froze the bot's event loop for seconds
        db.execute("CREATE INDEX IF NOT EXISTS points_ts_totals ON points(ts, live_total, weekly_total)")
        # rows from before the live/weekly split: no weekly drop had happened yet, so all of it was live
        db.execute("""UPDATE points SET weekly_total = 0, live_total = total
            WHERE live_total IS NULL AND total IS NOT NULL AND NOT EXISTS (SELECT 1 FROM point_drops)""")
        db.commit()
        n = self.backfill_drops()
        if n:
            log.info("points: re-split %d weekly drop(s) found in stored snapshots", n)

    # --- collection ------------------------------------------------------

    async def _get(self, path: str, params: dict, auth_param: bool = False) -> dict:
        headers = {"Authorization": RH_READ_TOKEN}
        if auth_param:
            params = {**params, "auth": RH_READ_TOKEN}
        r = await self.rh.http.get(path, params=params, headers=headers)
        data = r.json()
        if r.status_code != 200 or data.get("code") not in (None, 200):
            raise RuntimeError(data.get("message") or r.status_code)
        return data

    def _mine(self, board: dict):
        for e in (board or {}).get("entries") or []:
            if (e.get("l1_address") or "").lower() == self.l1.lower():
                return _num(e.get("points"))
        return None

    def after_trade(self, *_args) -> None:
        """Hook for our own fills: schedule a snapshot once the live points have landed."""
        if self.enabled:
            asyncio.get_event_loop().call_later(AFTER_TRADE_SEC, self._wake.set)

    async def snapshot(self) -> None:
        raw = {}
        for name, path, params, ap in (
            ("referral_points", "/referral/points", {"account_index": self.rh.account_index}, False),
            ("leaderboard_all", "/leaderboard", {"type": "all", "l1_address": self.l1}, True),
            ("leaderboard_weekly", "/leaderboard", {"type": "weekly", "l1_address": self.l1}, True),
        ):
            try:
                raw[name] = await self._get(path, params, ap)
            except Exception as e:
                raw[name] = {"error": str(e)}
        total = self._mine(raw.get("leaderboard_all"))
        last_week = self._mine(raw.get("leaderboard_weekly"))
        api_weekly = _num((raw.get("referral_points") or {}).get("user_total_points"))
        now = int(time.time())
        prev = self.store.db.execute(
            "SELECT weekly_total FROM points WHERE weekly_total IS NOT NULL ORDER BY ts DESC LIMIT 1").fetchone()
        # Lighter may add the drop to the total long before its weekly fields catch up (seen 06.11: total
        # +3.8 while user_total_points and the weekly board still said 0) — spot it from the jump itself
        jump = self._jump_drop(now, total)
        if jump and (api_weekly or 0) <= (prev[0] if prev and prev[0] is not None else 0) + 1e-9:
            await self._record_drop(now, jump)
        seen = self.store.db.execute("SELECT COALESCE(SUM(points), 0) FROM point_drops").fetchone()[0]
        weekly_total = max(api_weekly or 0.0, seen)
        if not last_week:   # weekly board not updated yet: the last drop we saw
            row = self.store.db.execute("SELECT points FROM point_drops ORDER BY week_start DESC LIMIT 1").fetchone()
            last_week = row[0] if row else last_week
        live_total = None if total is None else max(total - weekly_total, 0.0)
        self.store.db.execute(
            "INSERT OR REPLACE INTO points (ts, total, raw, weekly, weekly_total, live_total) VALUES (?, ?, ?, ?, ?, ?)",
            (now, total, json.dumps(raw)[:20000], last_week, weekly_total, live_total))
        self.store.db.commit()
        self.error = None if total is not None else "не вдалося розпізнати поінти у відповіді Lighter"
        # a weekly drop = the weekly total went up; it pays for the Fri–Thu week that just ended
        if prev and prev[0] is not None and weekly_total > prev[0] + 1e-9:
            await self._record_drop(now, weekly_total - prev[0])
        log.info("points: total=%s live=%s weekly_total=%s last_week=%s", total, live_total, weekly_total, last_week)

    def _jump_drop(self, now: int, total, prev_rows=None):
        """Size of a weekly drop hidden in the total: a Fri/Sat jump far above anything trading earns
        (several times the whole previous week's live points). None if this is not one."""
        if total is None:
            return None
        db = self.store.db
        if prev_rows is None:
            prev_rows = db.execute("SELECT ts, total FROM points WHERE total IS NOT NULL AND ts < ? ORDER BY ts DESC LIMIT 1",
                                   (now,)).fetchall()
        if not prev_rows:
            return None
        pts, ptotal = prev_rows[0]
        if dt.datetime.fromtimestamp(now, dt.timezone.utc).weekday() not in (4, 5):
            return None
        start, _ = week_bounds(dt.datetime.fromtimestamp(now, dt.timezone.utc).date() - dt.timedelta(days=7))
        if db.execute("SELECT 1 FROM point_drops WHERE week_start = ?", (start.isoformat(),)).fetchone():
            return None   # already have this week's drop
        old = db.execute("SELECT ts, total FROM points WHERE total IS NOT NULL AND ts <= ? ORDER BY ts DESC LIMIT 1",
                         (pts - 7 * 86400,)).fetchone()
        dropped = db.execute("SELECT COALESCE(SUM(points), 0) FROM point_drops WHERE seen > ? AND seen <= ?",
                             (old[0] if old else 0, pts)).fetchone()[0]
        week_live = ptotal - (old[1] if old else 0.0) - dropped   # live points of the past week only
        jump = total - ptotal
        return jump if jump > max(0.05, 5 * week_live) else None

    async def _record_drop(self, now: int, drop: float) -> None:
        start, _ = week_bounds(dt.datetime.fromtimestamp(now, dt.timezone.utc).date() - dt.timedelta(days=7))
        if self.store.db.execute("SELECT 1 FROM point_drops WHERE week_start = ?", (start.isoformat(),)).fetchone():
            return
        self.store.db.execute("INSERT INTO point_drops VALUES (?, ?, ?)", (start.isoformat(), drop, now))
        self.store.db.commit()
        log.info("points: weekly drop %.4f for week %s", drop, start)
        if self.on_drop:
            await self.on_drop(start.isoformat(), drop)

    def backfill_drops(self) -> int:
        """Re-split stored snapshots: find drops that were counted as live and fix weekly/live totals."""
        db = self.store.db
        rows = db.execute("SELECT ts, total FROM points WHERE total IS NOT NULL ORDER BY ts").fetchall()
        found = 0
        for (pts, ptotal), (ts, total) in zip(rows, rows[1:]):
            jump = self._jump_drop(ts, total, [(pts, ptotal)])
            if jump:
                start, _ = week_bounds(dt.datetime.fromtimestamp(ts, dt.timezone.utc).date() - dt.timedelta(days=7))
                db.execute("INSERT INTO point_drops VALUES (?, ?, ?)", (start.isoformat(), jump, ts))
                found += 1
        if found:
            for (seen_ts,) in db.execute("SELECT seen FROM point_drops ORDER BY seen").fetchall():
                w = db.execute("SELECT COALESCE(SUM(points), 0) FROM point_drops WHERE seen <= ?", (seen_ts,)).fetchone()[0]
                last = db.execute("SELECT points FROM point_drops WHERE seen <= ? ORDER BY seen DESC LIMIT 1", (seen_ts,)).fetchone()[0]
                db.execute("""UPDATE points SET weekly_total = MAX(COALESCE(weekly_total, 0), ?),
                    weekly = CASE WHEN COALESCE(weekly, 0) = 0 THEN ? ELSE weekly END WHERE ts >= ?""", (w, last, seen_ts))
            db.execute("UPDATE points SET live_total = MAX(total - weekly_total, 0) WHERE total IS NOT NULL AND weekly_total IS NOT NULL")
            db.commit()
        return found

    async def run(self) -> None:
        if not self.enabled:
            return
        await asyncio.sleep(30)
        while True:
            try:
                await self.snapshot()
            except Exception as e:
                self.error = str(e)
                log.warning("points: %s", e)
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=POLL_SEC)
            except asyncio.TimeoutError:
                pass

    # --- maths -----------------------------------------------------------

    def _first_rh_fill(self):
        try:   # fills belong to the journal; it may not exist (tests, first start)
            row = self.store.db.execute("SELECT MIN(ts) FROM fills WHERE inst = 'rh'").fetchone()
        except Exception:
            return None
        return row[0] // 1000 if row and row[0] else None

    def _live_at(self, ts: int):
        """Live-points total at (or right before) unix time ts. Before the first snapshot: 0 if the
        account had not traded on RH yet (nothing could be earned), else the first snapshot."""
        q = "SELECT live_total FROM points WHERE live_total IS NOT NULL AND ts <= ? ORDER BY ts DESC LIMIT 1"
        row = self.store.db.execute(q, (ts,)).fetchone()
        if row:
            return row[0]
        first_fill = self._first_rh_fill()
        if first_fill and ts < first_fill:
            return 0.0
        row = self.store.db.execute("SELECT live_total FROM points WHERE live_total IS NOT NULL ORDER BY ts LIMIT 1").fetchone()
        return row[0] if row else None

    def first_ts(self):
        """Since when live points are known: the first snapshot, or the first RH fill if that came later
        than nothing (a fresh account starts at zero)."""
        row = self.store.db.execute("SELECT MIN(ts) FROM points WHERE live_total IS NOT NULL").fetchone()
        snap = row[0] if row else None
        first_fill = self._first_rh_fill()
        if snap and first_fill and first_fill < snap and self._weekly_before(snap) == 0:
            return first_fill
        return snap

    def known_from(self, s: int) -> bool:
        """Are live points known from unix time s on (tracked, or before the account's first RH fill)?"""
        first, fill = self.first_ts(), self._first_rh_fill()
        return first is not None and (first <= s or (fill is not None and s < fill and first == fill))

    def _weekly_before(self, ts: int):
        row = self.store.db.execute("SELECT weekly_total FROM points WHERE ts >= ? ORDER BY ts LIMIT 1", (ts,)).fetchone()
        return row[0] if row else None

    def live_between(self, t0: int, t1: int):
        a, b = self._live_at(t0), self._live_at(t1)
        return None if a is None or b is None else max(b - a, 0.0)

    # --- weekly forecast: RH volume × rate × streak boost -------------------

    @staticmethod
    def _week_ts(week_start: str) -> int:
        return int(dt.datetime.fromisoformat(week_start).replace(tzinfo=dt.timezone.utc).timestamp())

    def live_until(self) -> int:
        """Unix time from which there are no live points any more."""
        return self._week_ts(CONFIG.get("points", {}).get("live_until", "2026-12-26"))

    def rh_volume(self, t0: int, t1: int) -> float:
        try:   # fills belong to the journal; it may not exist (tests, first start)
            row = self.store.db.execute("SELECT SUM(usd) FROM fills WHERE inst = 'rh' AND ts >= ? AND ts < ?",
                                        (int(t0) * 1000, int(t1) * 1000)).fetchone()
        except Exception:
            return 0.0
        return row[0] or 0.0

    def _streak_volumes(self, before: int) -> list[float]:
        """RH volume of every points week from the streak's first one up to the week starting at `before`."""
        s = self._week_ts(CONFIG.get("points", {}).get("streak_start", "2026-12-25"))
        out = []
        while s < before:
            out.append(self.rh_volume(s, s + WEEK))
            s += WEEK
        return out

    def boost(self, week_ts: int) -> float:
        """Streak multiplier applied to the points of the week starting at week_ts."""
        return streak_after(self._streak_volumes(week_ts))["boost"]

    def streak(self) -> dict:
        """The streak now, what this week's volume makes of it, and what is still missing."""
        start, _ = week_bounds()
        s = self._week_ts(start.isoformat())
        past, vol = self._streak_volumes(s), self.rh_volume(s, s + WEEK)
        now = streak_after(past)
        need = TIER_USD[min(now["tier"], 2)]   # one tier up from now, at most T3 (the best a Standard account gets)
        return {"n": now["n"], "tier": now["tier"], "boost": now["boost"], "volume_usd": vol, "need_usd": need,
                "ok": vol >= need, "ends": s + WEEK, "next_boost": streak_after(past + [vol])["boost"],
                "next_boost_full": streak_after(past + [max(vol, need)])["boost"]}

    def streak_risk(self, now: float | None = None):
        """streak() when the week is about to end with too little volume, else None. Lighter does not count
        Standard-to-Standard trades and we cannot see which ones were, hence the margin over the threshold."""
        cfg = CONFIG.get("points", {})
        st = self.streak()
        left = st["ends"] - (now or time.time())
        if 0 < left <= cfg.get("streak_warn_hours", 36) * 3600 and \
                st["volume_usd"] < st["need_usd"] * cfg.get("streak_warn_margin", 2):
            return {**st, "hours_left": left / 3600}
        return None

    def rate(self) -> dict:
        """Weekly points per $1 of RH volume before the streak boost: range of the last drops."""
        cfg = CONFIG.get("points", {})
        samples = []
        for week_start, drop in self.store.db.execute(
                "SELECT week_start, points FROM point_drops ORDER BY week_start DESC LIMIT ?",
                (cfg.get("rate_weeks", 5),)).fetchall():
            s = self._week_ts(week_start)
            vol = self.rh_volume(s, s + WEEK)
            if vol >= TIER_USD[1]:   # a nearly idle week says nothing about the rate
                samples.append(drop / vol / self.boost(s))
        if samples:
            return {"low": min(samples), "high": max(samples), "mid": sum(samples) / len(samples),
                    "calibrated": True, "weeks": len(samples)}
        lo, hi = cfg.get("per_1k_low", 0.036) / 1000, cfg.get("per_1k_high", 0.05) / 1000
        return {"low": lo, "high": hi, "mid": (lo + hi) / 2, "calibrated": False, "weeks": 0}

    def estimate(self, usd: float, week_ts: int, r: dict | None = None) -> dict:
        """Weekly points that `usd` of RH volume should bring in the week starting at week_ts."""
        r, b = r or self.rate(), self.boost(week_ts)
        return {"low": usd * r["low"] * b, "high": usd * r["high"] * b, "boost": b}

    def latest(self):
        row = self.store.db.execute("""SELECT ts, total, weekly, weekly_total, live_total FROM points
            WHERE total IS NOT NULL ORDER BY ts DESC LIMIT 1""").fetchone()
        if not row:
            return None
        return {"ts": row[0], "total": row[1], "last_week": row[2], "weekly_total": row[3], "live_total": row[4]}

    def weeks(self, cycles: list[dict]) -> list[dict]:
        """Per points week: cycle cost, live points, actual or forecast weekly points, price per point."""
        by = {}
        for c in cycles:
            start, end = week_bounds(dt.datetime.fromtimestamp(c["closed"] / 1000, dt.timezone.utc).date())
            w = by.setdefault(start.isoformat(), {"week_start": start.isoformat(), "week_end": end.isoformat(),
                                                  "cycles": 0, "pnl_usd": 0.0, "volume_usd": 0.0})
            w["cycles"] += 1
            w["pnl_usd"] += c["pnl_usd"]
            w["volume_usd"] += c["volume_usd"]
        this_start, this_end = week_bounds()
        by.setdefault(this_start.isoformat(), {"week_start": this_start.isoformat(), "week_end": this_end.isoformat(),
                                               "cycles": 0, "pnl_usd": 0.0, "volume_usd": 0.0})
        drops = dict(self.store.db.execute("SELECT week_start, points FROM point_drops").fetchall())
        r = self.rate()
        out = []
        for key, w in sorted(by.items(), reverse=True):
            s = int(dt.datetime.fromisoformat(key).replace(tzinfo=dt.timezone.utc).timestamp())
            live = None if s >= self.live_until() else self.live_between(s, min(s + WEEK, int(time.time())))
            cost = -w["pnl_usd"]
            drop = drops.get(key)
            w.update({"live_points": live, "live_partial": not self.known_from(s), "drop_points": drop,
                      "drop_pending": drop is None})
            if drop is not None:
                pts = (live or 0) + drop
                w["points"], w["cost_per_point"] = pts, (cost / pts if pts > 0 else None)
                w["forecast"] = None
            elif (vol := self.rh_volume(s, s + WEEK)) > 0:
                e = self.estimate(vol, s, r)
                lo, hi = (live or 0) + e["low"], (live or 0) + e["high"]
                w["points"] = None
                w["forecast"] = {"weekly_low": e["low"], "weekly_high": e["high"], "boost": e["boost"],
                                 "cpp_low": max(cost, 0) / hi, "cpp_high": max(cost, 0) / lo}
                w["cost_per_point"] = None
            else:
                w["points"] = w["cost_per_point"] = w["forecast"] = None
            out.append(w)
        return out

    def cycle_ctx(self) -> dict:
        """What cycle_points needs, read once per list of cycles: points per $ of RH volume, week by week
        (the actual drop where it came, else the forecast's middle)."""
        r, drops, per_usd = self.rate(), dict(self.store.db.execute("SELECT week_start, points FROM point_drops")), {}

        def week_rate(ts: int) -> float:
            start, _ = week_bounds(dt.datetime.fromtimestamp(ts, dt.timezone.utc).date())
            key = start.isoformat()
            if key not in per_usd:
                s = self._week_ts(key)
                vol = self.rh_volume(s, s + WEEK)
                per_usd[key] = drops[key] / vol if key in drops and vol else r["mid"] * self.boost(s)
            return per_usd[key]
        return {"first": self.first_ts(), "week_rate": week_rate}

    def cycle_points(self, c: dict, ctx: dict | None = None) -> dict:
        """Live points a cycle earned and its estimated full value (live + its share of the week's drop)."""
        ctx = ctx or self.cycle_ctx()
        t0, t1 = c["opened"] // 1000, c["closed"] // 1000
        if not ctx["first"] or t0 < ctx["first"]:
            return {"live_points": None, "est_points": None, "est_cost_per_point": None}
        # live points arrive shortly after the fills: look a little past the close
        live = None if t0 >= self.live_until() else self.live_between(t0 - 60, t1 + AFTER_TRADE_SEC + 60)
        est = (live or 0) + (c.get("volume_usd") or 0) / 2 * ctx["week_rate"](t1)   # half the volume is the RH leg
        return {"live_points": live, "est_points": est or None,
                "est_cost_per_point": (-c["pnl_usd"] / est) if est else None}

    def next_drop(self) -> str:
        today = dt.datetime.now(dt.timezone.utc)
        drop = (today + dt.timedelta(days=(4 - today.weekday()) % 7)).replace(hour=14, minute=15, second=0, microsecond=0)
        if drop <= today:
            drop += dt.timedelta(days=7)
        return drop.isoformat()

    def series(self, since_ts: int = 0):
        return self.store.db.execute("""SELECT ts, live_total, weekly_total FROM points
            WHERE live_total IS NOT NULL AND ts >= ? ORDER BY ts""", (since_ts,)).fetchall()

    def latest_raw(self):
        row = self.store.db.execute("SELECT ts, raw FROM points ORDER BY ts DESC LIMIT 1").fetchone()
        return {"ts": row[0], "raw": json.loads(row[1])} if row else None
