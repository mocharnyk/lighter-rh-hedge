"""Telegram bot: alerts out, commands and inline buttons in.

The first private chat to /start becomes the owner. Alerts go to the owner, or to a group chosen
with /notify_here. Only the owner controls the bot; other group members can see alerts and /status.
"""
import asyncio
import html
import logging
import time

import httpx

from .settings import CONFIG, PUBLIC_URL, TG_CHAT_ID, TG_TOKEN

log = logging.getLogger("telegram")


def usd(v, sign=True) -> str:
    if v is None:
        return "—"
    s = ("+" if v >= 0 else "−") if sign else ("−" if v < 0 else "")
    return f"{s}${abs(v):,.2f}"


def bps(v) -> str:
    return "—" if v is None else f"{v:+.1f} bps"


def esc(s) -> str:
    return html.escape(str(s))


def link_button(text="📊 Відкрити трекер"):
    return {"text": text, "url": PUBLIC_URL}


class Watchlist:
    """Tickers the owner wants entry alerts for. Lives in the kv table so the site and bot share it."""

    def __init__(self, store):
        self.store = store

    def get(self) -> list[str]:
        return [s for s in (self.store.get("watchlist", "") or "").split(",") if s]

    def _list(self, key: str) -> set[str]:
        return {s for s in (self.store.get(key, "") or "").split(",") if s}

    def set(self, symbols) -> list[str]:
        clean = sorted({s.strip().upper() for s in symbols if s and s.strip()})
        removed = set(self.get()) - set(clean)
        auto = self._list("auto_added")
        if removed & auto:   # the user dropped an auto-added ticker: don't add it back this week
            self.store.set("auto_skip", ",".join(sorted(self._list("auto_skip") | (removed & auto))))
            self.store.set("auto_added", ",".join(sorted(auto - removed)))
        self.store.set("watchlist", ",".join(clean))
        return clean

    # auto mode: keep this week's earnings tickers in the list, drop last week's
    @property
    def auto(self) -> bool:
        return self.store.get("auto_watch", "1") == "1"

    @auto.setter
    def auto(self, on: bool) -> None:
        self.store.set("auto_watch", "1" if on else "0")

    def sync_auto(self, wanted: list[str], week: str) -> list[str]:
        if self.store.get("auto_week") != week:   # new points week: forget last week's skips
            self.store.set("auto_week", week)
            self.store.set("auto_skip", "")
        if not self.auto:
            return []
        added, skip, wanted = self._list("auto_added"), self._list("auto_skip"), set(wanted)
        target = wanted - skip
        current = set(self.get())
        new = (current - (added - target)) | target
        if new != current:
            self.store.set("watchlist", ",".join(sorted(new)))
        self.store.set("auto_added", ",".join(sorted(target)))
        return sorted(target - current)

    def add(self, sym: str) -> list[str]:
        return self.set(self.get() + [sym])

    def remove(self, sym: str) -> list[str]:
        return self.set([s for s in self.get() if s != sym.upper()])

    def __contains__(self, sym) -> bool:
        return sym in self.get()


MENU = [{"command": c, "description": d} for c, d in (
    ("status", "Стан акаунтів, зв'язку і авто-хеджу"),
    ("summary", "Підсумок: день / тиждень / весь час"),
    ("best", "Рейтинг входів серед бустів"),
    ("boosts", "Бусти тижня: хто звітує, Premium%"),
    ("watchlist", "Тікери у вибраному"),
    ("watch", "Додати тікер: /watch SYM"),
    ("unwatch", "Прибрати тікер: /unwatch SYM"),
    ("preview", "Приклад сповіщення: /preview SYM"),
    ("live", "Авто-хедж з реальними ордерами на Core"),
    ("dry", "Авто-хедж у тестовому режимі"),
    ("stop", "Вимкнути авто-хедж"),
    ("adopt", "Взяти ринок під хедж: /adopt SYM"),
    ("release", "Бот більше не чіпає ринок: /release SYM"),
    ("guard", "Захист від ліквідації ваших позицій"),
    ("auto", "Авто-трейдер: підсумок і режими"),
    ("fees", "Комісії в розрахунках"),
    ("notify_here", "(у групі) Слати сповіщення сюди"),
    ("notify_me", "Сповіщення в особисті"),
    ("help", "Усі команди з поясненнями"),
)]


class Bot:
    def __init__(self, store):
        self.store = store
        self.watchlist = Watchlist(store)
        self.muted: dict[str, float] = {}   # sym -> entry alerts muted until (unix time)
        self.enabled = bool(TG_TOKEN)
        self.http = httpx.AsyncClient(base_url=f"https://api.telegram.org/bot{TG_TOKEN}", timeout=40)
        self.command_fn = None   # async (text) -> reply or None
        self._outbox: asyncio.Queue | None = None   # messages waiting for the sender task (see send)
        self._sender: asyncio.Task | None = None

    @property
    def owner(self):
        """Private chat id of the owner == their Telegram user id. Only the owner controls the bot."""
        return TG_CHAT_ID or self.store.get("tg_chat")

    @property
    def chat_id(self):
        """Where alerts go: a group set with /notify_here, else the owner's private chat."""
        return self.store.get("tg_alert_chat") or self.owner

    def in_alert_group(self, chat) -> bool:
        group = str(self.store.get("tg_alert_chat") or "")
        return bool(group) and str(chat) == group and group != str(self.owner)

    def is_muted(self, sym: str) -> bool:
        return self.muted.get(sym, 0) > time.time()

    async def send(self, text: str, chat=None, buttons=None) -> None:
        """Queue a message; one background task delivers them in order. Callers never wait on Telegram:
        a 502 from it took ~15 s per message, and the auto trader's loop and the hedger (which sends a card
        under its lock) stood still that long — no exits, no hedge for another market."""
        chat = chat or self.chat_id
        if not self.enabled or not chat or not text:
            return
        if self._outbox is None:
            self._outbox = asyncio.Queue(maxsize=1000)
        if self._sender is None or self._sender.done():
            self._sender = asyncio.create_task(self._deliver())
        try:
            self._outbox.put_nowait((chat, text, buttons))
        except asyncio.QueueFull:
            log.warning("send: %d messages waiting, this one dropped", self._outbox.qsize())

    async def _deliver(self) -> None:
        while True:
            chat, text, buttons = await self._outbox.get()
            for _ in range(2):            # one retry when Telegram is down or rate-limits us
                wait = await self._post(chat, text, buttons)
                if wait is None:
                    break
                await asyncio.sleep(wait)

    async def _post(self, chat, text: str, buttons=None) -> float | None:
        """Send one message now. Seconds to wait before a retry (5xx, 429, network), else None."""
        body = {"chat_id": chat, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True}
        if buttons:
            body["reply_markup"] = {"inline_keyboard": buttons}
        t = time.monotonic()
        try:
            r = await self.http.post("/sendMessage", json=body)
        except Exception as e:
            log.warning("send: %s", e)
            return 3.0
        if time.monotonic() - t > 5:
            log.warning("send took %.0f s", time.monotonic() - t)
        if r.status_code == 200:
            self._log_sent(chat, text)
            return None
        log.warning("send %s: %s", r.status_code, r.text[:200])
        if r.status_code == 429:
            try:
                return min(30.0, float(r.json()["parameters"]["retry_after"]))
            except Exception:
                return 5.0
        return 3.0 if r.status_code >= 500 else None

    def _log_sent(self, chat, text: str) -> None:
        db = getattr(self.store, "db", None)
        if db is None:
            return
        try:
            db.execute("INSERT INTO sent (ts, chat, text) VALUES (?, ?, ?)", (time.time(), str(chat), text))
            db.execute("DELETE FROM sent WHERE ts < ?", (time.time() - 30 * 86400,))
            db.commit()
        except Exception as e:
            log.warning("log sent: %s", e)

    async def handle(self, msg: dict) -> None:
        chat = str((msg.get("chat") or {}).get("id", ""))
        sender = str((msg.get("from") or {}).get("id", ""))
        if not chat:
            return
        if msg.get("migrate_to_chat_id") and chat == str(self.store.get("tg_alert_chat")):
            self.store.set("tg_alert_chat", str(msg["migrate_to_chat_id"]))   # group became a supergroup
            return
        text = (msg.get("text") or "").strip()
        if text.startswith("/"):
            head, _, rest = text.partition(" ")
            text = (head.split("@")[0] + " " + rest).strip()
        private = (msg.get("chat") or {}).get("type") == "private"
        if text == "/start" and private and not self.owner:
            self.store.set("tg_chat", chat)
            await self.send("✅ Підключено. Сюди йтимуть сповіщення трекера.\n/help — команди", chat)
            return
        cmd, _, arg = text.partition(" ")
        if sender != str(self.owner):
            # members of the alert group (the owner's partner) may use every command there,
            # except moving the alerts elsewhere; anyone else is ignored
            if not self.in_alert_group(chat) or cmd in ("/notify_here", "/notify_me"):
                return
        arg = arg.strip().upper()
        if cmd == "/notify_here":
            self.store.set("tg_alert_chat", chat)
            await self.send("✅ Сповіщення трекера тепер ідуть сюди. Керувати ботом можуть усі учасники цієї групи.", chat)
        elif cmd == "/notify_me":
            self.store.set("tg_alert_chat", "")
            await self.send("✅ Сповіщення знову йдуть вам в особисті.", chat)
        elif cmd == "/watch" and arg:
            await self.send(f"⭐️ Вибране: {esc(', '.join(self.watchlist.add(arg)))}", chat)
        elif cmd == "/unwatch" and arg:
            left = self.watchlist.remove(arg)
            await self.send(f"☆ {esc(arg)} прибрано. Вибране: {esc(', '.join(left)) or 'порожньо'}", chat)
        elif cmd == "/watchlist":
            wl = self.watchlist.get()
            await self.send("⭐️ <b>Вибране для сповіщень про вхід</b>\n" + (esc(", ".join(wl)) if wl else
                            "порожньо — сповіщень про вхід немає. Додайте тікери на сайті або /watch SYM"), chat)
        elif self.command_fn:
            reply = await self.command_fn(text)
            if reply:
                await self.send(reply, chat)

    async def handle_callback(self, cq: dict) -> None:
        sender = str((cq.get("from") or {}).get("id", ""))
        data = cq.get("data") or ""
        answer = "Керувати можуть лише учасники групи сповіщень"
        chat = ((cq.get("message") or {}).get("chat") or {}).get("id", "")
        if sender == str(self.owner) or self.in_alert_group(chat):
            action, _, sym = data.partition(":")
            if action == "unwatch":
                self.watchlist.remove(sym)
                answer = f"{sym} прибрано з вибраного"
            elif action == "mute":
                self.muted[sym] = time.time() + 3600
                answer = f"{sym}: тиша на 1 годину"
            else:
                answer = "Невідома дія"
        try:
            await self.http.post("/answerCallbackQuery", json={"callback_query_id": cq["id"], "text": answer})
        except Exception as e:
            log.warning("answerCallbackQuery: %s", e)

    async def set_commands(self) -> None:
        """Menu that pops up on "/": the full list in private chats and groups."""
        groups = [m for m in MENU if m["command"] not in ("notify_me",)]
        for scope, cmds in (({"type": "all_private_chats"}, MENU), ({"type": "all_group_chats"}, groups)):
            try:
                r = await self.http.post("/setMyCommands", json={"commands": cmds, "scope": scope})
                if r.status_code != 200:
                    log.warning("setMyCommands %s: %s", r.status_code, r.text[:200])
            except Exception as e:
                log.warning("setMyCommands: %s", e)

    async def poll(self) -> None:
        if not self.enabled:
            return
        await self.set_commands()
        offset = int(self.store.get("tg_offset", "0"))
        while True:
            try:
                r = await self.http.get("/getUpdates", params={
                    "offset": offset, "timeout": 30, "allowed_updates": '["message","callback_query"]'})
                for upd in r.json().get("result", []):
                    offset = upd["update_id"] + 1
                    self.store.set("tg_offset", str(offset))
                    if "callback_query" in upd:
                        await self.handle_callback(upd["callback_query"])
                    else:
                        await self.handle(upd.get("message") or {})
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("poll: %s", e)
                await asyncio.sleep(5)


# --- message layouts -----------------------------------------------------

def _cap_bps() -> float:
    return float(CONFIG.get("picker", {}).get("max_cycle_cost_bps", 1.0))


def book_line(r: dict) -> str:
    """How big a leg the books take with the cycle within the cap ("" when the scanner did not measure it)."""
    mx = r.get("max_usd")
    if mx is None:
        return ""
    if mx <= 0:
        return f"📏 Стакан не тримає коло ≤ {_cap_bps():g} bps навіть на $250\n"
    return f"📏 По стакану можна до <b>{usd(mx, False)}</b> на ногу (коло ≤ {_cap_bps():g} bps)\n"


def entry_message(r: dict, size_usd: float, window_h: float):
    boost = " · 2.5x" if r["boosted"] else ""
    text = (
        f"📈 <b>ВХІД · {esc(r['sym'])}</b>  <i>{esc(r['cls_label'])}{boost}</i>\n"
        f"{esc(r['dir_label'])}\n"
        f"\n"
        f"Коло коштуватиме ≈ <b>{usd(r['expected_usd'])}</b> ({bps(r['expected_bps'])}) на {usd(size_usd, False)} на ногу\n"
        f"{book_line(r)}"
        f"Спред у зоні входу: кращий за <b>{r['pct'] * 100:.0f}%</b> останньої {window_h:g} год (як на графіку)\n"
        f"Вхід зараз: {bps(r['entry_bps'])}\n"
        f"Спред {bps(r['spread_bps'])} · медіана {bps(r['median_bps'])}\n"
        f"Фандинг {usd(r['funding_day_usd'])}/добу"
    )
    buttons = [[link_button(), {"text": "🔕 1 год", "callback_data": f"mute:{r['sym']}"},
                {"text": "☆ Прибрати", "callback_data": f"unwatch:{r['sym']}"}]]
    return text, buttons


def held_for(p: dict, hours: float | None = None) -> str:
    """"1г05хв" since the position's first entry (p["opened"], ms) or from `hours`; "" when unknown."""
    if p.get("opened"):
        hours = (time.time() - p["opened"] / 1000) / 3600
    if hours is None:
        return ""
    m = int(hours * 60)
    return f"{m // 1440}д {m // 60 % 24}г" if m >= 1440 else f"{m // 60}г{m % 60:02d}хв"


def held_line(p: dict, hours: float | None = None) -> str:
    h = held_for(p, hours)
    return f"\n⏱ У позиції {h}" if h else ""


def exit_message(p: dict):
    text = (
        f"💰 <b>КОЛО В ПЛЮС · {esc(p['sym'])}</b>\n"
        f"Якщо закрити зараз, усе коло: <b>{usd(p.get('if_closed_usd'))}</b> (з фандингом і комісіями)\n"
        f"Закладено на вході {usd(p.get('locked_usd'))} · вихід зараз {usd(p.get('exit_now_usd'))} · "
        f"фандинг {usd(p.get('funding_usd') or 0)}\n"
        f"Спред {bps(p['spread_bps'])}{held_line(p)}"
    )
    return text, [[link_button(), {"text": "🔕 1 год", "callback_data": f"mute:{p['sym']}"}]]


def unhedged_message(p: dict):
    legs = []
    for name, leg in (("RH", p.get("rh")), ("Core", p.get("core"))):
        legs.append(f"{name}: " + (f"{'лонг' if leg['qty'] > 0 else 'шорт'} {abs(leg['qty']):g}" if leg else "немає"))
    text = (
        f"🚨 <b>{esc(p['status'].upper())} · {esc(p['sym'])}</b>\n"
        f"{' · '.join(legs)}\n"
        f"Перекос {p['skew_pct']:.1f}% ({usd(p['skew_usd'], False)})"
    )
    return text, [[link_button()]]


def liq_message(p: dict, leg: str, dist: float):
    return f"🟥 <b>ЛІКВІДАЦІЯ БЛИЗЬКО · {esc(p['sym'])} {leg}</b>\nДо ліквідації {dist:.1f}%", [[link_button()]]


def margin_message(acc: dict):
    return (f"🟥 <b>МАРЖА · {esc(acc['label'])}</b>\nЗайнято {acc['margin_used_pct']:.0f}% · "
            f"баланс {usd(acc['total'], False)} · вільно {usd(acc['available'], False)}"), [[link_button()]]


def stale_message(name: str, age: float):
    return f"⚠️ <b>ДАНІ ЗАПІЗНЮЮТЬСЯ</b>\n{esc(name)}: немає оновлень {age:.0f} c. Авто-хедж чекає.", None


class Alerts:
    """Edge-triggered alerts with per-key cooldowns. Entry alerts only for the watchlist."""

    def __init__(self, bot: Bot):
        self.bot = bot
        self.last: dict[str, float] = {}
        self.first_seen: dict[str, float] = {}
        self.cfg = CONFIG["alerts"]
        self.exclude_fn = lambda: set()   # markets whose entries the picker announces instead
        self.streak: dict[str, int] = {}

    def _due(self, key: str, cooldown_min: float) -> bool:
        now = time.time()
        if now - self.last.get(key, 0) >= cooldown_min * 60:
            self.last[key] = now
            return True
        return False

    def collect(self, rows, pairs, accounts, feeds_age, size_usd, window_h) -> list:
        c = self.cfg
        out = []
        for name, age in feeds_age.items():
            if age is not None and age > c["feed_stale_sec"] and self._due(f"stale:{name}", 15):
                out.append(stale_message(name, age))
        for acc in accounts:
            if acc and acc["margin_used_pct"] >= c["margin_used_pct"] and self._due(f"margin:{acc['label']}", c["repeat_urgent_min"]):
                out.append(margin_message(acc))
        for p in pairs:
            sym = p["sym"]
            if p["status"] != "хедж":
                self.first_seen.setdefault(sym, time.time())
                if time.time() - self.first_seen[sym] >= c["unhedged_sec"] and self._due(f"hedge:{sym}", c["repeat_urgent_min"]):
                    out.append(unhedged_message(p))
            else:
                self.first_seen.pop(sym, None)
            for leg, key in (("RH", "liq_dist_rh_pct"), ("Core", "liq_dist_core_pct")):
                v = p.get(key)
                if v is not None and v < c["liq_distance_pct"] and self._due(f"liq:{sym}:{leg}", c["repeat_urgent_min"]):
                    out.append(liq_message(p, leg, v))
            # the whole cycle (entry + exit now + funding) is in plus. Not the exit leg alone: when RH trades
            # below Core, the exit leg of a short-RH position is positive by construction right after entry.
            # Checked every 10 s; must hold for two checks in a row so a one-tick blip is ignored.
            x = p.get("if_closed_usd")
            k = f"exitplus:{sym}"
            hit = c["exit"] and p["status"] == "хедж" and x is not None and x > c.get("exit_min_usd", 0)
            self.streak[k] = self.streak.get(k, 0) + 1 if hit else 0
            if self.streak[k] >= 2 and not self.bot.is_muted(sym) and self._due(f"exit:{sym}", c["exit_cooldown_min"]):
                out.append(exit_message(p))
        if c["entry"]:
            held = {p["sym"] for p in pairs}
            watch = set(self.bot.watchlist.get()) - self.exclude_fn()
            for r in rows:
                sym = r["sym"]
                k = f"entryzone:{sym}"
                # the same cost cap as the boosted-market alerts: the cycle may cost at most max_cycle_cost_bps
                hit = r["signal"] == "входити" and r.get("expected_bps") is not None \
                    and r["expected_bps"] >= -_cap_bps()
                self.streak[k] = self.streak.get(k, 0) + 1 if hit else 0
                # entry zone must hold for consecutive checks (10 s apart): a one-tick spike is not a signal
                if sym not in watch or sym in held or self.bot.is_muted(sym) or self.streak[k] < 2:
                    continue
                if self._due(f"entry:{sym}", c["entry_cooldown_min"]):
                    out.append(entry_message(r, size_usd, window_h))
        return out

    async def check(self, rows, pairs, accounts, feeds_age, size_usd=None, window_h=12) -> None:
        size_usd = size_usd or CONFIG["default_size_usd"]
        for text, buttons in self.collect(rows, pairs, accounts, feeds_age, size_usd, window_h)[:8]:
            await self.bot.send(text, buttons=buttons)
