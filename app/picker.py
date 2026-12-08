"""Pick the best boosted market to enter now, and nudge exits, re-entries and risk.

Universe: this week's earnings-boost markets in their hedge-boost direction.
Per market: round-trip cost now (books both ways + real fees + funding over the hold), the
expected result if the spread returns to its median, and the historical odds of breaking even
within the planned hold (see odds.py). Eligible = odds, expectation, Premium share and depth
all pass; the best one is ranked by odds, then expectation.
"""
import asyncio
import logging
import time

from .engine import ZONES, cap_bps
from .odds import reversion_odds
from .settings import CONFIG
from .telegram import bps, esc, held_line, link_button, usd

log = logging.getLogger("picker")


def _cfg():
    return CONFIG["picker"]


class Picker:
    def __init__(self, rh, core, store, boosts, bot, journal, scanner_fn):
        self.rh, self.core, self.store, self.boosts, self.bot, self.journal = rh, core, store, boosts, bot, journal
        self.scanner_fn = scanner_fn
        self.rows: list[dict] = []
        self.ts = 0.0
        self.last: dict[str, float] = {}
        self.streak: dict[str, int] = {}       # consecutive runs in the entry zone
        self.exit_streak: dict[str, int] = {}  # consecutive runs in the exit zone (held positions)

    def _due(self, *keys_minutes) -> bool:
        """_due(key, min, key2, min2, …): true (and marks all keys) only if every cooldown has passed."""
        pairs = list(zip(keys_minutes[::2], keys_minutes[1::2]))
        now = time.time()
        if all(now - self.last.get(k, 0) >= m * 60 for k, m in pairs):
            for k, _ in pairs:
                self.last[k] = now
            return True
        return False

    # --- ranking ---------------------------------------------------------

    async def compute(self) -> list[dict]:
        c = _cfg()
        size = CONFIG["default_size_usd"]
        hold_h = c["hold_hours"]
        rows_by = {r["sym"]: r for r in self.scanner_fn(size, ZONES["window_hours"])}
        out = []
        for sym in self.boosts.this_week():
            r = rows_by.get(sym)
            if not r or r.get("now_rt_bps") is None:
                continue
            d = 1 if r["direction"] == "short_rh" else -1
            fund_bps = (r["funding_day_usd"] or 0) / size * 1e4 * hold_h / 24
            cost = -r["now_rt_bps"] - fund_bps          # what the spread must give back to break even
            ts, s = self.store.window(sym, 7 * 24)
            hist = (list(ts), [v * 1e4 for v in s])       # copy: the sampler keeps appending
            odds = await asyncio.to_thread(reversion_odds, hist[0], hist[1], d, r["spread_bps"], cost, int(hold_h * 3600))
            prem = (self.boosts.premium.get(sym) or {}).get("pct")
            rep = self.boosts.report_info(sym) or {}
            reasons = []
            p = (odds or {}).get("p")
            if p is None:
                reasons.append("мало історії")
            elif p < c["min_odds"]:
                reasons.append(f"шанс {p * 100:.0f}% < {c['min_odds'] * 100:.0f}%")
            if r["expected_bps"] is None or r["expected_bps"] < c["min_expected_bps"]:
                reasons.append(f"очікування {bps(r['expected_bps'])}")
            if prem is not None and prem < c["min_premium_pct"]:
                reasons.append(f"Premium {prem:.0f}%")
            if r["depth_usd"] < size:
                reasons.append("тонкий стакан")
            out.append({
                "sym": sym, "dir_label": r["dir_label"], "signal": r["signal"],
                "entry_bps": r["entry_bps"], "cost_bps": cost, "expected_bps": r["expected_bps"],
                "expected_usd": r["expected_usd"], "max_usd": r.get("max_usd"), "pct": r["pct"], "funding_day_usd": r["funding_day_usd"],
                "odds": p, "median_min": (odds or {}).get("median_min"), "samples": (odds or {}).get("samples"),
                "premium_pct": prem, "report": rep or None, "eligible": not reasons, "reasons": reasons,
            })
        # a zone counts only once it holds for consecutive runs (a one-second spike is not a signal)
        for x in out:
            in_zone = x["pct"] is not None and x["pct"] >= 1 - ZONES["zone_q"]
            self.streak[x["sym"]] = self.streak.get(x["sym"], 0) + 1 if in_zone else 0
            x["zone_runs"] = self.streak[x["sym"]]
        out.sort(key=lambda x: (not x["eligible"], -(x["odds"] or 0), -(x["expected_bps"] or -1e9)))
        if out and out[0]["eligible"]:
            out[0]["best"] = True
        self.rows, self.ts = out, time.time()
        return out

    def _report_note(self, sym: str) -> str:
        """How far the entry is from this week's report, so the call is the trader's."""
        ts_fn = getattr(self.boosts, "report_ts", None)
        ts = ts_fn(sym) if ts_fn else None
        if ts is None:
            return ""
        dt_s = time.time() - ts
        if not -48 * 3600 < dt_s < 48 * 3600:
            return ""
        h, m = divmod(int(abs(dt_s)) // 60, 60)
        return f"\n\n📊 Звіт через {h}г{m:02d}хв" if dt_s < 0 else f"\n\n📊 Після звіту минуло {h}г{m:02d}хв"

    def best(self, exclude=()) -> dict | None:
        return next((r for r in self.rows if r["eligible"] and r["sym"] not in exclude), None)

    def good(self, exclude=()) -> dict | None:
        """A cheaper-than-usual moment: spread in the entry zone (the same zone as on the chart) for
        consecutive runs, acceptable expected cost, Premium and depth fine. Ranked by odds, then expectation."""
        c = _cfg()
        runs = ZONES["confirm_runs"]
        cap = cap_bps()   # the cycle may cost at most this much (bps of the leg, at any size)
        ok = [r for r in self.rows if r["sym"] not in exclude and r["pct"] is not None and r["pct"] >= 1 - ZONES["zone_q"]
              and r.get("zone_runs", runs) >= runs
              and r["expected_bps"] is not None and r["expected_bps"] >= max(c["good_min_expected_bps"], -cap)
              and (r["premium_pct"] is None or r["premium_pct"] >= c["min_premium_pct"])
              and "тонкий стакан" not in r["reasons"]]
        return max(ok, key=lambda r: ((r.get("odds") or 0), r["expected_bps"]), default=None)

    # --- alerts ----------------------------------------------------------

    def _entry_text(self, r: dict, head: str) -> str:
        size = CONFIG["default_size_usd"]
        warn = self._report_note(r["sym"])
        t = f" · медіанно {r['median_min']:.0f} хв" if r.get("median_min") else ""
        prem = "" if r["premium_pct"] is None else f"\nPremium на RH {r['premium_pct']:.0f}%"
        odds = "" if r.get("odds") is None else \
            f"\nВийти в 0 за {_cfg()['hold_hours']:g}г: історично <b>{r['odds'] * 100:.0f}%</b> випадків{t}"
        per10k = None if r["expected_usd"] is None else r["expected_usd"] / (4 * size) * 1e4
        mx = r.get("max_usd")
        room = "" if mx is None else (
            f"📏 По стакану можна до <b>{usd(mx, False)}</b> на ногу (коло ≤ {cap_bps():g} bps)\n" if mx > 0
            else f"📏 Стакан не тримає коло ≤ {cap_bps():g} bps навіть на $250\n")
        return (f"{head} · {esc(r['sym'])}</b>  <i>2.5x · 📊 звіт тижня</i>\n"
                f"{esc(r['dir_label'])} · на {usd(size, False)} на ногу\n\n"
                f"💸 Коло коштуватиме ≈ <b>{usd(r['expected_usd'])}</b> ({bps(r['expected_bps'])}) · {usd(per10k)} на $10k\n"
                f"{room}"
                f"Спред у зоні входу: кращий за <b>{r['pct'] * 100:.0f}%</b> останньої {ZONES['window_hours']:g} год (як на графіку)\n"
                f"Вхід зараз {bps(r['entry_bps'])} · щоб вийти в 0, спред має повернутись на {r['cost_bps']:.1f} bps"
                f"{odds}{prem}{warn}")

    async def alerts(self, pairs: list[dict], accounts: list) -> None:
        if CONFIG.get("telegram", {}).get("trading_only"):
            return   # the bot trades: entry picks, exit zones and hold reminders stay off Telegram (dashboard has them)
        c = _cfg()
        held = {p["sym"]: p for p in pairs}
        best = self.good(exclude=held)   # also used for the re-entry hint below
        # one entry alert: a boosted market in its entry zone (same zone as the chart) → enter it,
        # or add a chunk to an open hedged position that still has room
        chunk, max_pos = CONFIG["default_size_usd"], c.get("max_position_usd", 20000)
        leg = lambda p: max((p.get("rh") or {}).get("value") or 0, (p.get("core") or {}).get("value") or 0)
        room = {s for s, p in held.items() if p["status"] == "хедж" and leg(p) + chunk <= max_pos * 1.02}
        good = self.good(exclude=set(held) - room)
        caps = [a.get("capacity_usd") for a in accounts if a and a.get("capacity_usd") is not None]
        capacity = min(caps) if caps else None
        if good and not self.bot.is_muted(good["sym"]) and \
                self._due(f"good:{good['sym']}", c["entry_cooldown_min"], "best:any", c["global_cooldown_min"]):
            p = held.get(good["sym"])
            head = (f"➕ <b>ДОБРАТИ ШМАТОК · зараз {usd(leg(p), False)} на ногу" if p
                    else "🟢 <b>ВХІД")
            text = self._entry_text(good, head) + (held_line(p) if p else "")
            if capacity is not None and capacity < chunk:
                text += (f"\n\n🟧 Маржі вистачить лише на ≈ {usd(capacity, False)} — менше за шматок {usd(chunk, False)}. "
                         f"Поповніть обидві біржі, інакше Core не захеджується повністю.")
            await self.bot.send(text, buttons=[[link_button(), {"text": "🔕 1 год", "callback_data": f"mute:{good['sym']}"}]])
        # margin headroom for the next chunk, while anything is open
        if held:
            chunk = CONFIG["default_size_usd"]
            for a in accounts:
                cap = (a or {}).get("capacity_usd")
                if cap is not None and cap < chunk and self._due(f"capacity:{a['label']}", 60):
                    await self.bot.send(f"🟧 <b>МАРЖА · {esc(a['label'])}</b>\nЩе ≈ {usd(cap, False)} позиції за поточного плеча — "
                                        f"менше за шматок {usd(chunk, False)}. Не добирайте на RH, поки не поповните "
                                        f"{'Core' if a['label'] == 'Core' else 'RH'}, інакше буде перекос.",
                                        buttons=[[link_button()]])
        # re-entry: a position can be closed at ≥ 0 and another boosted market looks better
        for sym, p in held.items():
            if p.get("if_closed_usd") is not None and p["if_closed_usd"] >= 0 and best and best["sym"] != sym \
                    and self._due(f"reenter:{sym}", c["reentry_cooldown_min"]):
                odds = "—" if best.get("odds") is None else f"{best['odds'] * 100:.0f}%"
                await self.bot.send(
                    f"🔁 <b>ПЕРЕЗАЙТИ · {esc(sym)} → {esc(best['sym'])}</b>\n"
                    f"{esc(sym)}: якщо закрити зараз <b>{usd(p['if_closed_usd'])}</b>{held_line(p)}\n"
                    f"{esc(best['sym'])}: у зоні входу · шанс вийти в 0 за {c['hold_hours']:g}г {odds} · "
                    f"коло ≈ {usd(best['expected_usd'])}", buttons=[[link_button()]])
        # exit zone: closing is cheaper than usual (spread in the worst part of the window for entering)
        rows_by = {x["sym"]: x for x in self.scanner_fn(CONFIG["default_size_usd"], ZONES["window_hours"])}
        open_cyc = self.journal.open_cycles()
        for sym, p in held.items():
            r = rows_by.get(sym)
            if not r or r.get("pct") is None or p["status"] != "хедж" or self.bot.is_muted(sym):
                continue
            # exit zone of a held position is measured since its entry (at least 1 h, at most 24 h): a rolling
            # last-hour zone drifts with the spread and can call "exit" when closing is worse than after entry
            pct, zone_h = position_zone(self.store, sym, p)
            if pct is None:
                pct, zone_h = (r["pct"] if r["direction"] == p["direction"] else 1 - r["pct"]), ZONES["window_hours"]
            self.exit_streak[sym] = self.exit_streak.get(sym, 0) + 1 if pct <= ZONES["zone_q"] else 0
            plus = (p.get("if_closed_usd") or 0) > 0   # the "cycle in plus" alert covers that case
            if c.get("zone_exit_alerts", True) and not plus and self.exit_streak[sym] >= ZONES["confirm_runs"] \
                    and self._due(f"exitzone:{sym}", c["exit_cooldown_min"]):
                hours = (open_cyc.get(sym) or {}).get("hours")
                held_txt = held_line(p, hours)
                await self.bot.send(
                    f"🔵 <b>ЗОНА ВИХОДУ · {esc(sym)}</b>\n"
                    f"Закрити зараз вигідніше, ніж у {(1 - pct) * 100:.0f}% часу {_since(zone_h)} (як на графіку позиції)\n"
                    f"Вихід зараз {usd(p.get('exit_now_usd'))} · закладено на вході {usd(p.get('locked_usd'))} · "
                    f"фандинг {usd(p.get('funding_usd') or 0)}\n"
                    f"Разом, якщо закрити зараз: <b>{usd(p.get('if_closed_usd'))}</b>{held_txt}",
                    buttons=[[link_button(), {"text": "🔕 1 год", "callback_data": f"mute:{sym}"}]])
        # held too long and still under water
        for sym, cyc in self.journal.open_cycles().items():
            p = held.get(sym)
            if p and cyc["hours"] >= c["hold_hours"] and (p.get("if_closed_usd") or 0) < 0:
                key = f"hold:{sym}:{cyc['opened']}"
                if not self.store.get(key):
                    self.store.set(key, "1")
                    await self.bot.send(f"⏰ <b>{c['hold_hours']:g} ГОДИН · {esc(sym)}</b>\n"
                                        f"Якщо закрити зараз {usd(p['if_closed_usd'])}. Чекати повернення спреду чи закрити?"
                                        f"{held_line(p, cyc['hours'])}",
                                        buttons=[[link_button()]])
        # Core leg liquidation guard + report-night margin check
        for sym, p in held.items():
            dist = p.get("liq_dist_core_pct")
            if dist is not None and dist < c["core_liq_urgent_pct"] and self._due(f"coreliq2:{sym}", 2):
                await self.bot.send(f"🟥 <b>CORE БЛИЗЬКО ДО ЛІКВІДАЦІЇ · {esc(sym)}</b>\nЗапас {dist:.1f}%. "
                                    f"Додайте маржу на Core або зменшіть RH — бот зменшить Core слідом.",
                                    buttons=[[link_button()]])
            elif dist is not None and dist < c["core_liq_warn_pct"] and self._due(f"coreliq1:{sym}", 30):
                await self.bot.send(f"🟧 <b>CORE · {esc(sym)}</b>: до ліквідації {dist:.1f}%. "
                                    f"Варто додати маржу на Core або зменшити позицію.", buttons=[[link_button()]])
            rep = self.boosts.report_info(sym) or {}
            soon = rep.get("rel") == "сьогодні" or (rep.get("rel") == "завтра" and rep.get("time") == "time-pre-market")
            dists = [v for v in (p.get("liq_dist_rh_pct"), p.get("liq_dist_core_pct")) if v is not None]
            if soon and dists and min(dists) < c["report_move_pct"]:
                key = f"reportliq:{sym}:{rep['date']}"
                if not self.store.get(key):
                    self.store.set(key, "1")
                    when = self.boosts.report_when(sym) if hasattr(self.boosts, "report_when") else ""
                    await self.bot.send(f"📊 <b>НІЧ ЗВІТУ · {esc(sym)}</b>\n"
                                        + (f"🕒 Звіт: {esc(when)}\n" if when else "") + "Запас до ліквідації: RH "
                                        f"{_pct(p.get('liq_dist_rh_pct'))} · Core {_pct(p.get('liq_dist_core_pct'))}, а на звіті "
                                        f"ціна може піти на 10–30%. Зменшіть плече або поставте стоп на RH.",
                                        buttons=[[link_button()]])

    async def run(self, pairs_fn, accounts_fn=lambda: []) -> None:
        await asyncio.sleep(120)   # wait for books, history and the earnings calendar
        while True:
            try:
                await self.compute()
                await self.alerts(pairs_fn(), accounts_fn())
            except Exception:
                log.exception("picker")
            await asyncio.sleep(60)


def position_hours(p: dict) -> float:
    """Zone window for a held position: since its entry, at least 1 h and at most 24 h."""
    opened = p.get("opened")
    h = (time.time() - opened / 1000) / 3600 if opened else ZONES["window_hours"]
    return max(ZONES["window_hours"], min(24.0, h))


def position_zone(store, sym: str, p: dict):
    """(favourability of the spread now for this position's entry side within the zone window, window hours).
    Low favourability = good moment to close. (None, None) without history."""
    if store is None or p.get("spread_bps") is None:
        return None, None
    h = position_hours(p)
    _, hist = store.window(sym, h)
    if len(hist) < 30:
        return None, None
    d = 1 if p["direction"] == "short_rh" else -1
    s = p["spread_bps"] / 1e4
    return sum(1 for v in hist if v * d < s * d) / len(hist), h


def _since(h: float) -> str:
    return f"з моменту входу ({h:.1f} год)" if h > ZONES["window_hours"] + 0.05 else f"останньої {h:g} год"


def _pct(v):
    return "—" if v is None else f"{v:.0f}%"
