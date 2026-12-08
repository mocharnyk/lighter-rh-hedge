"""Orders on Lighter RH through the trade-only RH API key. One signer for the whole app (the auto trader
and the liquidation guard share it, so API nonces never collide). Core legs are always placed by the
Hedger, which mirrors every RH change."""
import asyncio
import logging
import math
import time
from collections import deque

from .settings import INSTANCES, RH_API_KEY, RH_API_KEY_INDEX
from .timing import OrderClock, instrument, warm_nonces

log = logging.getLogger("rh_orders")


class RhOrders:
    def __init__(self, rh):
        self.rh = rh
        self.signer = None
        self.error = None if RH_API_KEY and RH_API_KEY_INDEX is not None else "немає API-ключа RH на сервері"
        self.sent = deque()          # order times (for hourly caps)

    async def init(self) -> None:
        if not RH_API_KEY or RH_API_KEY_INDEX is None:
            return
        for _ in range(120):   # the account index arrives with the first account data (looked up by L1)
            if self.rh.account_index is not None:
                break
            await asyncio.sleep(1)
        else:
            self.error = "номер RH-акаунта ще невідомий"
            return
        try:
            import lighter  # official Lighter SDK (knows the RH chain id from the URL)
            base = INSTANCES["rh"]["rest"].removesuffix("/api/v1")
            client = lighter.SignerClient(url=base, account_index=self.rh.account_index,
                                          api_private_keys={RH_API_KEY_INDEX: RH_API_KEY})
            err = client.check_client()
            if err:
                raise RuntimeError(err)
            instrument(client)
            await warm_nonces(client)
            self.signer, self.error = client, None
            log.info("RH API key checked, orders available")
        except Exception as e:
            self.error = f"ключ RH не пройшов перевірку: {e}"
            log.warning("%s", self.error)

    def ready(self) -> str | None:
        """None if orders can be sent, else why not."""
        if self.signer is None:
            return self.error or "підписувач RH ще не готовий"
        return None

    def count_last_hour(self) -> int:
        now = time.time()
        while self.sent and now - self.sent[0] > 3600:
            self.sent.popleft()
        return len(self.sent)

    async def place(self, sym: str, is_buy: bool, qty: float, reduce_only: bool, slip_pct: float,
                    limit_px: float | None = None) -> str | None:
        """Market IOC on RH with a price limit slip_pct away from the best price (or exactly limit_px).
        Returns an error or None. After a sent order the RH position is read back at once (REST), so the
        Hedger mirrors it on Core without waiting for the account stream."""
        why = self.ready()
        if why:
            return why
        now = time.time()
        if now - (self.rh.last_pos_ts or 0) > 20:
            return "дані акаунта RH застаріли"
        m = self.rh.markets[sym]
        size_dec, price_dec = int(m["supported_size_decimals"]), int(m["supported_price_decimals"])
        step = 10 ** -size_dec
        qty = round(qty / step) * step
        if qty <= 0:
            return "розмір менший за мінімальний крок"
        bb, ba = self.rh.books[sym].best()
        ref = (ba if is_buy else bb) or self.rh.mid(sym)
        limit = limit_px or (ref * (1 + slip_pct / 100) if is_buy else ref * (1 - slip_pct / 100))
        before = self.rh.position_qty(sym)
        err = None
        clock = OrderClock(self.signer)
        # read the position back WHILE the order is in flight: an IOC is matched before its answer comes
        # back, so the fill is usually visible ~one round trip earlier than reading after the answer
        watch = asyncio.create_task(self.confirm(sym, before, delay=0.12))
        try:
            with clock:
                _tx, resp, err = await self.signer.create_order(
                    market_index=m["market_id"], client_order_index=int(now * 1000) % (1 << 47),
                    base_amount=int(round(qty * 10 ** size_dec)), price=self._price_int(limit, price_dec, is_buy, limit_px),
                    is_ask=not is_buy, order_type=self.signer.ORDER_TYPE_MARKET,
                    time_in_force=self.signer.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
                    reduce_only=reduce_only, order_expiry=self.signer.DEFAULT_IOC_EXPIRY)
            if not err and resp is not None and getattr(resp, "code", 200) != 200:
                err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        except Exception as e:
            err = str(e)
        self.sent.append(now)
        if err:
            watch.cancel()
            log.warning("RH order %s: %s · %s", sym, err, clock)
            return str(err)
        log.info("RH %s %s %g @≤%.6g%s · %s", sym, "buy" if is_buy else "sell", qty, limit,
                 " reduce-only" if reduce_only else "", clock)
        await watch
        return None

    # --- maker (post-only) orders: the limit-exit test ---------------------------------------------

    async def place_maker(self, sym: str, is_buy: bool, qty: float, price: float) -> tuple[str | None, int | None]:
        """Post-only reduce-only limit on RH (never takes the book; the exchange drops it if it would cross).
        Returns (error, client_order_index). Not counted in the hourly cap: it only rests on the book."""
        why = self.ready()
        if why:
            return why, None
        m = self.rh.markets[sym]
        size_dec, price_dec = int(m["supported_size_decimals"]), int(m["supported_price_decimals"])
        step = 10 ** -size_dec
        qty = round(qty / step) * step
        if qty <= 0:
            return "розмір менший за мінімальний крок", None
        coi = int(time.time() * 1000) % (1 << 47)
        clock = OrderClock(self.signer)
        try:
            with clock:
                _tx, resp, err = await self.signer.create_order(
                    market_index=m["market_id"], client_order_index=coi, base_amount=int(round(qty * 10 ** size_dec)),
                    price=self._price_int(price, price_dec, is_buy, True), is_ask=not is_buy,
                    order_type=self.signer.ORDER_TYPE_LIMIT, time_in_force=self.signer.ORDER_TIME_IN_FORCE_POST_ONLY,
                    reduce_only=True, order_expiry=self.signer.DEFAULT_28_DAY_ORDER_EXPIRY)
            if not err and resp is not None and getattr(resp, "code", 200) != 200:
                err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        except Exception as e:
            err = str(e)
        if err:
            log.warning("RH maker %s: %s · %s", sym, err, clock)
            return str(err), None
        log.info("RH maker %s %s %g @%.6g post-only #%d · %s", sym, "buy" if is_buy else "sell", qty, price, coi, clock)
        return None, coi

    def _auth(self) -> str:
        if not getattr(self, "_auth_tok", None) or time.time() > self._auth_exp:
            tok, err = self.signer.create_auth_token_with_expiry()
            if err:
                raise RuntimeError(err)
            self._auth_tok, self._auth_exp = tok, time.time() + 8 * 60   # the token lives 10 min
        return self._auth_tok

    async def active_order(self, sym: str, coi: int, price: float | None = None, is_buy: bool | None = None) -> dict | None:
        """Our resting order by its client index (None: filled, cancelled or dropped by post-only). With price
        and side given, a reduce-only order at that price on that side counts too (should the exchange report
        a different client index, the order is still found and never left behind)."""
        m = self.rh.markets[sym]
        r = await self.signer.order_api.account_active_orders(
            authorization=self._auth(), account_index=self.rh.account_index, market_id=m["market_id"])
        found = None
        for o in getattr(r, "orders", None) or []:
            same = int(o.client_order_index) == int(coi)
            if not same and price is not None and is_buy is not None:
                same = bool(o.reduce_only) and bool(o.is_ask) == (not is_buy) and abs(float(o.price) - price) < 1e-9 * max(1, price)
            if same:
                found = {"order_index": int(o.order_index), "price": float(o.price),
                         "remaining": float(o.remaining_base_amount), "filled": float(o.filled_base_amount)}
                if int(o.client_order_index) == int(coi):
                    break
        return found

    async def cancel_maker(self, sym: str, coi: int, price: float | None = None, is_buy: bool | None = None) -> str | None:
        """Cancel our resting order. None when it is gone (cancelled now, or nothing was resting)."""
        try:
            o = await self.active_order(sym, coi, price, is_buy)
            if o is None:
                return None
            _tx, resp, err = await self.signer.cancel_order(market_index=self.rh.markets[sym]["market_id"],
                                                           order_index=o["order_index"])
            if not err and resp is not None and getattr(resp, "code", 200) != 200:
                err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        except Exception as e:
            err = str(e)
        if err:
            log.warning("RH maker cancel %s #%d: %s", sym, coi, err)
            return str(err)
        log.info("RH maker %s #%d cancelled", sym, coi)
        return None

    @staticmethod
    def _price_int(limit: float, dec: int, is_buy: bool, exact) -> int:
        """Price in ticks. A wide limit rounds to the nearest tick; an exact one never goes past the price
        asked (buy rounds down, sell rounds up) so the slack stays below a tick."""
        x = limit * 10 ** dec
        if not exact:
            return int(round(x))
        return math.floor(x + 1e-6) if is_buy else math.ceil(x - 1e-6)

    async def confirm(self, sym: str, before: float, tries: int = 12, gap: float = 0.1, delay: float = 0.0,
                      budget: float = 3.0) -> bool:
        """Read the RH position over REST until it moves, then wake the Hedger at once. Reads are staggered
        every `gap` s and run side by side (one does not wait for the last), up to `tries` of them within
        `budget` s. True if the move was seen; otherwise the account stream catches it as before."""
        refresh = getattr(self.rh, "refresh_account", None)
        if refresh is None:
            return False
        t0 = time.time()
        seen = asyncio.Event()

        def check(how: str) -> None:
            if not seen.is_set() and self.rh.position_qty(sym) != before:
                seen.set()
                log.info("RH %s fill seen in %.0f ms (%s)", sym, (time.time() - t0) * 1000, how)
                if getattr(self.rh, "on_positions", None):
                    self.rh.on_positions(self.rh)

        async def one() -> None:
            try:
                await refresh()
            except Exception as e:
                log.warning("RH confirm %s: %s", sym, e)
                return
            check("REST")

        if delay:
            await asyncio.sleep(delay)
        reads = []
        try:
            while not seen.is_set() and len(reads) < tries and time.time() - t0 < budget:
                check("stream")                 # the account stream may have it already
                if seen.is_set():
                    break
                reads.append(asyncio.create_task(one()))
                try:
                    await asyncio.wait_for(seen.wait(), timeout=gap)
                except asyncio.TimeoutError:
                    pass
            if not seen.is_set() and reads:      # the last reads may still be on the way
                await asyncio.wait(reads, timeout=max(0.0, budget - (time.time() - t0)))
                check("REST")
        finally:
            for t in reads:
                if not t.done():
                    t.cancel()
        return seen.is_set()
        t0 = time.time()
        for i in range(tries):
            try:
                await refresh()
            except Exception as e:
                log.warning("RH confirm %s: %s", sym, e)
                return False
            if self.rh.position_qty(sym) != before:
                log.info("RH %s fill seen in %.0f ms", sym, (time.time() - t0) * 1000)
                if getattr(self.rh, "on_positions", None):
                    self.rh.on_positions(self.rh)
                return True
            await asyncio.sleep(gap)
        return False
