import asyncio
import logging
import time
from collections import deque
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query
from fastapi.responses import FileResponse
from pydantic import BaseModel

from . import engine
from .feeds import Instance
from .hedger import Hedger
from .settings import (ACCOUNT_INDEX, CONFIG, DB_PATH, DIR_LABEL, HOST, INSTANCES, L1_ADDRESS, PORT, ROOT,
                       CLASS_LABEL)
from .store import Store, backfill
from .boosts import Boosts, week_bounds
from .funding import Funding
from .journal import Journal
from .picker import Picker
from .autotrader import AutoTrader, cfg as auto_cfg
from .guard import LiqGuard
from .leverage import Leverage
from .rh_orders import RhOrders
from .points import Points
from .telegram import Alerts, Bot, bps, entry_message, esc, held_for, link_button, usd

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("app")

SAMPLE_SEC = 10
ALERT_WINDOW_H = 12

rh = Instance("rh", INSTANCES["rh"])
core = Instance("core", INSTANCES["core"])
store = Store(DB_PATH)
bot = Bot(store)
alerts = Alerts(bot)
symbols: list[str] = []
hedger: Hedger | None = None
boosts: Boosts | None = None
picker: Picker | None = None
points: Points | None = None
auto: AutoTrader | None = None
guard: LiqGuard | None = None
rh_orders = RhOrders(rh)
journal = Journal(store, rh, core)


def on_own_trades(inst, trades):
    journal.on_trades(inst, trades)
    if points and inst is rh:   # live points follow RH fills
        points.after_trade()


rh.on_trades = core.on_trades = on_own_trades
started_at = time.time()
_cache: dict = {}


def scanner_cached(size: float, window: float):
    key = (round(size), window)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < 3:
        return hit[1]
    rows = engine.scanner(rh, core, store, symbols, size, window)
    _cache[key] = (time.time(), rows)
    if len(_cache) > 50:
        _cache.clear()
    return rows


def feeds_age() -> dict:
    now = time.time()
    return {
        "RH ринок": now - rh.last_stats_ts if rh.last_stats_ts else None,
        "Core ринок": now - core.last_stats_ts if core.last_stats_ts else None,
        "RH акаунт": now - rh.last_account_ts if rh.last_account_ts else None,
        "Core акаунт": now - core.last_account_ts if core.last_account_ts else None,
    }


TICK_KEEP = 3600   # one hour of 1-second spread ticks per market, in memory only
ticks: dict[str, deque] = {}


async def ticker() -> None:
    """1-second mid spread for live charts (the 10-second sampler feeds the stored history)."""
    while True:
        await asyncio.sleep(1 - time.time() % 1)
        ts = int(time.time())
        for sym in symbols:
            a, b = rh.mid(sym), core.mid(sym)
            if a and b:
                ticks.setdefault(sym, deque(maxlen=TICK_KEEP)).append((ts, (a - b) / b * 1e4))


async def sampler() -> None:
    n = 0
    while True:
        await asyncio.sleep(SAMPLE_SEC)
        ts = int(time.time())
        rows = []
        for sym in symbols:
            a, b = rh.mid(sym), core.mid(sym)
            if a and b:
                rows.append((sym, ts, (a - b) / b))
        if rows:
            store.add(rows)
        n += 1
        if n % 360 == 0:
            store.prune()


def boosts_text(header=True) -> str:
    start, end = week_bounds()
    rows = [r for r in boosts.table([])["rows"] if (r["report"] or {}).get("this_week")]
    lines = [f"📊 <b>БУСТИ ТИЖНЯ</b> · {start:%d.%m}–{end:%d.%m}"] if header else []
    if not rows:
        lines.append("Звітів по ринках RH цього тижня немає (або календар ще вантажиться).")
    for r in rows:
        rep = r["report"]
        prem = "" if r["premium_pct"] is None else f" · Premium {r['premium_pct']:.0f}%"
        lines.append(f"• <b>{esc(r['sym'])}</b> — {esc(boosts.report_when(r['sym']))}{prem}")
    lines.append("\nEarnings-буст іде на додачу до хедж-бусту 2.5x. У ніч звіту ціна може стрибнути на 10–30% — стежте за маржею на обох біржах.")
    return "\n".join(lines)


async def boosts_loop() -> None:
    """Keep the watchlist in sync with this week's earnings and send report-day reminders."""
    await asyncio.sleep(90)   # let the first calendar fetch finish
    while True:
        try:
            start, _ = week_bounds()
            week = start.isoformat()
            wanted = [s for s in boosts.this_week() if s in symbols]
            if boosts.earnings_ts:
                added = bot.watchlist.sync_auto(wanted, week)
                quiet = trading_only()   # the bot trades: no digests or report reminders in Telegram
                if store.get("boost_digest_week") != week:
                    store.set("boost_digest_week", week)
                    if not quiet:
                        await bot.send(boosts_text() + (f"\n\n⭐️ Додано у вибране: {esc(', '.join(added))}" if added else ""),
                                       buttons=[[link_button("📊 Бусти тижня")]])
                elif added and not quiet:
                    await bot.send(f"⭐️ Автовибране: додано {esc(', '.join(added))} (звіт цього тижня)")
                held = {p["sym"] for p in engine.pairs(rh, core)}
                for sym in set(bot.watchlist.get()) | held:
                    rep = boosts.report_info(sym)
                    if not rep or rep["rel"] not in ("сьогодні", "завтра"):
                        continue
                    if rep["rel"] == "завтра" and rep["time"] != "time-pre-market":
                        continue   # an after-hours report tomorrow is still a day away
                    key = f"report_warn:{sym}:{rep['date']}"
                    if store.get(key) or quiet:
                        continue
                    store.set(key, "1")
                    risk = "У вас відкрита зв'язка — перевірте плече й маржу на обох біржах." if sym in held else \
                        "Якщо відкриватимете — не беріть велике плече через ніч звіту."
                    await bot.send(f"📊 <b>ЗВІТ {esc(rep['rel'].upper())} · {esc(sym)}</b>\n🕒 {esc(boosts.report_when(sym))}\n{risk}",
                                   buttons=[[link_button()]])
        except Exception:
            log.exception("boosts loop")
        await asyncio.sleep(60)


def cycle_text(c: dict) -> str:
    h, m = divmod(int(c["hours"] * 60), 60)
    icon = "✅" if c["pnl_usd"] >= 0 else "🔻"
    return (f"{icon} <b>КОЛО ЗАКРИТО · {esc(c['sym'])}</b>\n"
            f"Результат: <b>{usd(c['pnl_usd'])}</b> ({bps(c['pnl_bps'])} від позиції) за {h}г{m:02d}хв\n"
            f"Угоди {usd(c['trade_pnl_usd'])} · фандинг {usd(c.get('funding_usd') or 0)}\n"
            f"Обсяг {usd(c['volume_usd'], False)} · комісії {usd(c['fees_usd'], False)} · "
            f"{usd(c['per10k_usd'])} на $10k обсягу\n"
            f"Спред на вході {bps(c['entry_spread_bps'])} → на виході {bps(c['exit_spread_bps'])}")


def trading_only() -> bool:
    """Telegram carries trades and safety alerts only (no entry/exit signals, picks, earnings digests)."""
    return bool(CONFIG.get("telegram", {}).get("trading_only"))


def bot_cycle(sym: str) -> bool:
    """A journal cycle that is the auto trader's own: it already sent its close line."""
    return bool(auto) and (sym in auto.own_markets() or time.time() - auto.closed_at.get(sym, 0) < 900)


def orphan_cycle(sym: str) -> bool:
    """A Core-only round trip of the bot: the parallel Core order filled, the RH order beside it did not,
    and the Hedger closed the Core leg back. Not the bot's cycle (it never opened), not a manual trade."""
    return bool(hedger) and time.time() - hedger.hold_until.get(sym, 0) < 900


def orphan_line(c: dict) -> str:
    return (f"↩️ {esc(c['sym'])}: вхід на RH не пройшов, Core-ногу ${c['max_notional']:,.0f} закрито назад · "
            f"<b>{usd(c['pnl_usd'])}</b>")


def manual_cycle_line(c: dict) -> str:
    return (f"{'✅' if c['pnl_usd'] >= 0 else '🔻'} Закрив {esc(c['sym'])} ${c['max_notional']:,.0f} · "
            f"результат <b>{usd(c['pnl_usd'])}</b> (вручну)")


def fee_text(inst_key: str, old: float, new: float, stops_entries: bool) -> str:
    """An account started, changed or stopped paying a taker fee (its fee tier was switched).
    stops_entries: the fees alone make a round trip dearer than the auto trader accepts."""
    name = "RH" if inst_key == "rh" else "Core"
    pct = lambda v: f"{v * 100:.4g}%"
    if new <= 0:
        return (f"🟩 <b>КОМІСІЯ · {name}</b>\nБіржа її більше не бере (було {pct(old)}). "
                f"Бот знову рахує входи без неї.")
    leg = auto_cfg()["live_max_usd"]
    lines = [f"🟥 <b>КОМІСІЯ · {name}</b>",
             (f"Біржа почала брати {pct(new)} з кожної угоди" if old <= 0 else
              f"Біржа тепер бере {pct(new)} з кожної угоди (було {pct(old)})")
             + f": це ${2 * new * leg:,.2f} на кожне коло по ${leg:,.0f}.",
             f"Бот уже рахує з нею {'і нових пар не відкриватиме' if stops_entries else '(нових пар буде менше)'}. "
             f"Відкриті пари триматиме довше: у результат закриття тепер входить комісія."]
    if inst_key == "rh" and abs(new - 0.0005) < 1e-9:   # as Lighter's Trading Fees page said on 18.12.2026
        lines.append("Ймовірна причина: з цього гаманця відкривали перпи в Robinhood Wallet, там тариф 0.05%. "
                     "Повернути: сайт Lighter → Portfolio → значок Custom. На звичайний тариф пускає через "
                     "24 години після останнього перемикання, а кожне відкриття перпів у Robinhood Wallet "
                     "вмикає 0.05% знову.")
    else:
        lines.append("Перевір тариф рахунку: сайт Lighter → Portfolio.")
    lines.append(f"Коли повернеш тариф, надішли <code>/fees {inst_key} 0</code>, "
                 f"інакше бот і далі рахуватиме з комісією.")
    return "\n".join(lines)


async def tell_fee_changes() -> None:
    """One Telegram message per change of the taker fee an account pays, seen in its own fills."""
    for ch in journal.pop_fee_changes():
        # a round trip pays each venue's taker fee twice; above max_cost_bps no market passes the entry check
        both = ch["new"] + ((core if ch["inst"] == "rh" else rh).taker_fee_override or 0)
        await bot.send(fee_text(ch["inst"], ch["old"], ch["new"], 2 * both * 1e4 > auto_cfg()["max_cost_bps"]))


def streak_text(st: dict) -> str:
    """The points week is about to end with too little RH volume for the streak boost."""
    lost = (f"Якщо не добрати, буст наступного тижня буде ×{st['next_boost']:.2f} замість ×{st['next_boost_full']:.2f}."
            if st["next_boost"] < st["next_boost_full"] else
            "Обсяг уже достатній, але угоди між двома Standard-акаунтами Lighter не рахує, тож запас малий.")
    return (f"🟧 <b>СЕРІЯ ПОІНТІВ</b>\nДо кінця тижня {st['hours_left']:.0f} год, а обсяг на RH лише "
            f"${st['volume_usd']:,.0f}. Для серії треба від ${st['need_usd']:,.0f}, краще із запасом.\n{lost}")


async def tell_streak_risk() -> None:
    """Once per points week, when its last hours come and the volume is still low."""
    st = points.streak_risk() if points else None
    if st and store.get("streak_warned") != str(st["ends"]):
        await bot.send(streak_text(st))
        store.set("streak_warned", str(st["ends"]))


async def alert_loop() -> None:
    await asyncio.sleep(60)  # let books and accounts load first
    while True:
        try:
            await tell_fee_changes()
            await tell_streak_risk()
            # entry alerts are the only use of the rows: without them the 12 h scanner is skipped
            # (~0.1 s on the trading event loop every 10 s)
            rows = scanner_cached(CONFIG["default_size_usd"], ALERT_WINDOW_H) if CONFIG["alerts"].get("entry") else []
            pairs = pairs_full()
            await alerts.check(rows, pairs,
                               [engine.account_summary(rh), engine.account_summary(core)], feeds_age(),
                               CONFIG["default_size_usd"], engine.ZONES["window_hours"])
            now = time.time()
            if now - rh.last_pos_ts < 30 and now - core.last_pos_ts < 30:   # judge "flat" only on fresh data
                for c in journal.track(pairs):
                    if trading_only():
                        if bot_cycle(c["sym"]):
                            pass                    # the auto trader sent its own close line
                        elif orphan_cycle(c["sym"]):
                            await bot.send(orphan_line(c))
                        else:
                            await bot.send(manual_cycle_line(c))
                    else:
                        await bot.send(cycle_text(c), buttons=[[link_button("📊 Статистика")]])
        except Exception:
            log.exception("alerts")
        await asyncio.sleep(10)


def status_text() -> str:
    mode = {"off": "⏸ вимкнено", "dry": "🧪 тест (dry)", "live": "⚡️ live"}
    lines = ["📊 <b>СТАН</b>", ""]
    for acc in (engine.account_summary(rh), engine.account_summary(core)):
        if acc:
            warn = " 🟥" if acc["margin_used_pct"] >= CONFIG["alerts"]["margin_used_pct"] else ""
            lines.append(f"<b>{acc['label']}</b>  {usd(acc['total'], False)} · маржа {acc['margin_used_pct']:.0f}%{warn}")
    ps = pairs_full()   # same numbers as the dashboard (funding included in "разом")
    lines += ["", "<b>Зв'язки</b>"]
    if ps:
        icon = {"хедж": "🟢", "перекос": "🟡"}
        lines += [f"{icon.get(p['status'], '🔴')} {esc(p['sym'])} · {esc(p['status'])} · вихід зараз {usd(p['exit_now_usd'])}"
                  f" · разом {usd(p['if_closed_usd'])}\n"
                  f"     сайз RH {size_of(p, 'rh')} · Core {size_of(p, 'core')}"
                  + (f" · ⏱ {held_for(p)}" if held_for(p) else "") for p in ps]
    else:
        lines.append("немає відкритих")
    if hedger:
        h = hedger.status()
        lines += ["", f"<b>Авто-хедж</b>  {mode.get(h['mode'], h['mode'])}"]
        if h["paused"]:
            lines.append("⏸ на паузі: " + esc(", ".join(h["paused"])))
    wl = bot.watchlist.get()
    rows = scanner_cached(CONFIG["default_size_usd"], ALERT_WINDOW_H)
    mine = [r for r in rows if r["sym"] in wl and r["expected_bps"] is not None][:5]
    lines += ["", f"<b>Вибране</b> ({len(wl)})" + ("" if wl else ": порожньо — сповіщень про вхід немає")]
    lines += [f"{'🟢' if r['signal'] == 'входити' else '⚪️'} {esc(r['sym'])} · {esc(r['signal'])} · {r['expected_bps']:+.1f} bps"
              for r in mine]
    return "\n".join(lines)


def size_of(p: dict, leg: str) -> str:
    v = (p.get(leg) or {}).get("value")
    return "—" if not v else f"${abs(v):,.0f}"


HELP = """<b>Команди</b>
/status — стан акаунтів, зв'язок і авто-хеджу
/dry — авто-хедж у тестовому режимі (тільки повідомлення, без ордерів)
/live — авто-хедж з реальними ордерами на Core
/off або /stop — вимкнути авто-хедж
/adopt SYM — взяти ринок під хедж (Core вирівняється до −RH)
/release SYM — бот більше не чіпає ринок
/summary — підсумок: сьогодні, тиждень поінтів, весь час · /summary день · /summary тиждень · /summary все (приходить сам кожні 2 год)
/boosts — бусти тижня: хто звітує і Premium%
/best — рейтинг входів серед бустів (шанс вийти в 0)
/fees — комісії в розрахунках · /fees core 0 — задати після зміни типу акаунта
/watchlist — тікери у вибраному (лише по них сповіщення про вхід)
/watch SYM · /unwatch SYM — додати / прибрати тікер
/preview SYM — показати, як виглядає сповіщення про вхід
/notify_here — (у групі) слати сповіщення в цю групу
/notify_me — повернути сповіщення в особисті
/guard — захист від ліквідації ваших позицій (окремо від авто-трейдера): стан · /guard on · /guard off
/auto — авто-трейдер: підсумок · /auto dry (папір) · /auto live (живі ордери на RH) · /auto off · /auto close (закрити позиції бота)
/help — ця довідка
Керувати можуть власник і учасники групи сповіщень (у самій групі); перенести сповіщення — лише власник."""


SUMMARY_PERIODS = {"day": ("день", "д", "сьогодні", "today", "d"), "week": ("тиждень", "т", "week", "w", "тижд"),
                   "all": ("все", "весь", "всі", "all", "a", "час")}


def summary_period(arg: str) -> str | None:
    a = arg.strip().lower()
    if not a:
        return None
    return next((k for k, names in SUMMARY_PERIODS.items() if a == k or a in names or a.startswith(names[0][:3])), "?")


def _vol(v: float) -> str:
    return f"${v / 1000:,.1f}k" if v < 1e6 else f"${v / 1000:,.0f}k"


def _cost(pnl: float) -> str:
    """Costs of a period: a loss is spent, a gain says so."""
    return f"в плюсі {usd(pnl)}" if pnl > 0 else f"витрати ${-pnl:,.2f}"


def summary_lines(period: str | None = None, now: float | None = None) -> list[str]:
    """/summary, one line per period: volume (both venues, in and out), costs, points."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    now = now or time.time()
    cs = journal.cycles(100_000)

    def agg(t0: float, t1: float) -> tuple[float, float]:
        v = [c for c in cs if t0 <= c["closed"] / 1000 < t1]
        return sum(c["volume_usd"] for c in v), sum(c["pnl_usd"] for c in v)

    weeks = {}
    if points:
        try:
            weeks = {w["week_start"]: w for w in points.weeks(cs)}
        except Exception as e:
            log.warning("summary weeks: %s", e)
    this_s, this_e = week_bounds()
    last_s, last_e = this_s - dt.timedelta(days=7), this_e - dt.timedelta(days=7)
    ts = lambda d: dt.datetime.combine(d, dt.time(), dt.timezone.utc).timestamp()
    out = []
    if period in (None, "day"):
        t0 = dt.datetime.now(ZoneInfo("Europe/Rome")).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        vol, pnl = agg(t0, now + 1)
        line = f"<b>Сьогодні:</b> об'єм {_vol(vol)} · {_cost(pnl)}"
        try:
            day_vol = points.rh_volume(int(t0), int(now) + 1) if points else 0
            est = points.estimate(day_vol, int(ts(this_s))) if day_vol else None
        except Exception as e:
            log.warning("summary day points: %s", e)
            est = None
        out.append(line + (f" · поінти ≈ +{est['low']:.1f}–{est['high']:.1f}" if est else ""))
    if period in (None, "week"):
        for label, s_, e_ in (("Цей тиждень", this_s, this_e), ("Минулий тиждень", last_s, last_e)):
            vol, pnl = agg(ts(s_), ts(s_) + 7 * 86400)
            line = f"<b>{label}</b> ({s_:%d}–{e_:%d.%m}): об'єм {_vol(vol)} · {_cost(pnl)}"
            w = weeks.get(s_.isoformat()) or {}
            fc = w.get("forecast")
            guess = f"≈ +{fc['weekly_low']:.1f}–{fc['weekly_high']:.1f}" if fc else ""
            if w.get("drop_points") is not None:
                line += f" · нараховано поінтів {w['points']:.2f}"
            elif label == "Цей тиждень":
                line += (f" · дроп {guess}" if fc else "") + (f" · буст серії ×{fc['boost']:.2f}" if fc and fc["boost"] > 1 else "")
            else:
                line += " · дроп ще не прийшов" + (f" ({guess})" if fc else "")
            out.append(line)
    if period in (None, "all"):
        vol, pnl = agg(0, now + 1)
        line = f"<b>Весь час:</b> об'єм {_vol(vol)} · {_cost(pnl)}"
        latest = None
        try:
            latest = points.latest() if points else None
        except Exception:
            pass
        if latest:
            got = (latest["live_total"] or 0) + (latest["weekly_total"] or 0)
            done = [w for w in weeks.values() if w.get("drop_points") is not None]
            pts, cost = sum(w["points"] or 0 for w in done), sum(-w["pnl_usd"] for w in done)
            line += f" · нараховано поінтів {got:.2f}" + (f" · ціна поінта ${cost / pts:.2f}" if pts and cost > 0 else "")
        out.append(line)
    return out


def summary_text(arg: str = "") -> str:
    import datetime as dt
    from zoneinfo import ZoneInfo
    period = summary_period(arg)
    if period == "?":
        return "Формат: /summary — усе разом · /summary день · /summary тиждень · /summary все"
    head = f"📊 <b>Підсумок</b> · {dt.datetime.now(ZoneInfo('Europe/Rome')):%d.%m %H:%M}"
    return "\n".join([head, ""] + summary_lines(period))


def summary_slot(now: float, every_h: float) -> float:
    """Start (unix) of the current every_h-hour slot on the Rome clock: 00:00, 02:00, 04:00... for 2 h."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    t = dt.datetime.fromtimestamp(now, ZoneInfo("Europe/Rome"))
    mid = t.replace(hour=0, minute=0, second=0, microsecond=0)
    step = max(1, int(every_h * 3600))
    return mid.timestamp() + int((t.timestamp() - mid.timestamp()) // step) * step


async def summary_loop() -> None:
    """Send /summary (all periods, one line each) to the alert chat every summary_every_hours (Rome clock, on the hour); 0 turns it off."""
    await asyncio.sleep(60)
    while True:
        try:
            every = CONFIG.get("summary_every_hours", 2)
            if every:
                slot = summary_slot(time.time(), every)
                last = float(store.get("summary_last_slot") or 0)
                if slot > last:
                    if last:   # first run after deploy: just remember the slot, no burst on restart
                        await bot.send(summary_text())
                    store.set("summary_last_slot", str(slot))
        except Exception as e:
            log.warning("summary loop: %s", e)
        await asyncio.sleep(30)


async def handle_command(text: str):
    cmd, _, arg = text.partition(" ")
    arg = arg.strip()
    if cmd in ("/status", "/start"):
        return status_text()
    if cmd == "/help":
        return HELP
    if cmd == "/summary":
        return summary_text(arg)
    if cmd == "/boosts":
        return boosts_text()
    if cmd == "/fees":
        parts = arg.split()
        if len(parts) == 2 and parts[0].lower() in ("rh", "core"):
            try:
                pct = float(parts[1].replace(",", ".").rstrip("%"))
            except ValueError:
                return "Формат: /fees core 0 або /fees rh 0.015 (у відсотках)"
            journal.set_manual_fee(rh if parts[0].lower() == "rh" else core, pct / 100)
            _cache.clear()
        f = lambda v: "невідомо" if v is None else f"{v * 100:.4g}%"
        return (f"💸 <b>Комісія тейкера в розрахунках</b>\nRH: {f(rh.taker_fee_override)} · Core: {f(core.taker_fee_override)}\n"
                f"Береться з ваших останніх угод. Змінили тип акаунта — задайте вручну: /fees core 0 "
                f"(наступна реальна угода все одно оновить значення).")
    if cmd == "/best":
        rows = (picker.rows if picker else [])[:5]
        if not rows:
            return "Рейтинг ще рахується (оновлюється щохвилини)."
        hh = CONFIG["picker"]["hold_hours"]
        lines = [f"🎯 <b>РЕЙТИНГ ВХОДІВ</b> · шанс вийти в 0 за {hh:g}г"]
        for r in rows:
            odds = "—" if r["odds"] is None else f"{r['odds'] * 100:.0f}%"
            tail = "✅" if r["eligible"] else "· " + esc(", ".join(r["reasons"]))
            lines.append(f"{'🥇 ' if r.get('best') else '• '}<b>{esc(r['sym'])}</b> {odds} · {bps(r['expected_bps'])} {tail}")
        return "\n".join(lines)
    if cmd == "/preview" and arg:
        row = next((r for r in scanner_cached(CONFIG["default_size_usd"], ALERT_WINDOW_H)
                    if r["sym"] == arg.upper() and r["pct"] is not None and r["expected_bps"] is not None), None)
        if not row:
            return f"{esc(arg.upper())}: немає даних для прикладу"
        text, buttons = entry_message(row, CONFIG["default_size_usd"], ALERT_WINDOW_H)
        await bot.send("<i>Приклад сповіщення (не сигнал):</i>\n\n" + text, buttons=buttons)
        return None
    if cmd == "/guard" and guard:
        if arg in ("on", "off"):
            return guard.set_on(arg == "on")
        return guard.status_text()
    if cmd == "/auto" and auto:
        if arg in ("dry", "off", "live", "on"):
            return auto.set_mode("live" if arg == "on" else arg)
        if arg == "close":
            return await auto.close_all()
        return auto.status_text()
    if not hedger:
        return None
    if cmd in ("/off", "/stop"):
        return await hedger.set_mode("off")
    if cmd == "/dry":
        return await hedger.set_mode("dry")
    if cmd == "/live":
        reply = await hedger.set_mode("live")
        if hedger.mode == "live":
            cap = CONFIG['hedge'].get('max_notional_usd') or 0
            reply += (f"\n{'Ліміт ' + str(cap) + '$ на ринок' if cap else 'Без ліміту: хеджую всю позицію RH'}, "
                      f"прослизання від {CONFIG['hedge']['max_slippage_pct']}% (росте при невдалих спробах). Вимкнути: /stop")
        return reply
    if cmd == "/adopt" and arg:
        return hedger.adopt(arg)
    if cmd == "/release" and arg:
        return hedger.release(arg)
    return None


@asynccontextmanager
async def lifespan(_app):
    global symbols, hedger, boosts, picker, points, auto, guard
    await asyncio.gather(rh.load_markets(), core.load_markets())
    symbols = sorted(rh.markets.keys() & core.markets.keys())
    boosts = Boosts(rh, symbols, store)
    picker = Picker(rh, core, store, boosts, bot, journal, scanner_cached)
    asyncio.create_task(rh_orders.init())   # one RH signer for the auto trader and the guard (waits for the account)
    auto = AutoTrader(rh, core, store, bot, boosts, scanner_cached, lambda: engine.pairs(rh, core),
                      lambda: [engine.account_summary(rh), engine.account_summary(core)], lambda: hedger,
                      orders=rh_orders, fills_fn=journal.fills_between)
    guard = LiqGuard(store, bot, rh_orders, lambda: engine.pairs(rh, core), lambda: hedger,
                     lambda: auto.own_markets())   # in-flight entries and exits are the bot's too
    alerts.exclude_fn = lambda: set(boosts.this_week())
    log.info("%d common markets", len(symbols))
    await rh.resolve_account(L1_ADDRESS, ACCOUNT_INDEX["rh"])
    await core.resolve_account(L1_ADDRESS, ACCOUNT_INDEX["core"])
    log.info("accounts: RH %s, Core %s", rh.account_index, core.account_index)
    async def journal_backfill():
        try:
            n = [await journal.backfill(inst) for inst in (rh, core)]
            log.info("journal backfill: %s fills, %d cycles", n, journal.rebuild())
        except Exception:
            log.exception("journal backfill")
    asyncio.create_task(journal_backfill())
    points = Points(rh, store, L1_ADDRESS)

    async def on_drop(week_start: str, pts: float):
        w = next((x for x in points.weeks(journal.cycles(10_000)) if x["week_start"] == week_start), None)
        price = "" if not w or not w["cost_per_point"] else f"\nЦіна поінта за тиждень: <b>${w['cost_per_point']:.2f}</b> " \
            f"(кола {usd(w['pnl_usd'])}, обсяг {usd(w['volume_usd'], False)})"
        await bot.send(f"🎁 <b>ТИЖНЕВИЙ ДРОП ПОІНТІВ</b>\n+{pts:,.2f} поінтів за тиждень від {esc(week_start)}{price}",
                       buttons=[[link_button("📊 Статистика")]])
    points.on_drop = on_drop
    asyncio.create_task(points.run())
    hedger = Hedger(rh, core, store, bot, symbols)
    hedger.quiet_fn = auto.own_markets
    funding = Funding(store, rh, core, lambda: hedger.signer if hedger else None)
    journal.funding_fn = funding.between
    app.state.funding = funding
    asyncio.create_task(funding.run())
    # the bot's markets plus whatever is open on either account (not every listed market: txs are rate-limited)
    leverage = Leverage(auto_cfg, lambda: (set(auto.universe()) | {p["sym"] for p in engine.pairs(rh, core)}) & set(symbols),
                        [(rh, lambda: rh_orders.signer), (core, lambda: hedger.signer if hedger else None)])
    rh.on_positions = hedger.kick
    core.on_positions = hedger.kick
    bot.command_fn = handle_command
    tasks = [asyncio.create_task(c) for c in rh.tasks(symbols) + core.tasks(symbols)]
    if CONFIG.get("airdrop"):   # sell a LIT drop on Core spot the moment it lands
        from .airdrop import DropSeller
        app.state.drop = DropSeller(core, rh, store, bot, lambda: hedger.signer if hedger else None, CONFIG["airdrop"])
        tasks.append(asyncio.create_task(app.state.drop.run()))
    tasks += [asyncio.create_task(c) for c in (
        sampler(), ticker(), alert_loop(), bot.poll(), backfill(store, rh, core, symbols), hedger.run(),
        boosts.run(), boosts_loop(), summary_loop(), auto.run(), guard.run(), leverage.run(), picker.run(pairs_full,
                                          lambda: [engine.account_summary(rh), engine.account_summary(core)]))]
    yield
    for t in tasks:
        t.cancel()


# Endpoints are async on purpose: they read order books and positions that the websocket tasks
# mutate on the event loop; sync endpoints would run in a thread pool and race with them.
app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None)


@app.get("/")
async def index():
    return FileResponse(ROOT / "app" / "static" / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/favicon.ico")
@app.get("/favicon.png")
async def favicon():
    return FileResponse(ROOT / "app" / "static" / "favicon.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/apple-touch-icon.png")
@app.get("/apple-touch-icon-precomposed.png")
async def touch_icon():
    return FileResponse(ROOT / "app" / "static" / "apple-touch-icon.png", media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/scanner")
async def api_scanner(size: float = Query(None, gt=0, le=1e7), window: float = Query(12, gt=0, le=168)):
    size = size or CONFIG["default_size_usd"]
    return {
        "rows": scanner_cached(size, window),
        "watchlist": bot.watchlist.get(),
        "reports": {s: boosts.report_info(s) for s in boosts.earnings} if boosts else {},
        "premium": {s: v.get("pct") for s, v in boosts.premium.items()} if boosts else {},
        "size": size,
        "window": window,
        "boost_rule_updated": CONFIG["boost_rule_updated"],
        "boost": {"щогодини": "за фандингом (шорт там, де ставка вища); ставки однакові — бусту немає"} if engine.hourly_boost()
        else {CLASS_LABEL[k]: DIR_LABEL[v] for k, v in CONFIG["boost_direction"].items()},
        "feeds": feeds_age(),
        "ts": time.time(),
    }


class WatchlistIn(BaseModel):
    symbols: list[str]


@app.get("/api/watchlist")
async def api_watchlist():
    return {"symbols": bot.watchlist.get()}


@app.put("/api/watchlist")
async def api_watchlist_set(body: WatchlistIn):
    known = set(symbols)
    return {"symbols": bot.watchlist.set([s for s in body.symbols if s.upper() in known])}


@app.get("/api/boosts")
async def api_boosts():
    data = boosts.table(scanner_cached(CONFIG["default_size_usd"], ALERT_WINDOW_H))
    return {**data, "auto_watch": bot.watchlist.auto, "watchlist": bot.watchlist.get()}


@app.get("/api/picks")
async def api_picks():
    return {"rows": picker.rows if picker else [], "ts": picker.ts if picker else None, "cfg": CONFIG["picker"],
            "fees": {"rh": rh.taker_fee_override, "core": core.taker_fee_override}}


@app.get("/api/points")
async def api_points(raw: bool = False):
    if not points:
        return {"enabled": False}
    out = {"enabled": points.enabled, "error": points.error, "latest": points.latest(),
           "next_drop": points.next_drop(), "tracking_since": points.first_ts(), "rate": points.rate(),
           "streak": points.streak(),
           "weeks": points.weeks(journal.cycles(10_000))}
    if raw:
        out["raw"] = points.latest_raw()
        out["series"] = points.series()
    return out


_heavy: dict = {}


def heavy_cached(key: str, fn, ttl: float = 10.0):
    """The stats pages poll every 5 s and their maths runs on the trading event loop (seconds of it, before
    the points/funding indexes): build each at most every ttl s."""
    hit = _heavy.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    out = fn()
    _heavy[key] = (time.time(), out)
    return out


@app.get("/api/stats")
async def api_stats():
    return {**heavy_cached("stats", _stats_body), "open": journal.open_cycles()}


def _stats_body() -> dict:
    """Costs by day and by points week (cycles counted on the day/week they closed), as in OMNI."""
    import datetime as dt
    cycles = journal.cycles(10_000)
    days: dict[str, dict] = {}
    for c in cycles:
        day = dt.datetime.fromtimestamp(c["closed"] / 1000, dt.timezone.utc).date().isoformat()
        d = days.setdefault(day, {"day": day, "trades": 0, "volume_usd": 0.0, "cost_usd": 0.0, "fees_usd": 0.0})
        d["trades"] += c["fills"]
        d["volume_usd"] += c["volume_usd"]
        d["cost_usd"] += -c["pnl_usd"]
        d["fees_usd"] += c["fees_usd"]
    for d in days.values():
        s = int(dt.datetime.fromisoformat(d["day"]).replace(tzinfo=dt.timezone.utc).timestamp())
        d["per10k_usd"] = d["cost_usd"] / d["volume_usd"] * 1e4 if d["volume_usd"] else None
        d["live_points"] = points.live_between(s, min(s + 86400, int(time.time()))) \
            if points and points.known_from(s) and s < points.live_until() else None
    weeks = points.weeks(cycles) if points else []
    trades_by_week: dict[str, int] = {}
    for c in cycles:
        start, _ = week_bounds(dt.datetime.fromtimestamp(c["closed"] / 1000, dt.timezone.utc).date())
        trades_by_week[start.isoformat()] = trades_by_week.get(start.isoformat(), 0) + c["fills"]
    for w in weeks:
        w["trades"] = trades_by_week.get(w["week_start"], 0)
        w["cost_usd"] = -w["pnl_usd"]
        w["per10k_usd"] = w["cost_usd"] / w["volume_usd"] * 1e4 if w["volume_usd"] else None
    total = {"volume_usd": sum(d["volume_usd"] for d in days.values()), "cost_usd": sum(d["cost_usd"] for d in days.values()),
             "fees_usd": sum(d["fees_usd"] for d in days.values()), "trades": sum(d["trades"] for d in days.values())}
    total["per10k_usd"] = total["cost_usd"] / total["volume_usd"] * 1e4 if total["volume_usd"] else None
    latest = points.latest() if points else None
    if latest:
        total["live_points"], total["weekly_points"] = latest["live_total"], latest["weekly_total"]
        fc_week = next((w for w in weeks if w.get("forecast")), None)
        pending = fc_week["forecast"] if fc_week else None
        known = (latest["live_total"] or 0) + (latest["weekly_total"] or 0)
        total["points_low"] = known + (pending["weekly_low"] if pending else 0)
        total["points_high"] = known + (pending["weekly_high"] if pending else 0)
        total["cpp_low"] = total["cost_usd"] / total["points_high"] if total["points_high"] else None
        total["cpp_high"] = total["cost_usd"] / total["points_low"] if total["points_low"] else None
        total["forecast"] = pending is not None
        # what is already settled: points received (live + every weekly drop) and the cost of the weeks whose
        # drop came, so the price per point of past weeks is a fixed number, not a forecast
        total["points_got"] = known
        done = [w for w in weeks if w.get("drop_points") is not None]
        total["done_weeks"] = len(done)
        total["done_cost_usd"] = sum(w["cost_usd"] for w in done)
        total["done_points"] = sum(w["points"] or 0 for w in done)
        total["cpp_done"] = total["done_cost_usd"] / total["done_points"] if total["done_points"] else None
        if fc_week:
            total["this_week"] = {"cost_usd": fc_week["cost_usd"], "live_points": fc_week["live_points"],
                                  "weekly_low": pending["weekly_low"], "weekly_high": pending["weekly_high"],
                                  "cpp_low": pending["cpp_low"], "cpp_high": pending["cpp_high"]}
    return {"days": sorted(days.values(), key=lambda d: d["day"], reverse=True), "weeks": weeks, "total": total,
            "next_drop": points.next_drop() if points else None, "rate": points.rate() if points else None,
            "streak": points.streak() if points else None,
            "points_enabled": bool(points and points.enabled), "points_error": points.error if points else None}


@app.get("/api/day")
async def api_day(day: str = Query(..., pattern=r"^\d{4}-\d{2}-\d{2}$")):
    """Everything on one UTC day: cycles closed that day and every fill on both venues."""
    import datetime as dt
    s = int(dt.datetime.fromisoformat(day).replace(tzinfo=dt.timezone.utc).timestamp()) * 1000
    e = s + 86_400_000
    cycles = [c for c in journal.cycles(10_000) if s <= c["closed"] < e]
    ctx = points.cycle_ctx() if points else None
    for c in cycles:
        c.update(points.cycle_points(c, ctx) if points else {})
    return {"day": day, "cycles": cycles, "fills": journal.fills_between(s, e)}


@app.get("/api/journal")
async def api_journal():
    def build():
        cycles = journal.cycles()
        ctx = points.cycle_ctx() if points else None
        for c in cycles:   # live points the cycle earned + its estimated full value (only once tracking had started)
            c.update(points.cycle_points(c, ctx) if points else {})
        return {"cycles": cycles, "summary": journal.summary()}
    return {**heavy_cached("journal", build), "open": journal.open_cycles(),
            "fees": {"rh": rh.taker_fee_override, "core": core.taker_fee_override}}


class AutoIn(BaseModel):
    on: bool


class AutoCloseIn(BaseModel):
    sym: str


@app.post("/api/auto/close")
async def api_auto_close(body: AutoCloseIn, x_dashboard: str | None = Header(None)):
    """Close one bot position by hand. The custom header keeps other sites out (a cross-site form can't send it)."""
    if x_dashboard != "1":
        raise HTTPException(403, "dashboard only")
    if not auto:
        raise HTTPException(503, "auto trader not ready")
    why = await auto.close_one(body.sym.upper())
    return {"ok": why is None, "error": why}


@app.post("/api/manual/close")
async def api_manual_close(body: AutoCloseIn, x_dashboard: str | None = Header(None)):
    """Close one manual pair by hand: the RH leg through the API, Core by the Hedger. Same header guard."""
    if x_dashboard != "1":
        raise HTTPException(403, "dashboard only")
    if not guard:
        raise HTTPException(503, "not ready")
    why = await guard.close_manual(body.sym.upper())
    return {"ok": why is None, "error": why}


@app.put("/api/auto_watch")
async def api_auto_watch(body: AutoIn):
    bot.watchlist.auto = body.on
    if body.on and boosts.earnings_ts:
        start, _ = week_bounds()
        bot.watchlist.sync_auto([s for s in boosts.this_week() if s in symbols], start.isoformat())
    return {"auto_watch": bot.watchlist.auto, "watchlist": bot.watchlist.get()}


def pairs_full() -> list[dict]:
    """engine.pairs plus entry time, RH fill markers and real funding (folded into "if closed now")."""
    pairs = engine.pairs(rh, core)
    open_cyc = journal.open_cycles()
    now_ms = int(time.time() * 1000)
    for p in pairs:   # when the cycle was opened and each RH fill since (markers on the position chart)
        p["opened"] = (open_cyc.get(p["sym"]) or {}).get("opened")
        since = (p["opened"] or now_ms - 86_400_000) - 60_000
        p["marks"] = [{"ts": f["ts"], "side": f["side"], "usd": f["usd"], "price": f["price"]}
                      for f in journal.fills_between(since, now_ms + 1) if f["inst"] == "rh" and f["sym"] == p["sym"]]
        ap = auto.positions.get(p["sym"]) if auto else None
        if ap and ap.get("live") and p.get("locked_usd") is not None:
            # the bot's own cycle: what it really cost from our fills (the exchange's average entry
            # forgets realized P&L when a leg was closed and reopened inside the cycle)
            real = auto._fills_entry(ap, p)
            if real is not None:
                p["locked_usd"] = real
                if p.get("exit_now_usd") is not None:
                    p["if_closed_usd"] = real + p["exit_now_usd"]
        fund =getattr(app.state, "funding", None)
        if fund and p["opened"]:
            legs = fund.by_leg(p["sym"], p["opened"] - 60_000, now_ms)
            p["funding_usd"], p["funding_rh_usd"], p["funding_core_usd"] = legs["rh"] + legs["core"], legs["rh"], legs["core"]
            if p.get("if_closed_usd") is not None:
                p["if_closed_usd"] += p["funding_usd"]
        else:
            p["funding_usd"] = None
    return pairs


@app.get("/api/positions")
async def api_positions():
    return {
        "accounts": [engine.account_summary(rh), engine.account_summary(core)],
        "pairs": pairs_full(),
        "hedge": hedger.status() if hedger else None,
        "feeds": feeds_age(),
        "ts": time.time(),
    }


@app.get("/api/history")
async def api_history(sym: str, hours: float = Query(12, gt=0, le=168), res: int = Query(60, ge=10, le=3600)):
    """Spread history in bps as candles of `res` seconds: [t, open, high, low, close] (minute by default).
    Older history comes from 5-minute candles, so it is coarser than `res` there."""
    ts, s = store.window(sym, hours)
    out = []
    for t, v in zip(ts, s):
        b, v = t - t % res, v * 1e4
        if out and out[-1][0] == b:
            c = out[-1]
            c[2], c[3], c[4] = max(c[2], v), min(c[3], v), v
        else:
            out.append([b, v, v, v, v])
    return {"sym": sym, "res": res, "points": [[c[0], c[4]] for c in out], "candles": out}


@app.get("/api/zones")
async def api_zones(sym: str, hours: float = Query(0, ge=0, le=168)):
    """Entry/exit zone bounds (bps) over the chart's chosen period: entry = best (1 − zone_q) of the period
    for opening, exit = best zone_q for closing; q20/q80 keep their names for the page."""
    # the same zones as the scanner and the alerts; a held position passes hours since its entry (1–24 h)
    hours = min(24.0, max(engine.ZONES["window_hours"], hours)) if hours else engine.ZONES["window_hours"]
    zq = engine.ZONES["zone_q"]
    _, s = store.window(sym, hours)
    if len(s) < 30:
        return {"sym": sym, "hours": hours, "q20": None, "q80": None, "median": None}
    v = sorted(x * 1e4 for x in s)
    q = lambda f: v[min(len(v) - 1, int(f * len(v)))]
    return {"sym": sym, "hours": hours, "zone_q": zq, "q20": q(zq), "q80": q(1 - zq), "median": q(0.5)}


@app.get("/api/guard")
async def api_guard():
    return guard.status() if guard else {"on": False}


@app.get("/api/auto")
async def api_auto():
    return auto.snapshot() if auto else {"mode": "off", "open": [], "cycles": [], "stats": {}}


@app.get("/api/alerts")
async def api_alerts(limit: int = Query(50, ge=1, le=500)):
    """Telegram messages the bot sent, newest first (for checking why an alert came)."""
    rows = store.db.execute("SELECT ts, chat, text FROM sent ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    return {"alerts": [{"ts": t, "chat": ch, "text": tx} for t, ch, tx in rows]}


@app.get("/api/ticks")
async def api_ticks(sym: str, since: float = 0):
    """1-second spread ticks (bps) newer than `since`, up to the last hour."""
    buf = ticks.get(sym) or ()
    return {"sym": sym, "points": [[t, v] for t, v in buf if t > since]}


@app.get("/healthz")
async def healthz():
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse("ok")


def _k(v: float) -> str:
    return f"${v / 1000:,.1f}k" if abs(v) >= 1000 else f"${v:,.0f}"


def panel_summary(now: float | None = None) -> dict:
    """Local status card: status, one headline, 3-4 metrics and alerts, all plain text.
    Only data already in memory/db, no exchange calls."""
    import datetime as dt
    from zoneinfo import ZoneInfo
    now = now or time.time()
    alerts = []
    stale = CONFIG.get("telegram", {}).get("feed_stale_sec", 120)
    for name, age in feeds_age().items():
        if (age is None and time.time() - started_at > 120) or (age is not None and age > stale):
            alerts.append({"level": "error", "text": f"{name}: немає оновлень {age:.0f} с — авто-хедж чекає" if age
                           else f"{name}: ще немає даних"})
    pairs = pairs_full()
    open_, total, if_closed = [], 0.0, 0.0
    for p in pairs:
        qr, qc = ((p.get(k) or {}).get("qty") or 0.0 for k in ("rh", "core"))
        if not qr and not qc:
            continue
        open_.append(p["sym"])
        total += abs(qr or qc) * (rh.mid(p["sym"]) or core.mid(p["sym"]) or 0)
        if_closed += p.get("if_closed_usd") or 0.0
        if (p.get("skew_usd") or 0) > 50:
            alerts.append({"level": "error", "text": f"{p['sym']}: не захеджовано ${p['skew_usd']:,.0f}"})
    hmode = hedger.mode if hedger else "off"
    amode = auto.mode if auto else "off"
    if auto and auto.blocked:
        alerts.append({"level": "warn", "text": f"Входи на паузі: {auto.blocked}"[:200]})
    if auto and getattr(auto, "acct_cut", None):
        alerts.append({"level": "warn", "text": "Маржа низька: бот зменшує позиції"})
    status = ("error" if any(a["level"] == "error" for a in alerts) else
              "stopped" if hmode != "live" else "running")
    cs = journal.cycles(100_000)
    t_day = dt.datetime.now(ZoneInfo("Europe/Rome")).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    ws, _ = week_bounds()
    t_week = dt.datetime.combine(ws, dt.time(), dt.timezone.utc).timestamp()
    agg = lambda t0: (sum(c["volume_usd"] for c in cs if c["closed"] / 1000 >= t0),
                      sum(c["pnl_usd"] for c in cs if c["closed"] / 1000 >= t0))
    dv, dp = agg(t_day)
    wv, wp = agg(t_week)
    trader = {"live": "автотрейдер увімкнено", "dry": "автотрейдер у сухому режимі"}.get(amode, "автотрейдер вимкнено")
    head = (f"Відкрито {len(open_)}: {', '.join(open_[:6])}{'…' if len(open_) > 6 else ''}" if open_
            else "Немає відкритих пар, чекаю дешевого входу")
    if hmode != "live":
        head = f"Хедж {'вимкнено' if hmode == 'off' else 'у сухому режимі'} · " + head
    return {
        "status": status,
        "headline": f"{head} · {trader}"[:200],
        "metrics": _retro_metrics() + [
            {"label": "Сьогодні: обсяг · результат", "value": f"{_k(dv)} · {usd(dp)}"},
            {"label": "Тиждень: обсяг · результат", "value": f"{_k(wv)} · {usd(wp)}"},
            {"label": "Відкрито: пари · обсяг ноги", "value": f"{len(open_)} · {_k(total)}" if open_ else "0"},
            {"label": "Якщо закрити зараз", "value": usd(if_closed) if open_ else "—"},
        ],
        "alerts": alerts[:5],
        "updated_at": dt.datetime.fromtimestamp(now, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _short(v: float, cur: str = "$") -> str:
    a = abs(v)
    s = f"{a / 1e6:.1f}M" if a >= 1e6 else f"{a / 1e3:.1f}k" if a >= 1e4 else f"{a:,.0f}"
    return ("-" if v < 0 else "") + cur + s


def _retro_metrics() -> list[dict]:
    """All-time card cells for the panel's Retro section: Volume, Points, Price/point, Realized PnL.
    Price/point = cost of the weeks whose weekly drop already came / their points (a settled number;
    the running week has costs but no weekly points yet, so it would inflate the price)."""
    try:
        t = heavy_cached("stats", _stats_body)["total"]
    except Exception as e:
        log.warning("retro metrics: %s", e)
        t = {}
    pts, cpp = t.get("points_got"), t.get("cpp_done")
    pnl = -t["cost_usd"] if t.get("cost_usd") is not None else None
    return [
        {"label": "Volume", "value": _short(t["volume_usd"]) if t.get("volume_usd") else "—"},
        {"label": "Points", "value": (f"{pts:,.1f}" if pts < 1e4 else _short(pts, "")) if pts else "—"},
        {"label": "Price/point", "value": f"${cpp:.2f}" if cpp else "—"},
        {"label": "Realized PnL", "value": ("+" if pnl >= 0 else "-") + f"${abs(pnl):,.0f}" if pnl is not None else "—"},
    ]


@app.get("/api/summary")
async def api_summary():
    return heavy_cached("panel_summary", panel_summary, ttl=15)


@app.get("/api/health")
async def api_health():
    return {
        "uptime_sec": time.time() - started_at,
        "markets": len(symbols),
        "books": {"rh": len(rh.books), "core": len(core.books)},
        "accounts": {"rh": rh.account_index, "core": core.account_index},
        "telegram": {"enabled": bot.enabled, "linked": bool(bot.chat_id)},
        "feeds": feeds_age(),
    }


def run() -> None:
    try:
        import uvloop  # noqa: F401 — ~1000 websocket messages/s, the stock loop costs a lot of CPU
        loop = "uvloop"
    except ImportError:
        loop = "asyncio"
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning", loop=loop)


if __name__ == "__main__":
    run()
