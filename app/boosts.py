"""Weekly market boosts: earnings inside the Lighter points week + share of volume with Premium accounts.

Points week = Friday..Thursday (UTC). Lighter boosts an RWA market whose company reports inside it.
Earnings dates come from the public Nasdaq calendar. "Premium share" is an estimate from RH recent
trades: a trade where either side paid a fee involved a Premium account (Standard pays 0), and
Lighter does not reward standard-to-standard activity.
"""
import asyncio
import datetime as dt
import logging
import time

import httpx

from zoneinfo import ZoneInfo

from .settings import CONFIG, asset_class

log = logging.getLogger("boosts")

NASDAQ = "https://api.nasdaq.com/api/calendar/earnings"
EARNINGS_REFRESH_SEC = 6 * 3600
PREMIUM_REFRESH_SEC = 120
TRADES = 100
TIME_LABEL = {"time-pre-market": "до відкриття США", "time-after-hours": "після закриття США"}
DAYS = ["пн", "вт", "ср", "чт", "пт", "сб", "нд"]


def week_bounds(today: dt.date | None = None) -> tuple[dt.date, dt.date]:
    """Friday..Thursday points week containing `today` (UTC)."""
    today = today or dt.datetime.now(dt.timezone.utc).date()
    start = today - dt.timedelta(days=(today.weekday() - 4) % 7)
    return start, start + dt.timedelta(days=6)


class Boosts:
    def __init__(self, rh, symbols, store):
        self.rh = rh
        self.symbols = [s for s in symbols if asset_class(s) in ("stock", "preipo", "etf", "commodity")]
        self.store = store
        self.earnings: dict[str, dict] = {}   # sym -> {date, time}
        self.premium: dict[str, dict] = {}    # sym -> {pct, usd_per_min, span_min, ts}
        self.earnings_ts = 0.0
        self.http = httpx.AsyncClient(timeout=20, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) lighter-hedge", "Accept": "application/json"})

    # --- data -----------------------------------------------------------

    async def _earnings_day(self, day: dt.date) -> list[dict]:
        r = await self.http.get(NASDAQ, params={"date": day.isoformat()})
        r.raise_for_status()
        return (r.json().get("data") or {}).get("rows") or []

    async def refresh_earnings(self) -> None:
        start, _ = week_bounds()
        wanted = {s for s in self.symbols if asset_class(s) == "stock"}
        found = {}
        for i in range(14):   # this points week and the next one
            day = start + dt.timedelta(days=i)
            try:
                for row in await self._earnings_day(day):
                    sym = (row.get("symbol") or "").upper()
                    if sym in wanted:
                        found[sym] = {"date": day.isoformat(), "time": row.get("time") or ""}
            except Exception as e:
                log.warning("earnings %s: %s", day, e)
            await asyncio.sleep(0.5)
        if found or not self.earnings:
            self.earnings = found
            self.earnings_ts = time.time()
            log.info("earnings: %s", ", ".join(f"{s} {v['date']}" for s, v in sorted(found.items())) or "none")

    def premium_symbols(self) -> list[str]:
        """Markets whose Premium share is tracked: the boosts table's, plus the auto trader's other markets
        (crypto), so its min_premium_pct filter has a number there too instead of letting every entry pass."""
        extra = [s for s in (CONFIG.get("auto") or {}).get("extra_symbols", []) if s not in self.symbols]
        return self.symbols + extra

    async def refresh_premium(self) -> None:
        for sym in self.premium_symbols():
            m = self.rh.markets.get(sym)
            if not m:
                continue
            try:
                r = await self.rh.http.get("/recentTrades", params={"market_id": m["market_id"], "limit": TRADES})
                r.raise_for_status()
                trades = r.json().get("trades") or []
            except Exception as e:
                log.warning("premium %s: %s", sym, e)
                continue
            if len(trades) < 5:
                continue
            vol = sum(float(t["usd_amount"]) for t in trades)
            prem = sum(float(t["usd_amount"]) for t in trades if t.get("maker_fee") or t.get("taker_fee"))
            span = max((trades[0]["timestamp"] - trades[-1]["timestamp"]) / 60000, 1 / 60)
            self.premium[sym] = {"pct": prem / vol * 100 if vol else None, "usd_per_min": vol / span,
                                 "span_min": span, "ts": time.time()}
            await asyncio.sleep(0.3)

    async def run(self) -> None:
        while True:
            if time.time() - self.earnings_ts > EARNINGS_REFRESH_SEC:
                await self.refresh_earnings()
            await self.refresh_premium()
            await asyncio.sleep(PREMIUM_REFRESH_SEC)

    # --- views ----------------------------------------------------------

    def report_info(self, sym: str):
        e = self.earnings.get(sym)
        if not e:
            return None
        start, end = week_bounds()
        day = dt.date.fromisoformat(e["date"])
        today = dt.datetime.now(dt.timezone.utc).date()
        when = TIME_LABEL.get(e["time"], "час не вказано")
        if day < today or (day == today and e["time"] == "time-pre-market" and dt.datetime.now(dt.timezone.utc).hour >= 14):
            rel = "вже був"
        elif day == today:
            rel = "сьогодні"
        elif day == today + dt.timedelta(days=1):
            rel = "завтра"
        else:
            rel = f"{DAYS[day.weekday()]} {day.strftime('%d.%m')}"
        return {"date": e["date"], "time": e["time"], "when": when, "rel": rel,
                "this_week": start <= day <= end, "next_week": day > end,
                "day_label": f"{DAYS[day.weekday()]} {day.strftime('%d.%m')}"}

    def report_ts(self, sym: str):
        """Approximate report time (unix): pre-market ≈ 13:00 UTC, after the close ≈ 21:00 UTC (US winter time)."""
        e = self.earnings.get(sym)
        if not e:
            return None
        hour = 13 if e["time"] == "time-pre-market" else 21
        d = dt.date.fromisoformat(e["date"])
        return int(dt.datetime(d.year, d.month, d.day, hour, tzinfo=dt.timezone.utc).timestamp())

    def report_when(self, sym: str) -> str:
        """'ср 04.11 ≈ 14:00 (Італія, до відкриття США) · через 15г10хв' — in the trader's time zone."""
        ts, e = self.report_ts(sym), self.earnings.get(sym)
        if ts is None:
            return ""
        tz = ZoneInfo(CONFIG.get("display_tz", "Europe/Rome"))
        local = dt.datetime.fromtimestamp(ts, tz)
        when = TIME_LABEL.get(e["time"], "точний час не вказано")
        left = ts - time.time()
        h, m = divmod(int(abs(left)) // 60, 60)
        rel = f"через {h}г{m:02d}хв" if left > 0 else f"{h}г{m:02d}хв тому"
        return f"{DAYS[local.weekday()]} {local:%d.%m} ≈ {local:%H:%M} ({CONFIG.get('display_tz_label', 'Італія')}, {when}) · {rel}"

    def near_report(self, sym: str, before_h: float = 2, after_h: float = 12) -> bool:
        ts = self.report_ts(sym)
        return ts is not None and ts - before_h * 3600 <= time.time() <= ts + after_h * 3600

    def this_week(self) -> list[str]:
        return sorted(s for s in self.earnings if (self.report_info(s) or {}).get("this_week"))

    def table(self, scanner_rows: list[dict]) -> dict:
        by_sym = {r["sym"]: r for r in scanner_rows}
        start, end = week_bounds()
        rows = []
        for sym in self.symbols:
            info = self.report_info(sym)
            prem = self.premium.get(sym) or {}
            r = by_sym.get(sym) or {}
            rows.append({
                "sym": sym, "cls_label": r.get("cls_label"), "dir_label": r.get("dir_label"),
                "report": info,
                "premium_pct": prem.get("pct"), "usd_per_min": prem.get("usd_per_min"), "premium_span_min": prem.get("span_min"),
                "signal": r.get("signal"), "expected_usd": r.get("expected_usd"), "expected_bps": r.get("expected_bps"),
                "pct": r.get("pct"), "boosted": r.get("boosted"),
            })

        def rank(x):
            rep = x["report"] or {}
            return (0 if rep.get("this_week") else 1 if rep.get("next_week") else 2,
                    rep.get("date") or "9999", -(x["premium_pct"] or 0))
        rows.sort(key=rank)
        return {"week": [start.isoformat(), end.isoformat()], "rows": rows,
                "earnings_updated": self.earnings_ts or None}
