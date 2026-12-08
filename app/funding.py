"""Funding actually paid/received on both venues (authenticated /positionFunding), stored per payment.

RH is read with the Read Only Token, Core with an auth token from the hedger's API key.
`change` is signed USD: + received, − paid. Payments are hourly; we poll every 10 minutes.
"""
import asyncio
import logging
import time

from .settings import RH_READ_TOKEN

log = logging.getLogger("funding")

POLL_SEC = 600
PAGE = 100


class Funding:
    def __init__(self, store, rh, core, core_signer_fn):
        self.db = store.db
        self.rh, self.core = rh, core
        self.core_signer_fn = core_signer_fn   # -> lighter.SignerClient or None
        self.db.execute("""CREATE TABLE IF NOT EXISTS funding (inst TEXT, funding_id INTEGER, ts INTEGER, sym TEXT,
            change REAL, PRIMARY KEY (inst, funding_id))""")
        # every journal cycle asks for its funding by market and time: without this, a full scan each
        self.db.execute("CREATE INDEX IF NOT EXISTS funding_sym_ts ON funding(sym, ts)")
        self.db.commit()
        self.error: dict[str, str | None] = {}

    def _token(self, inst):
        if inst is self.rh:
            return RH_READ_TOKEN or None
        signer = self.core_signer_fn()
        if not signer:
            return None
        res = signer.create_auth_token_with_expiry()
        tok, err = (res if isinstance(res, tuple) else (res, None))
        return None if err else tok

    async def fetch(self, inst, max_pages: int = 30) -> int:
        tok = self._token(inst)
        if not tok or inst.account_index is None:
            self.error[inst.key] = "немає ключа для читання фандингу"
            return 0
        self.error[inst.key] = None
        known = {r[0] for r in self.db.execute("SELECT funding_id FROM funding WHERE inst = ?", (inst.key,))}
        cursor, added = None, 0
        for _ in range(max_pages):
            params = {"account_index": inst.account_index, "limit": PAGE, "auth": tok}
            if cursor:
                params["cursor"] = cursor
            r = await inst.http.get("/positionFunding", params=params, headers={"Authorization": tok})
            data = r.json()
            if r.status_code != 200 or data.get("code") not in (None, 200):
                self.error[inst.key] = data.get("message") or str(r.status_code)
                break
            rows, seen_old = [], False
            for f in data.get("position_fundings") or []:
                fid = int(f["funding_id"])
                if fid in known:
                    seen_old = True
                    continue
                sym = inst.by_id.get(int(f["market_id"])) or str(f["market_id"])
                rows.append((inst.key, fid, int(f["timestamp"]), sym, float(f["change"])))
            if rows:
                self.db.executemany("INSERT OR IGNORE INTO funding VALUES (?,?,?,?,?)", rows)
                self.db.commit()
                added += len(rows)
            cursor = data.get("next_cursor")
            if seen_old or not cursor or not data.get("position_fundings"):
                break
            await asyncio.sleep(0.3)
        return added

    async def run(self) -> None:
        await asyncio.sleep(45)   # let the hedger's signer come up
        while True:
            for inst in (self.rh, self.core):
                try:
                    n = await self.fetch(inst)
                    if n:
                        log.info("funding %s: +%d payments", inst.key, n)
                except Exception as e:
                    self.error[inst.key] = str(e)
                    log.warning("funding %s: %s", inst.key, e)
            await asyncio.sleep(POLL_SEC)

    def between(self, sym: str, t0_ms: int, t1_ms: int) -> float:
        """Net funding on both venues for `sym` within [t0, t1] (ms)."""
        row = self.db.execute("SELECT COALESCE(SUM(change), 0) FROM funding WHERE sym = ? AND ts >= ? AND ts <= ?",
                              (sym, t0_ms // 1000, t1_ms // 1000)).fetchone()
        return float(row[0] or 0)

    def by_leg(self, sym: str, t0_ms: int, t1_ms: int) -> dict:
        out = {"rh": 0.0, "core": 0.0}
        for inst, s in self.db.execute("""SELECT inst, SUM(change) FROM funding WHERE sym = ? AND ts >= ? AND ts <= ?
                GROUP BY inst""", (sym, t0_ms // 1000, t1_ms // 1000)):
            out[inst] = float(s or 0)
        return out
