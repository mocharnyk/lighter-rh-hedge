"""Own fills on both venues and the hedge cycles built from them.

Fills come from the public account_all stream (our side of every trade, incl. the fee we paid).
A cycle on a market starts when either leg leaves flat and ends when both are flat again; its
result is the cash flow of all fills in between (sells − buys − fees) on both venues.
Fee fields are in millionths of notional (280 → 0.028%).
The taker fee an account pays is read from its newest taker fill. When that rate changes (the account's fee
tier was switched), the change waits in fee_changes until main tells it in Telegram.
"""
import json
import logging
import time

log = logging.getLogger("journal")

FEE_SCALE = 1e-6


class Journal:
    def __init__(self, store, rh, core):
        self.db = store.db
        self.rh, self.core = rh, core
        self.db.execute("""CREATE TABLE IF NOT EXISTS fills (
            inst TEXT, trade_id INTEGER, sym TEXT, ts INTEGER, side TEXT, price REAL, size REAL,
            usd REAL, fee_usd REAL, taker INTEGER, PRIMARY KEY (inst, trade_id))""")
        self.db.execute("CREATE INDEX IF NOT EXISTS fills_ts ON fills(ts)")   # fills_between runs every tick
        self.db.execute("""CREATE TABLE IF NOT EXISTS cycles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, sym TEXT, direction TEXT, opened INTEGER, closed INTEGER,
            volume_usd REAL, pnl_usd REAL, fees_usd REAL, max_notional REAL, entry_spread_bps REAL,
            exit_spread_bps REAL, fills INTEGER)""")
        self.db.commit()
        self.store = store
        self.funding_fn = None   # (sym, t0_ms, t1_ms) -> net funding USD on both venues
        # sym -> {"opened": ts_ms, "direction": .., "max": notional}; persisted so restarts keep the entry time
        self.open: dict[str, dict] = json.loads(store.get("journal_open", "{}") or "{}")
        self.taker_fee: dict[str, float] = {}   # inst key -> last observed taker fee rate (fraction)
        self.fee_ts: dict[str, int] = {}        # inst key -> time (ms) of the source of that rate
        # {"inst", "old", "new"}: rate changes seen in fills and not told in Telegram yet (kept over a restart)
        self.fee_changes: list[dict] = json.loads(store.get("fee_changes", "[]") or "[]")
        for inst in (rh, core):   # price the scanner with what this account really pays
            rate = self.observed_taker_fee(inst.key)
            if rate is not None:
                inst.taker_fee_override = rate
                self.fee_ts[inst.key] = self._rate_ts(inst.key)

    def _rate_ts(self, inst_key: str) -> int:
        row = self.db.execute("SELECT MAX(ts) FROM fills WHERE inst = ? AND taker = 1", (inst_key,)).fetchone()
        manual = self.store.get(f"fee_manual_{inst_key}")
        return max(row[0] or 0 if row else 0, int(manual.split("|")[1]) if manual else 0)

    # --- fills -----------------------------------------------------------

    def on_trades(self, inst, trades: dict) -> None:
        me = inst.account_index
        rows, changed = [], False
        for lst in trades.values():
            for t in lst or []:
                if t.get("ask_account_id") == me:
                    side, taker = "sell", not t.get("is_maker_ask")
                elif t.get("bid_account_id") == me:
                    side, taker = "buy", bool(t.get("is_maker_ask"))
                else:
                    continue
                usd = float(t.get("usd_amount") or 0)
                rate = float(t.get("taker_fee" if taker else "maker_fee") or 0) * FEE_SCALE
                if taker and int(t["timestamp"]) > self.fee_ts.get(inst.key, 0):   # snapshots replay old fills
                    old = inst.taker_fee_override
                    self.fee_ts[inst.key] = int(t["timestamp"])
                    self.taker_fee[inst.key] = rate
                    inst.taker_fee_override = rate
                    if old is not None and abs(rate - old) > 1e-9:   # the account's fee tier was switched
                        log.warning("taker fee on %s: %.4g%% -> %.4g%%", inst.key, old * 100, rate * 100)
                        self.fee_changes.append({"inst": inst.key, "old": old, "new": rate})
                        changed = True
                rows.append((inst.key, int(t["trade_id"]), t.get("market_symbol"), int(t["timestamp"]),
                             side, float(t["price"]), float(t["size"]), usd, usd * rate, int(taker)))
        if rows:
            self.db.executemany("INSERT OR IGNORE INTO fills VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
            self.db.commit()
        if changed:
            self.store.set("fee_changes", json.dumps(self.fee_changes))

    def pop_fee_changes(self) -> list[dict]:
        """Taker fee changes not told yet, oldest first; they count as told from here on."""
        out, self.fee_changes = self.fee_changes, []
        if out:
            self.store.set("fee_changes", "[]")
        return out

    def fills_between(self, t0_ms: int, t1_ms: int) -> list[dict]:
        rows = self.db.execute("""SELECT inst, ts, sym, side, price, size, usd, fee_usd, taker FROM fills
            WHERE ts >= ? AND ts < ? ORDER BY ts""", (t0_ms, t1_ms)).fetchall()
        keys = ("inst", "ts", "sym", "side", "price", "size", "usd", "fee_usd", "taker")
        return [dict(zip(keys, r)) for r in rows]

    def observed_taker_fee(self, inst_key: str):
        if inst_key in self.taker_fee:
            return self.taker_fee[inst_key]
        row = self.db.execute(
            "SELECT fee_usd / usd, ts FROM fills WHERE inst = ? AND taker = 1 AND usd > 0 ORDER BY ts DESC LIMIT 1",
            (inst_key,)).fetchone()
        manual = self.store.get(f"fee_manual_{inst_key}")   # "rate|ts_ms", set after an account-type switch
        if manual:
            rate, ts = manual.split("|")
            if not row or int(ts) > row[1]:
                return float(rate)
        return row[0] if row else None

    def set_manual_fee(self, inst, rate: float) -> None:
        """Use `rate` until a newer real fill shows what the account pays."""
        now = int(time.time() * 1000)
        self.store.set(f"fee_manual_{inst.key}", f"{rate}|{now}")
        self.fee_ts[inst.key] = now
        self.taker_fee[inst.key] = rate
        inst.taker_fee_override = rate

    async def backfill(self, inst, days: int = 30, max_pages: int = 50) -> int:
        """Pull our past fills from REST /trades (newest first, cursor-paged)."""
        since = (time.time() - days * 86400) * 1000
        cursor, n = None, 0
        for _ in range(max_pages):
            params = {"account_index": inst.account_index, "sort_by": "timestamp", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            r = await inst.http.get("/trades", params=params)
            r.raise_for_status()
            data = r.json()
            trades = [t for t in data.get("trades") or [] if t.get("market_kind") == "perps"]
            self.on_trades(inst, {"backfill": trades})
            n += len(trades)
            raw = data.get("trades") or []
            cursor = data.get("next_cursor")
            if not cursor or not raw or min(t["timestamp"] for t in raw) < since:
                break
        return n

    def rebuild(self) -> int:
        """Re-derive every closed cycle from stored fills (RH-led: a cycle needs an RH fill)."""
        eps = 1e-9
        cycles = []
        for (sym,) in self.db.execute("SELECT DISTINCT sym FROM fills WHERE inst = 'rh'").fetchall():
            first_rh = self.db.execute("SELECT MIN(ts) FROM fills WHERE inst='rh' AND sym=?", (sym,)).fetchone()[0]
            fills = self.db.execute("""SELECT inst, ts, side, price, size, usd, fee_usd FROM fills
                WHERE sym = ? AND ts >= ? ORDER BY ts, inst""", (sym, first_rh - 600_000)).fetchall()
            pos = {"rh": 0.0, "core": 0.0}
            cur = None
            for inst, ts, side, price, size, usd_, fee in fills:
                if cur is None:
                    cur = {"opened": ts, "fills": [], "max": 0.0, "first": {}, "last": {}}
                cur["fills"].append((side, usd_, fee))
                pos[inst] += size if side == "buy" else -size
                cur["max"] = max(cur["max"], abs(pos[inst]) * price)
                cur["first"].setdefault(inst, (price, side))
                cur["last"][inst] = price
                if abs(pos["rh"]) < eps and abs(pos["core"]) < eps:
                    f, l = cur["first"], cur["last"]
                    direction = "short_rh" if f.get("rh", (0, "sell"))[1] == "sell" else "long_rh"
                    spread = lambda a, b: (a - b) / b * 1e4 if a and b else None
                    cash = sum(u if s == "sell" else -u for s, u, _ in cur["fills"])
                    fees = sum(x for _, _, x in cur["fills"])
                    cycles.append((sym, direction, cur["opened"], ts, sum(u for _, u, _ in cur["fills"]), cash - fees,
                                   fees, cur["max"], spread(f.get("rh", (None,))[0], f.get("core", (None,))[0]),
                                   spread(l.get("rh"), l.get("core")), len(cur["fills"])))
                    cur = None
                    pos = {"rh": 0.0, "core": 0.0}
        self.db.execute("DELETE FROM cycles")
        self.db.executemany("""INSERT INTO cycles (sym, direction, opened, closed, volume_usd, pnl_usd, fees_usd,
            max_notional, entry_spread_bps, exit_spread_bps, fills) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            sorted(cycles, key=lambda c: c[3]))
        self.db.commit()
        return len(cycles)

    # --- cycles ----------------------------------------------------------

    def track(self, pairs: list[dict]) -> list[dict]:
        """Call periodically with engine.pairs(); returns cycles that just closed."""
        now = int(time.time() * 1000)
        live = {p["sym"]: p for p in pairs}
        closed, before = [], json.dumps(self.open, sort_keys=True)
        for sym, p in live.items():
            notional = max(((p.get("rh") or {}).get("value") or 0), ((p.get("core") or {}).get("value") or 0))
            c = self.open.setdefault(sym, {"opened": self._first_fill_after(sym, now - 120_000) or now,
                                           "direction": p["direction"], "max": 0.0,
                                           "entry_spread_bps": p.get("spread_bps")})
            c["max"] = max(c["max"], notional)
            c.pop("flat_since", None)
        for sym in [s for s in self.open if s not in live]:
            c = self.open.pop(sym)
            done = self._close(sym, c, now)
            if done:
                closed.append(done)
            elif now - c.setdefault("flat_since", now) < 120_000:
                self.open[sym] = c   # the last fills may still be on their way: retry for a bit
        if json.dumps(self.open, sort_keys=True) != before:
            self.store.set("journal_open", json.dumps(self.open))
        return [c for c in closed if c]

    def _first_fill_after(self, sym: str, since_ms: int):
        row = self.db.execute("SELECT MIN(ts) FROM fills WHERE sym = ? AND ts >= ?", (sym, since_ms)).fetchone()
        return row[0] if row and row[0] else None

    def _close(self, sym: str, c: dict, now: int):
        """Cycles are derived from fills; rebuild and hand back the one that just ended."""
        self.rebuild()
        row = self.db.execute("""SELECT id, sym, direction, opened, closed, volume_usd, pnl_usd, fees_usd,
            max_notional, entry_spread_bps, exit_spread_bps, fills FROM cycles
            WHERE sym = ? AND closed >= ? ORDER BY closed DESC LIMIT 1""", (sym, c["opened"] - 5000)).fetchone()
        if not row:
            return None
        log.info("cycle %s closed: pnl %.2f fees %.2f volume %.0f", sym, row[6], row[7], row[5])
        return self._row_dict(row)

    def _row_dict(self, r) -> dict:
        keys = ("id", "sym", "direction", "opened", "closed", "volume_usd", "pnl_usd", "fees_usd",
                "max_notional", "entry_spread_bps", "exit_spread_bps", "fills")
        d = dict(zip(keys, r))
        d["hours"] = (d["closed"] - d["opened"]) / 3.6e6
        # funding paid/received while the cycle was open is part of its result
        d["trade_pnl_usd"] = d["pnl_usd"]
        d["funding_usd"] = self.funding_fn(d["sym"], d["opened"], d["closed"]) if self.funding_fn else None
        if d["funding_usd"]:
            d["pnl_usd"] += d["funding_usd"]
        d["pnl_bps"] = d["pnl_usd"] / d["max_notional"] * 1e4 if d["max_notional"] else None
        d["per10k_usd"] = d["pnl_usd"] / d["volume_usd"] * 1e4 if d["volume_usd"] else None
        return d

    def cycles(self, limit: int = 200) -> list[dict]:
        rows = self.db.execute("""SELECT id, sym, direction, opened, closed, volume_usd, pnl_usd, fees_usd,
            max_notional, entry_spread_bps, exit_spread_bps, fills FROM cycles ORDER BY closed DESC LIMIT ?""",
                               (limit,)).fetchall()
        return [self._row_dict(r) for r in rows]

    def summary(self) -> dict:
        cs = self.cycles(10_000)
        by = {}
        for c in cs:
            b = by.setdefault(c["sym"], {"sym": c["sym"], "n": 0, "pnl_usd": 0.0, "volume_usd": 0.0, "fees_usd": 0.0,
                                         "wins": 0, "hours": 0.0})
            b["n"] += 1
            b["pnl_usd"] += c["pnl_usd"]
            b["volume_usd"] += c["volume_usd"]
            b["fees_usd"] += c["fees_usd"]
            b["wins"] += c["pnl_usd"] >= 0
            b["hours"] += c["hours"]
        rows = []
        for b in by.values():
            b["win_rate"] = b["wins"] / b["n"]
            b["avg_hours"] = b["hours"] / b["n"]
            b["per10k_usd"] = b["pnl_usd"] / b["volume_usd"] * 1e4 if b["volume_usd"] else None
            rows.append(b)
        rows.sort(key=lambda b: -b["volume_usd"])
        total = {k: sum(b[k] for b in rows) for k in ("n", "pnl_usd", "volume_usd", "fees_usd", "wins")}
        total["win_rate"] = total["wins"] / total["n"] if total["n"] else None
        total["per10k_usd"] = total["pnl_usd"] / total["volume_usd"] * 1e4 if total["volume_usd"] else None
        return {"total": total, "by_sym": rows}

    def open_cycles(self) -> dict:
        return {s: {**c, "hours": (time.time() * 1000 - c["opened"]) / 3.6e6} for s, c in self.open.items()}
