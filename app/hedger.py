"""Mirror positions opened by hand on RH with an opposite leg on Core.

Target for every managed market: Core position = −RH position.
Modes: off (do nothing), dry (log/alert what it would do), live (send IOC orders on Core).
Safety:
  * a market is managed only once its RH position changes while the bot is watching,
    or after /adopt — pre-existing Core positions are never touched on their own;
  * nothing is sent while account data is stale;
  * per-market notional cap, slippage-capped IOC orders, one order in flight per market;
  * repeated failures pause the market, too many orders per minute trip the breaker (→ off).
"""
import asyncio
import logging
import math
import time
from collections import deque

from .settings import CONFIG, CORE_API_KEY, CORE_API_KEY_INDEX, INSTANCES
from .timing import OrderClock, instrument, warm_nonces
from .telegram import esc

log = logging.getLogger("hedger")

MODES = ("off", "dry", "live")


def _usd(v: float) -> str:
    return f"${abs(v):,.2f}"


class Hedger:
    def __init__(self, rh, core, store, bot, symbols):
        self.rh, self.core, self.store, self.bot = rh, core, store, bot
        self.symbols = set(symbols)
        self.cfg = CONFIG["hedge"]
        self.mode = store.get("hedge_mode", "dry")
        if self.mode not in MODES:
            self.mode = "dry"
        self.managed: set[str] = set(filter(None, (store.get("hedge_managed", "") or "").split(",")))
        self.last_rh: dict[str, float] | None = None   # RH snapshot the bot has seen
        self.inflight: dict[str, float] = {}           # sym -> time an order was sent
        self.failures: dict[str, int] = {}
        self.paused: set[str] = set()
        self.last_error: dict[str, str | None] = {}
        self.dry_offset: dict[str, float] = {}         # virtual Core fills in dry mode
        self.sent = deque()                            # order timestamps for the breaker
        self.log: deque = deque(maxlen=50)
        self.signer = None
        self.signer_error = None
        self._wake = asyncio.Event()
        self._kick_ts = 0.0
        self._lock = asyncio.Lock()
        # () -> markets where the RH change is the auto trader's own trade: it reports those itself, so the
        # ⚡️ card stays out of Telegram (with $500 pieces it doubled every message). Errors are always sent.
        self.quiet_fn = None
        self.hold_until: dict[str, float] = {}   # sym -> no hedge orders before (a parallel Core leg is landing)

    # --- state ---------------------------------------------------------

    def _save(self) -> None:
        self.store.set("hedge_mode", self.mode)
        self.store.set("hedge_managed", ",".join(sorted(self.managed)))

    def _note(self, text: str) -> None:
        self.log.appendleft({"ts": time.time(), "text": text})
        log.info(text)

    def can_go_live(self) -> str | None:
        if not CORE_API_KEY or CORE_API_KEY_INDEX is None:
            return "немає API-ключа Core на сервері"
        if self.signer is None:
            return self.signer_error or "підписувач ще не готовий"
        return None

    async def set_mode(self, mode: str) -> str:
        if mode not in MODES:
            return "невідомий режим"
        if mode == "live":
            why = self.can_go_live()
            if why:
                return f"Не можу увімкнути live: {why}"
        self.mode = mode
        self.dry_offset.clear()
        self.paused.clear()
        self.failures.clear()
        self._save()
        self._note(f"режим → {mode}")
        self.kick()
        return f"Режим авто-хеджу: <b>{mode}</b>"

    def adopt(self, sym: str) -> str:
        sym = sym.upper()
        if sym not in self.symbols:
            return f"{sym}: немає на обох біржах"
        self.managed.add(sym)
        self.paused.discard(sym)
        self.failures.pop(sym, None)
        self._save()
        self.kick()
        return f"{sym}: тепер під авто-хеджем (Core вирівняється до −RH)"

    def release(self, sym: str) -> str:
        sym = sym.upper()
        self.managed.discard(sym)
        self._save()
        return f"{sym}: бот більше не чіпає цей ринок"

    def status(self) -> dict:
        return {
            "mode": self.mode,
            "live_ready": self.can_go_live() is None,
            "live_blocker": self.can_go_live(),
            "managed": sorted(self.managed),
            "paused": sorted(self.paused),
            "max_usd": self.cfg["max_notional_usd"],
            "slippage_pct": self.cfg["max_slippage_pct"],
            "log": list(self.log)[:20],
        }

    def kick(self, *_args) -> None:
        if not self._wake.is_set():
            self._kick_ts = time.time()     # when this wake-up was asked for (order latency in the logs)
        self._wake.set()

    # --- signer --------------------------------------------------------

    async def init_signer(self) -> None:
        if not CORE_API_KEY or CORE_API_KEY_INDEX is None:
            return
        try:
            import lighter  # official Lighter SDK, bundles the Go signer
            base = INSTANCES["core"]["rest"].removesuffix("/api/v1")
            client = lighter.SignerClient(
                url=base, account_index=self.core.account_index,
                api_private_keys={CORE_API_KEY_INDEX: CORE_API_KEY},
            )
            err = client.check_client()
            if err:
                raise RuntimeError(err)
            instrument(client)
            await warm_nonces(client)
            self.signer = client
            self._note("API-ключ Core перевірено, live доступний")
        except Exception as e:
            self.signer_error = f"ключ не пройшов перевірку: {e}"
            self._note(self.signer_error)
            if self.mode == "live":
                self.mode = "dry"
                self._save()
                await self.bot.send(f"⚠️ Авто-хедж переведено в dry: {self.signer_error}")

    # --- main loop -----------------------------------------------------

    def _fresh(self) -> bool:
        lim = self.cfg["max_data_age_sec"]
        now = time.time()
        return (self.rh.last_pos_ts and now - self.rh.last_pos_ts < lim
                and self.core.last_pos_ts and now - self.core.last_pos_ts < lim)

    def _rh_snapshot(self) -> dict[str, float]:
        return {s: self.rh.position_qty(s) for s in self.symbols}

    async def run(self) -> None:
        await self.init_signer()
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=2)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            try:
                async with self._lock:
                    await self._step()
            except Exception:
                log.exception("hedger step")

    async def _step(self) -> None:
        if not self._fresh():
            return
        snap = self._rh_snapshot()
        if self.last_rh is None:
            # first look after start: adopt markets that are already hedged, leave the rest alone
            self.last_rh = snap
            for sym, q in snap.items():
                if q and abs(self.core.position_qty(sym) + q) <= abs(q) * self.cfg["tolerance_pct"] / 100:
                    self.managed.add(sym)
            self._save()
            return
        for sym, q in snap.items():
            if q != self.last_rh.get(sym, 0.0) and sym not in self.managed:
                self.managed.add(sym)
                self._note(f"{sym}: RH змінився ({self.last_rh.get(sym, 0):g} → {q:g}), беру під хедж")
                self._save()
        self.last_rh = snap
        if self.mode == "off":
            return
        for sym in sorted(self.managed):
            if sym in self.paused:
                continue
            await self._reconcile(sym, snap.get(sym, 0.0))

    def _breaker(self) -> bool:
        now = time.time()
        while self.sent and now - self.sent[0] > 60:
            self.sent.popleft()
        return len(self.sent) >= self.cfg["max_orders_per_min"]

    async def _reconcile(self, sym: str, rh_qty: float) -> None:
        if time.time() < self.hold_until.get(sym, 0):
            return   # a parallel Core leg is landing: no order and no release until both fills show
        m = self.core.markets[sym]
        core_qty = self.core.position_qty(sym) + self.dry_offset.get(sym, 0.0)
        target = -rh_qty
        mid = self.core.mid(sym)
        if not mid:
            return
        cap_usd = self.cfg.get("max_notional_usd") or 0   # 0 = no cap: always hedge the full RH position
        if cap_usd and abs(target) > cap_usd / mid:
            target = math.copysign(cap_usd / mid, target)
            await self._alert_once(f"cap:{sym}", f"⚠️ {sym}: RH-позиція більша за ліміт {_usd(cap_usd)}, хеджую лише до ліміту")
        step = 10 ** -int(m["supported_size_decimals"])
        # round the Core leg away from zero: the full hedge boost needs Core ≥ RH in size
        target = math.copysign(math.ceil(abs(target) / step - 1e-9) * step, target) if target else 0.0
        diff = round((target - core_qty) / step) * step
        min_base = float(m.get("min_base_amount") or 0)
        min_quote = float(m.get("min_quote_amount") or 0)
        under = target and abs(core_qty) < abs(target) - step / 2 and (core_qty == 0 or (core_qty > 0) == (target > 0))
        if under and diff and (abs(diff) < min_base or abs(diff) * mid < min_quote):
            # a shortfall below the exchange minimum: top up with the smallest allowed order instead of
            # leaving the hedge short — Core ends up a hair larger than RH, which keeps the full boost
            need = max(min_base, min_quote * 1.02 / mid)
            diff = math.copysign(math.ceil(need / step - 1e-9) * step, diff)
        if abs(diff) < max(min_base, step) or abs(diff) * mid < min_quote:
            if not rh_qty and not core_qty and sym in self.managed:
                self.managed.discard(sym)   # both flat: done with this market
                self.dry_offset.pop(sym, None)
                self._save()
            self.inflight.pop(sym, None)
            self.failures.pop(sym, None)
            return
        sent_at = self.inflight.get(sym)
        if sent_at and time.time() - sent_at < self.cfg["fill_wait_sec"]:
            return   # wait for the previous order to show up in the position
        if sent_at:   # waited and the position still differs → that attempt failed; never give up
            self.failures[sym] = self.failures.get(sym, 0) + 1
            self.inflight.pop(sym, None)
            if self.failures[sym] >= self.cfg["max_failures"]:
                why = self.last_error.get(sym) or "ордер не виконався (тонкий стакан чи ціна втекла)"
                await self._alert_once(f"stuck:{sym}", f"🚨 <b>НЕ ВДАЄТЬСЯ ЗАХЕДЖУВАТИ · {esc(sym)}</b>\n"
                                       f"Спроба {self.failures[sym]}: Core {core_qty:g}, ціль {target:g}.\n"
                                       f"Причина: {esc(why)[:200]}\nПродовжую пробувати з більшим прослизанням. "
                                       f"Якщо бракує маржі на Core — поповніть Core або зменшіть RH.", minutes=5)
        if self._breaker():   # runaway-loop guard: pause briefly, never switch hedging off
            await self._alert_once("breaker", "⚠️ Дуже багато ордерів за хвилину — авто-хедж робить паузу 20 с і продовжує.", minutes=5)
            self.inflight[sym] = time.time() + 20 - self.cfg["fill_wait_sec"]
            return
        await self._order(sym, diff, core_qty, target, mid, self.failures.get(sym, 0))

    async def _alert_once(self, key: str, text: str, minutes: float = 30) -> None:
        if not hasattr(self, "_alerted"):
            self._alerted = {}
        if time.time() - self._alerted.get(key, 0) > minutes * 60:
            self._alerted[key] = time.time()
            await self.bot.send(text)

    async def _order(self, sym: str, diff: float, core_qty: float, target: float, mid: float, attempt: int = 0) -> None:
        m = self.core.markets[sym]
        is_buy = diff > 0
        qty = abs(diff)
        book = self.core.books.get(sym)
        bb, ba = book.best() if book else (None, None)
        ref = (ba if is_buy else bb) or mid
        # widen the price limit on every failed attempt so a thin or fast book still gets hedged
        slip = min(self.cfg["max_slippage_pct"] * (1 + attempt), self.cfg.get("max_slippage_cap_pct", 2.0)) / 100
        limit = ref * (1 + slip) if is_buy else ref * (1 - slip)
        vwap = self.core.fill(sym, "buy" if is_buy else "sell", qty)
        reduce_only = core_qty != 0 and (core_qty > 0) != is_buy and qty <= abs(core_qty) + 1e-12
        side = "купити" if is_buy else "продати"
        what = (f"{sym}: {side} {qty:g} на Core (≈{_usd(qty * mid)}), Core {core_qty:g} → {target:g}, "
                f"ліміт {limit:.6g}{', очікувана ціна ' + format(vwap, '.6g') if vwap else ''}")

        def card(head: str, extra: str = "") -> str:
            rh_leg = "немає" if not target else f"{'шорт' if target > 0 else 'лонг'} {abs(target):g}"
            return (f"{head} · {esc(sym)}</b>\n"
                    f"Core: <b>{side} {qty:g}</b> ≈ {_usd(qty * mid)}{' · закриття' if reduce_only else ''}\n"
                    f"Позиція Core {core_qty:g} → {target:g} (RH: {rh_leg})\n"
                    f"Ліміт {limit:.6g}" + (f" · очікувана ціна {vwap:.6g}" if vwap else "") + extra)

        self.inflight[sym] = time.time()
        self.sent.append(time.time())
        if self.mode == "dry":
            self.dry_offset[sym] = self.dry_offset.get(sym, 0.0) + diff
            self._note("DRY " + what)
            await self.bot.send(card("🧪 <b>DRY"))
            self.inflight.pop(sym, None)
            return
        size_dec, price_dec = int(m["supported_size_decimals"]), int(m["supported_price_decimals"])
        coi = int(time.time() * 1000) % (1 << 47)
        woke_ms = (time.time() - self._kick_ts) * 1000 if self._kick_ts else -1
        clock = OrderClock(self.signer)
        try:
            with clock:
                _tx, resp, err = await self.signer.create_order(
                    market_index=m["market_id"], client_order_index=coi,
                    base_amount=int(round(qty * 10 ** size_dec)),
                    price=int(round(limit * 10 ** price_dec)),
                    is_ask=not is_buy,
                    order_type=self.signer.ORDER_TYPE_MARKET,
                    time_in_force=self.signer.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
                    reduce_only=reduce_only,
                    order_expiry=self.signer.DEFAULT_IOC_EXPIRY,
                )
        except Exception as e:
            err = str(e)
        log.info("timing %s: wake→order %.0f ms · %s", sym, woke_ms, clock)
        if not err and resp is not None and getattr(resp, "code", 200) != 200:
            err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        self.last_error[sym] = err
        if err:
            self._note(f"ПОМИЛКА {what}: {err}")
            await self.bot.send(card("⚠️ <b>ОРДЕР НЕ ПРИЙНЯТО", f"\n<code>{esc(err)[:300]}</code>"))
            return
        self._note("LIVE " + what)
        try:
            quiet = bool(self.quiet_fn) and sym in self.quiet_fn()
        except Exception:
            quiet = False
        if not quiet:   # a trade made by hand: one line
            await self.bot.send(f"⚡️ Хедж {esc(sym)}: Core {side} {qty:g} (≈{_usd(qty * mid)})"
                                + (" · закриття" if reduce_only else ""))

    async def fire(self, sym: str, is_buy: bool, qty: float, limit: float, reduce_only: bool = False,
                   wait_sec: float = 1.5) -> str | None:
        """The auto trader's Core leg, sent together with its RH order instead of after the RH fill (the
        hedge then lands ~0.6 s sooner, before Core follows a move). The market is managed from now on, so
        the usual reconcile puts any mismatch right: RH missed or filled part → Core is trimmed back to −RH;
        the Core IOC missed → after wait_sec the Hedger hedges at market as before. None if sent."""
        if self.mode != "live" or self.signer is None or sym in self.paused:
            return "хедж не live"
        m = self.core.markets[sym]
        step = 10 ** -int(m["supported_size_decimals"])
        # an opening leg rounds up (Core ≥ RH keeps the full hedge boost), a closing one to the nearest lot
        q = (round(qty / step) if reduce_only else math.ceil(qty / step - 1e-9)) * step
        if q <= 0:
            return "розмір 0"
        self.managed.add(sym)
        self._save()
        # no reconcile until both fills can show: a match seen before the Core fill lands must not count
        self.hold_until[sym] = time.time() + wait_sec + 2
        self.sent.append(time.time())
        size_dec, price_dec = int(m["supported_size_decimals"]), int(m["supported_price_decimals"])
        x = limit * 10 ** price_dec
        price = math.floor(x + 1e-6) if is_buy else math.ceil(x - 1e-6)   # never past the limit asked
        clock = OrderClock(self.signer)
        try:
            with clock:
                _tx, resp, err = await self.signer.create_order(
                    market_index=m["market_id"], client_order_index=int(time.time() * 1000) % (1 << 47),
                    base_amount=int(round(q * 10 ** size_dec)), price=price, is_ask=not is_buy,
                    order_type=self.signer.ORDER_TYPE_MARKET,
                    time_in_force=self.signer.ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL,
                    reduce_only=reduce_only, order_expiry=self.signer.DEFAULT_IOC_EXPIRY)
        except Exception as e:
            err = str(e)
        if not err and resp is not None and getattr(resp, "code", 200) != 200:
            err = f"код {resp.code}: {getattr(resp, 'message', '')}"
        if err:
            self.hold_until.pop(sym, None)        # nothing went out: hedge the usual way
            self.last_error[sym] = err
            log.warning("parallel Core %s failed: %s", sym, err)
            return err
        self.hold_until[sym] = time.time() + wait_sec   # counted from the order being accepted
        log.info("parallel Core %s: %s %g @≤%g%s · %s", sym, "buy" if is_buy else "sell", q, limit,
                 " reduce-only" if reduce_only else "", clock)
        return None
