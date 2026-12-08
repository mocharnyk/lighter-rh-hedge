"""Limit (maker) exit on RH — a test on one position at a time.

An exit in plus normally sells RH into the bid (and buys Core at the ask). RH books are wider than Core's,
so here the RH leg rests as a post-only reduce-only limit one tick inside the ask (at the ask when the book
is one tick wide); the Hedger mirrors every RH fill on Core as it lands, partial ones too.

While it rests (checked every tick):
  * fully filled                      → the cycle is booked as usual (exact result from the fills later);
  * the exit is no longer in plus     → cancelled, the position (what is left of it) is held;
  * stop / liquidation guard          → cancelled, closed by the usual market order at once;
  * maker_exit_wait_sec passed        → cancelled; still in plus → the rest leaves by the usual order;
  * the best price moved              → re-placed at the new top (at most maker_exit_max_orders orders).
Every attempt is valued from our real fills: what RH gained over the bid at the start, and what Core cost
over its price at the start (the hedge comes later than with a market exit)."""
import json
import logging
import time

from . import engine
from .telegram import esc, usd

log = logging.getLogger("maker")

PLUS_EXITS = ("коло в плюс", "довго в позиції, коло майже в 0")


class MakerExit:
    def __init__(self, at):
        self.at = at
        self.active: dict[str, dict] = json.loads(at.store.get("auto_maker", "{}") or "{}")
        self.review: list[dict] = []
        self.last_done: dict[str, float] = {}
        self.stats = json.loads(at.store.get("auto_maker_stats", "{}") or "{}") or \
            {"n": 0, "full": 0, "part": 0, "none": 0, "rh_gain": 0.0, "core_cost": 0.0}
        self._restored = not self.active

    def _save(self) -> None:
        self.at.store.set("auto_maker", json.dumps(self.active))
        self.at.store.set("auto_maker_stats", json.dumps(self.stats))

    # --- when -------------------------------------------------------------------------------------

    def wants(self, p: dict, reason: str, c: dict, now: float) -> bool:
        o = self.at.orders
        return bool(c.get("maker_exit_on") and p.get("live") and reason in PLUS_EXITS
                    and p["sym"] in c.get("maker_exit_symbols", []) and p["sym"] not in self.active
                    and len(self.active) < c.get("maker_exit_max", 1)
                    and now - self.last_done.get(p["sym"], 0) >= c.get("maker_exit_cooldown_sec", 120)
                    and o is not None and o.ready() is None and hasattr(o, "place_maker"))

    def price(self, sym: str, is_buy: bool, c: dict):
        """(limit price, best bid, best ask): improve_ticks inside the far side, never crossing the book."""
        book = self.at.rh.books.get(sym)
        bb, ba = book.best() if book else (None, None)
        if not bb or not ba:
            return None, bb, ba
        tick = 10 ** -int(self.at.rh.markets[sym]["supported_price_decimals"])
        k = c.get("maker_exit_improve_ticks", 1)
        if is_buy:                                 # closing a short RH leg: just above the bid
            px = bb + k * tick
            if px >= ba - tick / 2:
                px = bb
        else:                                      # closing a long RH leg: just under the ask
            px = ba - k * tick
            if px <= bb + tick / 2:
                px = ba
        return round(px / tick) * tick, bb, ba

    def _moved(self, sym: str, m: dict) -> float:
        return abs(self.at.rh.position_qty(sym) - m["rh_before"])

    async def _refresh(self) -> None:
        refresh = getattr(self.at.rh, "refresh_account", None)
        if refresh:
            try:
                await refresh()
            except Exception as e:
                log.warning("maker: account refresh: %s", e)

    # --- start / step / finish ---------------------------------------------------------------------

    async def start(self, p: dict, reason: str, v: dict, now: float, c: dict) -> bool:
        """Put the RH exit on the book. False → the caller exits the usual way."""
        from .autotrader import sides
        sym = p["sym"]
        is_buy = sides(p["direction"], False)[0] == "buy"
        step = 10 ** -int(self.at.rh.markets[sym]["supported_size_decimals"])
        qty = round(sum(x["qty"] for x in p["chunks"]) / step) * step
        px, bb, ba = self.price(sym, is_buy, c)
        cb = self.at.core.books.get(sym)
        cbb, cba = cb.best() if cb else (None, None)
        if px is None or not cbb or not cba or qty <= 0:
            return False
        before = self.at.rh.position_qty(sym)
        err, coi = await self.at.orders.place_maker(sym, is_buy, qty, px)
        if err:
            log.info("maker %s: not placed (%s), usual exit", sym, err)
            self.last_done[sym] = now
            return False
        self.active[sym] = {"coi": coi, "price": px, "is_buy": is_buy, "qty": qty, "rh_before": before, "ts": now,
                            "placed": now, "reason": reason, "signal_usd": v.get("if_closed_usd"), "bad": 0,
                            "orders": 1, "rh_ref": ba if is_buy else bb, "co_ref": cbb if is_buy else cba,
                            "bb": bb, "ba": ba}
        self._save()
        log.info("maker %s: exit %s rests %s %g @%g (RH %g/%g, Core %g/%g)", sym, reason, "buy" if is_buy else "sell",
                 qty, px, bb, ba, cbb, cba)
        return True

    async def step(self, p: dict, v: dict, now: float, c: dict) -> None:
        sym = p["sym"]
        m = self.active[sym]
        if self._moved(sym, m) >= m["qty"] * 0.98:
            await self.finish(p, m, now, "виконано")
            return
        liq = v.get("liq_pct") is not None and v["liq_pct"] <= c["liq_close_pct"]
        stop = v.get("if_closed_usd") is not None and v["if_closed_usd"] <= -self.at.stop_for(v["usd"], c)
        if liq or stop:
            await self.finish(p, m, now, "стоп/захист — закриваю ринковим")
            if sym in self.at.positions:
                await self.at.close(self.at.positions[sym], "захист від ліквідації" if liq else "стоп", now,
                                    signal_usd=v.get("if_closed_usd"))
            return
        held = now - p["opened"]
        target = self.at._target_usd(v["usd"], c, held, self.at.quick_ok(p, held, c))
        ok = v.get("if_closed_usd") is not None and v["if_closed_usd"] >= target
        m["bad"] = 0 if ok else m["bad"] + 1
        if m["bad"] >= 2:                           # two ticks in a row (~6 s): not a blip
            await self.finish(p, m, now, "вихід уже не в плюс — тримаю позицію")
            return
        if now - m["ts"] >= c.get("maker_exit_wait_sec", 20):
            await self.finish(p, m, now, "час вийшов" + (" — решту ринковим" if ok else ""))
            if ok and sym in self.at.positions:
                await self.at.close(self.at.positions[sym], m["reason"], now, signal_usd=v.get("if_closed_usd"))
            return
        if now - m["placed"] < 1:
            return
        want, _, _ = self.price(sym, m["is_buy"], c)
        try:
            resting = await self.at.orders.active_order(sym, m["coi"], m["price"], m["is_buy"])
        except Exception as e:
            log.warning("maker %s: active orders: %s", sym, e)
            return
        if resting is None:
            # filled, or the exchange dropped it (post-only would have crossed): never place blind on top of
            # an order we cannot see — end the test here, the usual exit takes over on the next signal
            await self._refresh()
            await self.finish(p, m, now, "виконано" if self._moved(sym, m) >= m["qty"] * 0.98
                              else "лімітки немає на книзі (біржа зняла post-only)")
            return
        tick = 10 ** -int(self.at.rh.markets[sym]["supported_price_decimals"])
        if not want or abs(want - m["price"]) < tick / 2:
            return
        if m["orders"] >= c.get("maker_exit_max_orders", 10):
            return
        if await self.at.orders.cancel_maker(sym, m["coi"], m["price"], m["is_buy"]):
            return                                   # cancel failed: try again next tick
        await self._refresh()
        left = m["qty"] - self._moved(sym, m)
        if left <= m["qty"] * 0.02:
            await self.finish(p, m, now, "виконано")
            return
        err, coi = await self.at.orders.place_maker(sym, m["is_buy"], left, want)
        if err:
            await self.finish(p, m, now, f"ордер не прийнято ({err[:80]})")
            return
        m.update(coi=coi, price=want, placed=now, orders=m["orders"] + 1)
        self._save()

    async def finish(self, p: dict, m: dict, now: float, why: str) -> None:
        """Take the order off the book and book what it filled."""
        from .autotrader import cash_of, sides
        sym = p["sym"]
        for _ in range(2):
            if not await self.at.orders.cancel_maker(sym, m["coi"], m["price"], m["is_buy"]):
                break
        await self._refresh()
        moved = min(self._moved(sym, m), m["qty"])
        self.active.pop(sym, None)
        self.last_done[sym] = now
        self._save()
        held = sum(x["qty"] for x in p["chunks"])
        frac = moved / m["qty"] if m["qty"] else 0.0
        if frac >= 0.98:
            a = {"kind": "close", "sym": sym, "direction": p["direction"], "ts": m["ts"], "qty": held,
                 "reason": m["reason"], "live": True, "signal_usd": m["signal_usd"]}
            s_rh, s_co = sides(p["direction"], False)
            a["rh"] = self.at._real_px("rh", sym, m["ts"]) or m["price"]
            a["core"] = self.at.core.fill(sym, s_co, held) or self.at.core.mid(sym)
            cash = cash_of(p["direction"], False, a["rh"], a["core"], held, engine._fees(self.at.rh, self.at.core, sym))
            await self.at._closed(a, cash, now)
        elif moved > 1e-12:
            await self.at._partial_exit(sym, {"signal_usd": m["signal_usd"], "reason": m["reason"]}, moved, now,
                                        how="Лімітка на RH виконалась частково", pause=False)
        log.info("maker %s: %s · filled %.0f%% in %.0f s · %d order(s)", sym, why, frac * 100, now - m["ts"], m["orders"])
        self.review.append({"sym": sym, "t0": m["ts"], "t1": now, "is_buy": m["is_buy"], "qty": moved, "frac": frac,
                            "why": why, "orders": m["orders"], "rh_ref": m["rh_ref"], "co_ref": m["co_ref"],
                            "due": now + 15})

    async def close_now(self, p: dict, now: float) -> bool:
        """Another rule closes this position: take the limit off first. True if nothing is left to close."""
        m = self.active.get(p["sym"])
        if m:
            await self.finish(p, m, now, "закриття іншим правилом")
        return p["sym"] not in self.at.positions

    # --- every tick: restore after a restart, value finished attempts ------------------------------

    async def tick(self, now: float) -> None:
        if not self._restored and self.at.orders is not None and self.at.orders.ready() is None:
            self._restored = True
            for sym, m in list(self.active.items()):
                p = self.at.positions.get(sym)
                if p:
                    await self.finish(p, m, now, "рестарт бота")
                else:
                    await self.at.orders.cancel_maker(sym, m["coi"], m["price"], m["is_buy"])
                    self.active.pop(sym, None)
            self._save()
        keep = []
        for r in self.review:
            if now < r["due"]:
                keep.append(r)
                continue
            await self._report(r)
        self.review = keep

    async def _report(self, r: dict) -> None:
        sym, sell_rh = r["sym"], not r["is_buy"]
        fs = self.at._fills(sym, r["t0"] - 2, r["t1"] + 15)
        rh = [f for f in fs if f["inst"] == "rh" and f["side"] == ("sell" if sell_rh else "buy")
              and f["ts"] / 1000 >= r["t0"] - 0.5
              and (not f.get("taker") or f["ts"] / 1000 <= r["t1"])]   # a fallback market exit comes after t1
        q_rh = sum(f["size"] for f in rh)
        rh_gain = sum(((f["price"] - r["rh_ref"]) if sell_rh else (r["rh_ref"] - f["price"])) * f["size"] for f in rh)
        # the Core hedge of these fills: the earliest Core trades the other way, up to the same size
        core_side = "buy" if sell_rh else "sell"
        need, core_cost = q_rh, 0.0
        for f in sorted((f for f in fs if f["inst"] == "core" and f["side"] == core_side), key=lambda f: f["ts"]):
            if need <= 1e-12:
                break
            q = min(need, f["size"])
            core_cost += ((f["price"] - r["co_ref"]) if core_side == "buy" else (r["co_ref"] - f["price"])) * q
            need -= q
        s = self.stats
        s["n"] += 1
        s["full" if r["frac"] >= 0.98 else "part" if q_rh > 0 else "none"] += 1
        s["rh_gain"] += rh_gain
        s["core_cost"] += core_cost
        self._save()
        net = rh_gain - core_cost
        done = "повністю" if r["frac"] >= 0.98 else f"{r['frac'] * 100:.0f}%" if q_rh > 0 else "не виконалось"
        log.info("maker %s result: %s · RH %+.3f vs the bid · Core %+.3f · net %+.3f", sym, done, rh_gain, -core_cost, net)
        await self.at.bot.send(
            f"🧪 <b>Лімітний вихід</b> · {esc(sym)} · {esc(r['why'])}\n"
            f"Виконано: {done} за {r['t1'] - r['t0']:.0f} с · ордерів {r['orders']}\n"
            + (f"RH: {usd(rh_gain)} проти продажу в бід · Core: {usd(-core_cost)} (рух поки чекали + хедж) · "
               f"разом <b>{usd(net)}</b>\n" if q_rh > 0 else "")
            + f"Тест: {s['n']} спроб (повністю {s['full']}, частково {s['part']}, без виконання {s['none']}) · "
              f"разом {usd(s['rh_gain'] - s['core_cost'])}")

    def snapshot(self) -> dict:
        return {**self.stats, "net": self.stats["rh_gain"] - self.stats["core_cost"],
                "active": [{"sym": s, "price": m["price"], "since": m["ts"], "orders": m["orders"]}
                           for s, m in self.active.items()]}
