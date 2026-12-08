"""Airdrop seller: when new LIT lands on the Core account's spot balance, sell it on LIT/USDC at once.

The first LIT drop was simply credited to spot (no claim, no timer) and the price fell fast, so the user
wants a new drop sold in the first minute at whatever the book pays. Only what arrives ABOVE the
balance seen at start (the baseline) is sold — LIT that was already there is never touched.

Each try is one IOC sell of everything left, priced `slice_pct` under the best bid at that moment (and
never under `min_price`): it takes the bids down to that level and no further, so a thin first-minute book
cannot fill a big order at a silly price. The next try comes `retry_sec` later at the new best bid, until the
new LIT is gone. RH is only watched: a drop there gets a Telegram line (no RH spot seller)."""
import asyncio
import logging
import math
import time

log = logging.getLogger("airdrop")


def lit_free(account: dict | None, asset: str) -> float | None:
    """Free spot balance of one asset (balance minus what open orders lock), None when unknown."""
    for a in (account or {}).get("assets") or []:
        if a.get("symbol") == asset:
            return float(a.get("balance") or 0) - float(a.get("locked_balance") or 0)
    return None if account is None else 0.0


class DropSeller:
    def __init__(self, core, rh, store, bot, signer_fn, cfg: dict):
        self.core, self.rh, self.store, self.bot = core, rh, store, bot
        self.signer_fn = signer_fn          # -> the Core SignerClient (the hedger's) or None
        self.cfg = cfg
        b = store.get("airdrop_baseline")
        self.baseline: float | None = float(b) if b not in (None, "") else None
        rb = store.get("airdrop_rh_baseline")
        self.rh_baseline: float | None = float(rb) if rb not in (None, "") else None
        self.sold_qty = 0.0
        self.sold_usd = 0.0
        self.announced = False
        self.last_try = 0.0
        self.status = "чекаю"

    # --- helpers ---------------------------------------------------------------

    async def best_bids(self) -> list[tuple[float, float]]:
        r = await self.core.http.get("/orderBookOrders", params={"market_id": self.cfg["market_id"], "limit": 100})
        r.raise_for_status()
        return [(float(o["price"]), float(o["remaining_base_amount"])) for o in r.json().get("bids") or []]

    @staticmethod
    def plan(bids: list[tuple[float, float]], qty: float, slice_pct: float, min_price: float, size_dec: int):
        """(qty to send, limit price, expected $) for one try: everything left, down to slice_pct under the
        best bid (never under min_price); the expected $ walks the bids down to that limit."""
        if not bids or qty <= 0:
            return 0.0, None, 0.0
        limit = max(bids[0][0] * (1 - slice_pct / 100), min_price or 0)
        q = math.floor(qty * 10 ** size_dec) / 10 ** size_dec
        left, usd = q, 0.0
        for p, s in bids:
            if p < limit or left <= 0:
                break
            take = min(s, left)
            usd += take * p
            left -= take
        return q, limit, usd

    # --- loop ------------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                await self.step()
            except Exception as e:
                log.warning("airdrop: %s", e)
            await asyncio.sleep(self.cfg.get("poll_sec", 3))

    async def step(self, now: float | None = None) -> None:
        now = now or time.time()
        c, asset = self.cfg, self.cfg.get("asset", "LIT")
        if c.get("mode", "off") == "off":
            self.status = "вимкнено"
            return
        await self.core.refresh_account()
        await self._watch_rh(asset)
        free = lit_free(self.core.account, asset)
        if free is None:
            return
        if self.baseline is None:                       # first look: what is already there is not the drop
            self.baseline = free
            self.store.set("airdrop_baseline", str(free))
            log.info("airdrop: baseline %s %.4f on Core", asset, free)
        new = free - self.baseline
        if new < c.get("min_qty", 5):
            if new < 0:                                 # spent / moved by hand: follow it down
                self.baseline = free
                self.store.set("airdrop_baseline", str(free))
            self.status = "чекаю"
            return
        if not self.announced:
            self.announced = True
            await self.bot.send(f"🪂 Прийшов дроп: <b>{new:,.2f} {asset}</b> на Core"
                                + ("" if c["mode"] == "live" else " · сухий режим, не продаю"))
        if c["mode"] != "live" or now - self.last_try < c.get("retry_sec", 1.5):
            self.status = f"дроп {new:,.2f} {asset}" + ("" if c["mode"] == "live" else " (сухий)")
            return
        signer = self.signer_fn()
        if signer is None:
            self.status = "немає ключа Core"
            return
        self.last_try = now
        bids = await self.best_bids()
        qty, limit, exp = self.plan(bids, new, c.get("slice_pct", 3), c.get("min_price", 0), c.get("size_decimals", 2))
        if qty < c.get("min_qty", 5) or limit is None:
            self.status = "немає покупців у межах ліміту"
            return
        _tx, resp, err = await signer.create_order(
            market_index=c["market_id"], client_order_index=int(now * 1000) % (1 << 47),
            base_amount=int(round(qty * 10 ** c.get("size_decimals", 2))),
            price=int(round(limit * 10 ** c.get("price_decimals", 4))),
            is_ask=True, order_type=signer.ORDER_TYPE_MARKET,
            time_in_force=signer.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
            reduce_only=False, order_expiry=signer.DEFAULT_IOC_EXPIRY)
        if not err and resp is not None and getattr(resp, "code", 200) != 200:
            err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        log.info("airdrop: sell %.2f %s ≥%.4f (best bid %.4f, ≈$%.0f) %s", qty, asset, limit, bids[0][0], exp, err or "sent")
        if err:
            self.status = f"помилка: {err}"
            await self.bot.send(f"⚠️ Дроп {asset}: ордер не прийнято: <code>{str(err)[:200]}</code>")
            return
        await asyncio.sleep(1.0)                        # let the fill land, then see what is left
        await self.core.refresh_account()
        left = (lit_free(self.core.account, asset) or 0) - self.baseline
        done = max(0.0, new - left)
        if done > 0:
            self.sold_qty += done
            self.sold_usd += exp * done / qty if qty else 0
        if left < c.get("min_qty", 5):
            px = self.sold_usd / self.sold_qty if self.sold_qty else 0
            await self.bot.send(f"✅ Продав дроп: <b>{self.sold_qty:,.2f} {asset}</b> ≈ ${px:.4f} "
                                f"· ≈<b>${self.sold_usd:,.0f}</b>")
            self.baseline += max(0.0, left)             # dust under min_qty stays
            self.store.set("airdrop_baseline", str(self.baseline))
            self.sold_qty = self.sold_usd = 0.0
            self.announced = False
            self.status = "продано"

    async def _watch_rh(self, asset: str) -> None:
        free = lit_free(self.rh.account, asset)
        if free is None:
            return
        if self.rh_baseline is None or free < self.rh_baseline:
            self.rh_baseline = free
            self.store.set("airdrop_rh_baseline", str(free))
            return
        if free - self.rh_baseline >= self.cfg.get("min_qty", 5):
            await self.bot.send(f"🪂 {asset} прийшов на RH-рахунок: <b>{free - self.rh_baseline:,.2f}</b> "
                                f"(бот продає лише на Core — тут вирішуй сам)")
            self.rh_baseline = free
            self.store.set("airdrop_rh_baseline", str(free))
