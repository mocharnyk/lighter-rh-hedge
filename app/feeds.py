"""Live market and account data from one Lighter instance (websocket + REST)."""
import asyncio
import json
import logging
import time

import httpx
import orjson
import websockets

log = logging.getLogger("feeds")

BOOK_CHUNK = 20          # order book subscriptions per websocket connection
BOOK_REFRESH_SEC = 600   # reconnect periodically to get fresh snapshots
ACCOUNT_POLL_SEC = 5


class Book:
    def __init__(self):
        self.bids: dict[float, float] = {}
        self.asks: dict[float, float] = {}
        self.ts = 0.0

    def apply(self, ob: dict, snapshot: bool) -> None:
        if snapshot:
            self.bids.clear()
            self.asks.clear()
        for side, levels in ((self.bids, ob.get("bids") or []), (self.asks, ob.get("asks") or [])):
            for lvl in levels:
                p, s = float(lvl["price"]), float(lvl["size"])
                if s <= 0:
                    side.pop(p, None)
                else:
                    side[p] = s
        self.ts = time.time()

    def best(self):
        if not self.bids or not self.asks:
            return None, None
        return max(self.bids), min(self.asks)

    def crossed(self) -> bool:
        bb, ba = self.best()
        return bb is not None and bb >= ba

    def walk(self, side: str, qty: float):
        """Average fill price for a market order of `qty` base units.
        side='buy' consumes asks, side='sell' consumes bids. None if the book is too thin."""
        if qty <= 0:
            return None
        levels = sorted(self.asks.items()) if side == "buy" else sorted(self.bids.items(), reverse=True)
        left, cost = qty, 0.0
        for p, s in levels:
            take = min(left, s)
            cost += take * p
            left -= take
            if left <= 1e-12:
                return cost / qty
        return None

    def worst(self, side: str, qty: float):
        """The last price level a market order of `qty` would reach (its price limit if it fills as shown).
        None if the book is too thin."""
        if qty <= 0:
            return None
        levels = sorted(self.asks.items()) if side == "buy" else sorted(self.bids.items(), reverse=True)
        left = qty
        for p, s in levels:
            left -= s
            if left <= 1e-12:
                return p
        return None

    def depth_usd(self, pct: float) -> float:
        """Notional resting within ±pct of mid, the thinner side."""
        bb, ba = self.best()
        if bb is None:
            return 0.0
        mid = (bb + ba) / 2
        bid = sum(p * s for p, s in self.bids.items() if p >= mid * (1 - pct))
        ask = sum(p * s for p, s in self.asks.items() if p <= mid * (1 + pct))
        return min(bid, ask)


SUBSCRIBE_SEC = 20    # a subscription must be confirmed within this
STATS_IDLE_SEC = 60   # market_stats/all normally comes every second or so


class Instance:
    def __init__(self, key: str, cfg: dict):
        self.key = key
        self.label = cfg["label"]
        self.rest = cfg["rest"]
        self.ws_url = cfg["ws"]
        self.markets: dict[str, dict] = {}     # symbol -> orderBooks entry (perps only)
        self.by_id: dict[int, str] = {}
        self.stats: dict[str, dict] = {}       # symbol -> latest market_stats
        self.books: dict[str, Book] = {}
        self.account: dict | None = None
        self.account_index: int | None = None
        self.last_stats_ts = 0.0
        self.last_account_ts = 0.0
        # market_id -> position, fed by the account websocket (fast) and REST polls (full snapshot)
        self.pos: dict[int, dict] = {}
        self.pos_tx_time = 0
        self.last_pos_ts = 0.0
        self.on_positions = None   # callback fired after a websocket position update
        self.on_trades = None      # callback(inst, {market_id: [trades]}) with our own fills
        self.taker_fee_override = None   # taker fee this account actually pays, learnt from its fills
        self.http = httpx.AsyncClient(base_url=self.rest, timeout=15)

    async def _get_cached(self, path: str, params: dict | None = None) -> dict:
        """GET a startup answer; keep a copy on disk and use it while the exchange is down (maintenance),
        so the bot still starts and can protect what is open on the other exchange."""
        from .settings import DB_PATH
        name = path.strip("/") + ("_" + "_".join(f"{v}" for v in params.values()) if params else "")
        f = DB_PATH.parent / f"cache_{self.key}_{name}.json"
        try:
            r = await self.http.get(path, params=params)
            r.raise_for_status()
            data = r.json()
            try:
                f.write_bytes(orjson.dumps(data))
            except OSError:
                pass
            return data
        except (httpx.HTTPError, ValueError) as e:
            if not f.exists():
                raise
            log.warning("%s %s unavailable (%s) — using the copy saved %s", self.label, path, e,
                        time.strftime("%d.%m %H:%M", time.localtime(f.stat().st_mtime)))
            return orjson.loads(f.read_bytes())

    async def load_markets(self) -> None:
        for m in (await self._get_cached("/orderBooks"))["order_books"]:
            if m["market_type"] == "perp" and m["status"] == "active":
                self.markets[m["symbol"]] = m
                self.by_id[m["market_id"]] = m["symbol"]

    async def resolve_account(self, l1: str, override: int | None) -> None:
        if override is not None:
            self.account_index = override
            return
        if not l1:
            return
        subs = (await self._get_cached("/accountsByL1Address", {"l1_address": l1})).get("sub_accounts") or []
        main = [s for s in subs if s.get("account_type") == 0] or subs
        if main:
            self.account_index = main[0]["index"]

    def taker_fee(self, sym: str) -> float:
        if self.taker_fee_override is not None:
            return self.taker_fee_override
        m = self.markets.get(sym)
        return float(m["taker_fee"]) / 100 if m else 0.0

    # --- websocket loops -------------------------------------------------

    async def _ws_loop(self, channels: list[str], handler, max_age: float | None = None,
                       max_idle: float | None = None) -> None:
        """Stream channels to handler, reconnecting on errors. A connection can also be dead while it looks
        fine: on 27.12.2026 Core came back from an outage, answered pings, but had lost the subscription, and
        the bot waited on it for good. So the subscription has to be confirmed in SUBSCRIBE_SEC, and a stream
        that never pauses (max_idle) must keep talking; otherwise connect again."""
        backoff = 1
        while True:
            try:
                async with websockets.connect(self.ws_url, max_size=None, ping_interval=20,
                                              compression=None) as ws:
                    for ch in channels:
                        await ws.send(json.dumps({"type": "subscribe", "channel": ch}))
                    backoff = 1
                    started, confirmed = time.time(), False
                    while True:
                        wait = max_idle if confirmed else max(started + SUBSCRIBE_SEC - time.time(), 0.01)
                        try:   # bytes straight to orjson, no utf-8 str copy
                            raw = await (asyncio.wait_for(ws.recv(decode=False), wait) if wait else ws.recv(decode=False))
                        except asyncio.TimeoutError:
                            raise RuntimeError(f"no data for {wait:.0f} s, reconnecting" if confirmed
                                               else "subscription not confirmed, reconnecting") from None
                        msg = orjson.loads(raw)
                        confirmed = confirmed or str(msg.get("type", "")).startswith("subscribed")
                        handler(msg)
                        if max_age and time.time() - started > max_age:
                            break
            except asyncio.CancelledError:
                raise
            except Exception as e:  # network blips, server restarts
                log.warning("%s ws %s: %s", self.label, channels[0], e)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)

    def _on_stats(self, msg: dict) -> None:
        stats = msg.get("market_stats")
        if not isinstance(stats, dict):
            return
        for v in stats.values():
            sym = self.by_id.get(v.get("market_id"))
            if sym:
                self.stats.setdefault(sym, {}).update(v)
        self.last_stats_ts = time.time()

    def _on_book(self, msg: dict) -> None:
        ch = msg.get("channel", "")
        if not ch.startswith("order_book:"):
            return
        sym = self.by_id.get(int(ch.split(":")[1]))
        if not sym:
            return
        book = self.books.setdefault(sym, Book())
        book.apply(msg.get("order_book") or {}, snapshot=msg.get("type", "").startswith("subscribed"))

    def _on_account(self, msg: dict) -> None:
        kind = msg.get("type", "")
        if kind.endswith("account_all") and isinstance(msg.get("trades"), dict) and self.on_trades:
            self.on_trades(self, msg["trades"])
        if not kind.endswith("account_all") or not isinstance(msg.get("positions"), dict):
            return
        tx = int(msg.get("transaction_time") or 0)
        snapshot = kind.startswith("subscribed")
        if not snapshot and tx and tx < self.pos_tx_time:
            return
        if snapshot:
            self.pos = {}
        for p in msg["positions"].values():
            self.pos[int(p["market_id"])] = p
        self.pos_tx_time = max(self.pos_tx_time, tx)
        self.last_pos_ts = time.time()
        if self.on_positions:
            self.on_positions(self)

    def tasks(self, symbols: list[str]) -> list:
        coros = [self._ws_loop(["market_stats/all"], self._on_stats, max_idle=STATS_IDLE_SEC)]
        ids = [self.markets[s]["market_id"] for s in symbols if s in self.markets]
        for i in range(0, len(ids), BOOK_CHUNK):
            chans = [f"order_book/{mid}" for mid in ids[i:i + BOOK_CHUNK]]
            coros.append(self._ws_loop(chans, self._on_book, max_age=BOOK_REFRESH_SEC))
        if self.account_index is not None:
            coros.append(self._ws_loop([f"account_all/{self.account_index}"], self._on_account))
        coros.append(self._poll_account())
        return coros

    async def refresh_account(self) -> None:
        """One REST snapshot of the account (positions included)."""
        if self.account_index is None:
            return
        r = await self.http.get("/account", params={"by": "index", "value": self.account_index})
        r.raise_for_status()
        accs = r.json().get("accounts") or []
        if accs:
            acc = accs[0]
            self.account = acc
            self.last_account_ts = time.time()
            tx = int(acc.get("transaction_time") or 0)
            if tx >= self.pos_tx_time:   # REST is a full snapshot; only take it if not older
                self.pos = {int(p["market_id"]): p for p in acc.get("positions") or []}
                self.pos_tx_time = tx
                self.last_pos_ts = time.time()

    async def _poll_account(self) -> None:
        while True:
            try:
                await self.refresh_account()
            except Exception as e:
                log.warning("%s account poll: %s", self.label, e)
            await asyncio.sleep(ACCOUNT_POLL_SEC)

    def position_qty(self, sym: str) -> float:
        """Signed position size (+ long, − short) in base units."""
        m = self.markets.get(sym)
        p = self.pos.get(m["market_id"]) if m else None
        if not p:
            return 0.0
        q = float(p.get("position") or 0)
        return -q if int(p.get("sign", 1)) < 0 else q

    def positions(self) -> list[dict]:
        return list(self.pos.values())

    # --- derived prices --------------------------------------------------

    def mid(self, sym: str):
        book = self.books.get(sym)
        if book and not book.crossed():
            bb, ba = book.best()
            if bb is not None:
                return (bb + ba) / 2
        st = self.stats.get(sym)
        if st and st.get("mid_price"):
            return float(st["mid_price"])
        return None

    def mark(self, sym: str):
        st = self.stats.get(sym)
        return float(st["mark_price"]) if st and st.get("mark_price") else None

    def funding_pct_hour(self, sym: str) -> float:
        st = self.stats.get(sym) or {}
        return float(st.get("current_funding_rate") or st.get("funding_rate") or 0)

    def fill(self, sym: str, side: str, qty: float):
        book = self.books.get(sym)
        if not book or book.crossed():
            return None
        return book.walk(side, qty)
