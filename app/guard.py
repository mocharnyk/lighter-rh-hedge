"""Liquidation guard for manual positions — a separate function, independent of the auto trader.

Every couple of seconds: for each hedged pair the auto trader does not own, if either leg is within
close_pct of liquidation (the exchange's own liquidation prices), close the whole RH leg with a
reduce-only market order through the RH API key; the Hedger then closes Core. Retries every 15 s while
the danger lasts. If it cannot send (no key, hedger not live, stale data) it alerts loudly instead.
On/off: /guard on · /guard off (stored); thresholds in config "guard".
"""
import asyncio
import logging
import time

from .settings import CONFIG
from .telegram import esc

log = logging.getLogger("guard")

DEFAULTS = {"close_pct": 5, "slippage_pct": 1.0, "tick_sec": 2, "retry_sec": 15}


def cfg() -> dict:
    return {**DEFAULTS, **CONFIG.get("guard", {})}


class LiqGuard:
    def __init__(self, store, bot, orders, pairs_fn, hedger_fn=lambda: None, owned_fn=lambda: set()):
        self.store, self.bot, self.orders = store, bot, orders
        self.pairs_fn, self.hedger_fn, self.owned_fn = pairs_fn, hedger_fn, owned_fn
        self.sent: dict[str, float] = {}
        self.events: list[dict] = []

    @property
    def on(self) -> bool:
        return self.store.get("guard_on", "1") == "1"

    def blocker(self) -> str | None:
        why = self.orders.ready()
        if why:
            return why
        h = self.hedger_fn()
        if h is None or h.mode != "live":
            return "авто-хедж Core не в live (/live): Core не закриється"
        return None

    def set_on(self, on: bool) -> str:
        self.store.set("guard_on", "1" if on else "0")
        return self.status_text()

    def status(self) -> dict:
        return {"on": self.on, "close_pct": cfg()["close_pct"], "blocker": self.blocker(), "events": self.events[-10:]}

    def status_text(self) -> str:
        c = cfg()
        lines = [f"🛡 <b>ЗАХИСТ ВІД ЛІКВІДАЦІЇ</b> · {'увімкнено' if self.on else 'вимкнено'}",
                 f"Ваші позиції закриваються, коли будь-яка нога ближче {c['close_pct']:g}% до ліквідації "
                 f"(RH через API, Core — авто-хедж). Позиції авто-трейдера мають свій захист."]
        why = self.blocker()
        if self.on and why:
            lines.append(f"⚠️ Зараз не зможе закрити: {esc(why)}")
        for p in self.pairs_fn():
            if p["sym"] in self.owned_fn() or not (p.get("rh") or {}).get("qty"):
                continue
            d = [v for v in (p.get("liq_dist_rh_pct"), p.get("liq_dist_core_pct")) if v is not None]
            if d:
                lines.append(f"• {esc(p['sym'])}: до ліквідації RH {p.get('liq_dist_rh_pct') or 0:.1f}% · "
                             f"Core {p.get('liq_dist_core_pct') or 0:.1f}%")
        lines.append("/guard on · /guard off")
        return "\n".join(lines)

    async def check(self, now: float | None = None) -> None:
        if not self.on:
            return
        now = now or time.time()
        c = cfg()
        owned = self.owned_fn()
        for p in self.pairs_fn():
            sym, leg = p["sym"], p.get("rh") or {}
            if sym in owned or not leg.get("qty"):
                continue
            dists = {k: v for k, v in (("RH", p.get("liq_dist_rh_pct")), ("Core", p.get("liq_dist_core_pct"))) if v is not None}
            if not dists or min(dists.values()) > c["close_pct"]:
                continue
            if now - self.sent.get(sym, 0) < c["retry_sec"]:
                continue
            self.sent[sym] = now
            which, dist = min(dists.items(), key=lambda kv: kv[1])
            qty = abs(leg["qty"])
            err = self.blocker() or await self.orders.place(sym, is_buy=leg["qty"] < 0, qty=qty, reduce_only=True,
                                                            slip_pct=c["slippage_pct"])
            self.events.append({"ts": now, "sym": sym, "leg": which, "dist": dist, "error": err})
            del self.events[:-50]
            if err:
                await self.bot.send(f"🚨 <b>{esc(sym)}: {which} за {dist:.1f}% до ліквідації</b>\n"
                                    f"Захист не може закрити автоматично: {esc(err)[:200]}\n<b>Закрийте позицію вручну!</b>")
                continue
            await self.bot.send(f"🛡 <b>ЗАХИСТ ВІД ЛІКВІДАЦІЇ · {esc(sym)}</b>\n"
                                f"{which} за {dist:.1f}% до ліквідації (поріг {c['close_pct']:g}%).\n"
                                f"Закриваю вашу позицію: {'купую' if leg['qty'] < 0 else 'продаю'} {qty:g} на RH через API "
                                f"(лише зменшення), Core закриє авто-хедж. Можливий невеликий мінус від спреду.")
            log.warning("guard: closing %s, %s %.1f%% from liquidation", sym, which, dist)

    async def close_manual(self, sym: str, now: float | None = None) -> str | None:
        """Close a manual pair by hand (dashboard button): the whole RH leg, reduce-only market IOC at the
        auto trader's slippage; the Hedger then closes Core. None if sent, else why not."""
        now = now or time.time()
        if sym in self.owned_fn():
            return "це позиція бота — закривай кнопкою бота"
        p = next((x for x in self.pairs_fn() if x["sym"] == sym), None)
        leg = (p or {}).get("rh") or {}
        if not leg.get("qty"):
            return "на RH немає позиції (Core докриє авто-хедж)"
        why = self.blocker()
        if why:
            return why
        # Core must really follow: a live signer, the Hedger already watching RH, fresh Core data and books
        h = self.hedger_fn()
        if h.can_go_live():
            return f"авто-хедж Core не готовий ({h.can_go_live()}): Core лишився б без хеджу"
        if h.last_rh is None:
            return "авто-хедж Core ще не стартував: спробуй за хвилину"
        if sym in h.paused:
            return "авто-хедж Core на паузі для цього ринку: Core лишився б без хеджу"
        if now - (h.core.last_pos_ts or 0) > 20:
            return "дані акаунта Core застаріли: Core лишився б без хеджу"
        lim, wall = CONFIG.get("auto", {}).get("max_book_age_sec", 10), time.time()
        for name, inst in (("RH", h.rh), ("Core", h.core)):
            b = inst.books.get(sym)
            if not b or not getattr(b, "ts", 0) or wall - b.ts > lim:
                return f"{name}: стакан {sym} застарів — біржа не відповідає, спробуй пізніше"
        if now - self.sent.get(sym, 0) < cfg()["retry_sec"]:
            return "вже закривається"
        ac = CONFIG.get("auto", {})
        if self.orders.count_last_hour() >= ac.get("live_max_orders_per_hour", 150):
            return "ліміт ордерів на годину"
        rq = h.rh.position_qty(sym)   # live RH size (after a partial fill the pairs list may lag)
        if not rq:
            return "на RH немає позиції (Core докриє авто-хедж)"
        self.sent[sym] = now
        qty = abs(rq)
        err = await self.orders.place(sym, is_buy=rq < 0, qty=qty, reduce_only=True,
                                      slip_pct=ac.get("live_slippage_pct", cfg()["slippage_pct"]))
        self.events.append({"ts": now, "sym": sym, "leg": "вручну", "dist": None, "error": err})
        del self.events[:-50]
        if err:
            self.sent.pop(sym, None)
            return err
        # place() reads the RH position back before it returns: an IOC that met no price filled nothing
        left = abs(h.rh.position_qty(sym))
        if left >= qty * 0.999:
            self.sent.pop(sym, None)
            return ("за 3 с виконання не видно (ціна могла втекти за межу) — глянь позицію; "
                    "натиснути ще раз безпечно: ордер лише зменшує")
        part = f"\nЧастково: на RH лишилось {left:g} — натисни ще раз, щоб докрити." if left > 1e-12 else ""
        if part:
            self.sent.pop(sym, None)
        await self.bot.send(f"✋ <b>{esc(sym)}: закриваю ручну позицію з дашборду</b>\n"
                            f"{'Купую' if rq < 0 else 'Продаю'} {qty - left:g} на RH через API (лише зменшення), "
                            f"Core закриє авто-хедж.{part}")
        log.info("manual close %s from the dashboard, %g left", sym, left)
        return None

    async def run(self) -> None:
        await asyncio.sleep(20)
        while True:
            try:
                await self.check()
            except Exception:
                log.exception("guard")
            await asyncio.sleep(cfg()["tick_sec"])
