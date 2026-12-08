"""Spread history (SQLite + in-memory window) and a small key-value table."""
import asyncio
import bisect
import logging
import sqlite3
import time
from collections import defaultdict

log = logging.getLogger("store")

KEEP_SEC = 8 * 86400
MEM_SEC = 7 * 86400


class Store:
    def __init__(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("PRAGMA journal_mode=WAL")
        # WAL + NORMAL: a commit no longer waits for fsync (only checkpoints do). The disk is shared with other
        # services and an fsync there took up to 120 ms, several per tick, all on the event loop — it delayed
        # orders and hedges. A crash of the app loses nothing; only a power cut may lose the last commits.
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS spread (sym TEXT, ts INTEGER, s REAL, PRIMARY KEY (sym, ts)) WITHOUT ROWID"
        )
        self.db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS sent (ts REAL, chat TEXT, text TEXT)")
        self.db.commit()
        # sym -> parallel sorted lists of timestamps and spreads
        self.ts: dict[str, list[int]] = defaultdict(list)
        self.s: dict[str, list[float]] = defaultdict(list)
        cutoff = int(time.time()) - MEM_SEC
        for sym, ts, s in self.db.execute("SELECT sym, ts, s FROM spread WHERE ts >= ? ORDER BY sym, ts", (cutoff,)):
            self.ts[sym].append(ts)
            self.s[sym].append(s)

    # --- kv ---
    def get(self, k: str, default=None):
        row = self.db.execute("SELECT v FROM kv WHERE k = ?", (k,)).fetchone()
        return row[0] if row else default

    def set(self, k: str, v: str) -> None:
        self.db.execute("INSERT OR REPLACE INTO kv (k, v) VALUES (?, ?)", (k, v))
        self.db.commit()

    # --- spread history ---
    def add(self, rows: list[tuple[str, int, float]]) -> None:
        self.db.executemany("INSERT OR REPLACE INTO spread (sym, ts, s) VALUES (?, ?, ?)", rows)
        self.db.commit()
        for sym, ts, s in rows:
            tl, sl = self.ts[sym], self.s[sym]
            if not tl or ts > tl[-1]:
                tl.append(ts)
                sl.append(s)
            else:
                i = bisect.bisect_left(tl, ts)
                if i < len(tl) and tl[i] == ts:
                    sl[i] = s
                else:
                    tl.insert(i, ts)
                    sl.insert(i, s)

    def prune(self) -> None:
        now = int(time.time())
        self.db.execute("DELETE FROM spread WHERE ts < ?", (now - KEEP_SEC,))
        self.db.commit()
        for sym in list(self.ts):
            i = bisect.bisect_left(self.ts[sym], now - MEM_SEC)
            del self.ts[sym][:i]
            del self.s[sym][:i]

    def window(self, sym: str, hours: float) -> tuple[list[int], list[float]]:
        tl = self.ts.get(sym) or []
        i = bisect.bisect_left(tl, int(time.time() - hours * 3600))
        return tl[i:], self.s[sym][i:]

    def coverage_hours(self, sym: str) -> float:
        tl = self.ts.get(sym) or []
        return (tl[-1] - tl[0]) / 3600 if len(tl) > 1 else 0.0


CANDLE_SEC = 300
CANDLE_PAGE = 400


async def _closes(inst, sym: str, start: int, end: int) -> dict[int, float]:
    """5-minute candle closes between start and end (unix sec), paged backwards."""
    out: dict[int, float] = {}
    while end > start:
        r = await inst.http.get("/candles", params={
            "market_id": inst.markets[sym]["market_id"], "resolution": "5m",
            "start_timestamp": max(start, end - CANDLE_SEC * CANDLE_PAGE) * 1000,
            "end_timestamp": end * 1000, "count_back": CANDLE_PAGE,
        })
        r.raise_for_status()
        candles = r.json().get("c") or []
        if not candles:
            break
        for c in candles:
            out[c["t"] // 1000] = c["c"]
        end = min(c["t"] for c in candles) // 1000 - 1
        await asyncio.sleep(0.2)
    return out


async def backfill(store: Store, rh, core, symbols: list[str], hours: int = 7 * 24) -> None:
    """Seed history from candle closes so stats work right after the first start."""
    now = int(time.time())
    for sym in symbols:
        if store.coverage_hours(sym) >= hours * 0.8:
            continue
        try:
            closes = [await _closes(inst, sym, now - hours * 3600, now) for inst in (rh, core)]
            rows = [(sym, t, (closes[0][t] - closes[1][t]) / closes[1][t])
                    for t in sorted(closes[0].keys() & closes[1].keys()) if closes[1][t]]
            store.add(rows)
            log.info("backfill %s: %d points", sym, len(rows))
        except Exception as e:
            log.warning("backfill %s: %s", sym, e)
        await asyncio.sleep(0.3)
