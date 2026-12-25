"""Auto trader: catch the top entry zones a human cannot react to in time.

Every few seconds it looks at the configured markets in their hedge-boost direction:
  enter  — spread in the entry zone for consecutive checks, a round trip no dearer than max_cost_bps and
           the cycle expected ≥ min_expected_bps (the trader's own rule: enter at ≈ −$0.10 per $4k);
           built in chunks up to max_usd per leg, a new chunk only at an entry no worse than the last;
  exit   — only with a plus: the whole cycle (entry + exit + funding) ≥ profit_bps of the size;
           the losing exits are the stop, the max hold and the liquidation guard.
Money: no top-ups. Bot margin (at `leverage`) plus manual margin stays within max_margin_pct of each
account; a leg closer than liq_close_pct to liquidation is closed at once, even at a small minus.

Modes
  dry  — nothing is sent. Fills are simulated on the live books with a delay (RH after dry_rh_latency_sec,
         Core after dry_core_latency_sec), the way a real order and the Core hedge land.
  live — a market IOC order on RH through the RH API key; the Core leg is placed by the Hedger, which
         mirrors every RH change (so the bot never hedges twice). Small sizes (live_chunk_usd,
         live_max_usd), one order in flight per market, an hourly order cap, real margin and real
         liquidation distances. /auto off stops new orders; /auto close closes the bot's positions.
Markets with a manual position are left alone.
"""
import asyncio
import bisect
import datetime as dt
import json
import logging
import time
from collections import deque
from zoneinfo import ZoneInfo

from . import engine
from .engine import ZONES
from .maker_exit import MakerExit
from .odds import reversion_odds
from .settings import CONFIG, DIR_LABEL
from .telegram import bps, esc, usd

log = logging.getLogger("auto")

DEFAULTS = {"tick_sec": 3, "chunk_usd": 1000, "max_usd": 3000, "max_positions": 3, "min_expected_bps": -0.25,
            "confirm_runs": 2, "chunk_gap_sec": 60, "exit_min_usd": 0.0, "stop_usd": 5.0, "stop_per_usd": 1000, "thin_depth_usd": 30000, "exclude_symbols": [], "max_hold_hours": 48,
            "reentry_cooldown_min": 10, "min_premium_pct": 80,
            "entry_pct": 0.65, "max_cost_bps": 6.0, "profit_bps": 0.25, "min_odds": 0, "odds_hours": 6,
            "zone_exit": False,
            # exits on a quote blip fill at a worse price seconds later (Core lands ~4 s after the signal):
            # a plus must hold exit_hold_sec, a stop stop_hold_sec; while a market jolts (its spread moved more
            # than jolt_bps within jolt_sec) the bot neither enters nor exits, except the liquidation guard
            "exit_hold_sec": 10, "stop_hold_sec": 120,
            # a position held stale_hours may exit at a small minus (down to -stale_loss_per_1k per $1k of leg) to free the slot
            "stale_hours": 6, "stale_loss_per_1k": 0.25,
            # a cycle this far above its target (per $1k of leg) leaves at once: the fill delay
            # (live: a few cents) can't take it below the target, so a short spike is not wasted
            "exit_cushion_per_1k": 0.10,
            # not a scalper: the AVERAGE hold of the last avg_hold_n cycles (this one included) stays
            # >= min_hold_min; a quick plus is fine while long holds keep the average up, otherwise a position
            # younger than min_hold_min leaves only on a big plus (>= early_exit_usd). Stop and liq guard as always
            "avg_hold_n": 20,
            # account guard: all positions moving together against one account; below block_pct no new
            # entries, below close_pct the bot closes its own positions (largest first) until resume_pct
            "acct_block_pct": 20, "acct_close_pct": 12, "acct_resume_pct": 15,
            "min_hold_min": 30, "early_exit_usd": 0.50, "jolt_bps": 8.0, "jolt_sec": 60,
            # no top-ups: the bot lives inside the existing balances
            "leverage": 5, "max_margin_pct": 60, "mmf": 0.03, "liq_close_pct": 10,
            # dry run: when the legs would really fill after the signal
            "dry_rh_latency_sec": 1, "dry_core_latency_sec": 4,
            # live: start small
            "live_chunk_usd": 300, "live_max_usd": 900, "live_slippage_pct": 0.15, "live_fill_wait_sec": 10,
            "live_max_orders_per_hour": 60,
            # entries and exits in plus send RH at the signal's own price (± this slack) instead of
            # live_slippage_pct; a gone price → no fill, retried after live_miss_pause_sec. 0 = off
            "live_tight_bps": 0.5, "live_miss_pause_sec": 10,
            # limit (maker) exit test on RH, see maker_exit.py
            "maker_exit_on": False, "maker_exit_symbols": [], "maker_exit_max": 1, "maker_exit_wait_sec": 20,
            "maker_exit_improve_ticks": 1, "maker_exit_max_orders": 10, "maker_exit_cooldown_sec": 120,
            # markets the bot keeps room for while it has no position there (a slot + margin for one chunk)
            "reserve_symbols": [],
            # hourly hedge boost: an hour's side is only clear once its funding rates settle, so no new entries
            # or adds in the first hour_settle_min minutes of every hour. 0 = off
            "hour_settle_min": 0,
            # once the day's closed cycles (display_tz day, as in the daily summary) cost this much, no new
            # entries until midnight; open positions are managed as usual. 0 = off
            "day_loss_limit_usd": 0.0}

MODES = ("off", "dry", "live")
BAD_FILL = "кривий вхід: проковзування списано, решта кола в 0"
TIGHT_EXITS = ("коло в плюс", "довго в позиції, коло майже в 0", "зона виходу", BAD_FILL)
ICON = {"коло в плюс": "💰", "зона виходу": "🔵", "стоп": "🛑", "задовго": "⏳", "захист від ліквідації": "🛡",
        "вручну": "✋", "вручну з дашборду": "✋", "закрито вручну на біржі": "✋", BAD_FILL: "🩹", "не вдалося захеджувати": "🚨","захист рахунку": "🛡"}
# the reason as a few words in the Telegram close line; the usual exits ("коло в плюс") say nothing
SHORT_REASON = {"коло в плюс": "", "зона виходу": "", "довго в позиції, коло майже в 0": "довго в позиції",
                BAD_FILL: "кривий вхід", "задовго": "48 год у позиції", "вручну з дашборду": "вручну",
                "закрито вручну на біржі": "вручну на біржі"}


def cfg() -> dict:
    return {**DEFAULTS, **CONFIG.get("auto", {})}


def regime_start(c: dict, key: str = "regime_start") -> float:
    """Unix time the current boosted direction started (config "regime_start", ISO), 0 if unknown."""
    v = c.get(key)
    if not v:
        return 0.0
    try:
        return dt.datetime.fromisoformat(v.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def sides(direction: str, opening: bool):
    """(RH side, Core side) of the market orders that open (or close) a position."""
    s = ("buy", "sell") if direction == "long_rh" else ("sell", "buy")
    if not opening:
        s = tuple("sell" if x == "buy" else "buy" for x in s)
    return s


def cash_of(direction: str, opening: bool, p_rh: float, p_co: float, qty: float, fee: float) -> float:
    """Cash of both legs (+ received, − paid), fees included."""
    s_rh, s_co = sides(direction, opening)
    return ((p_rh if s_rh == "sell" else -p_rh) + (p_co if s_co == "sell" else -p_co)) * qty - fee * qty * p_co


def leg_cash(rh, core, sym: str, direction: str, qty: float, opening: bool):
    """Cash of crossing both books for qty right now. (None, None, None) if a book is thin."""
    s_rh, s_co = sides(direction, opening)
    p_rh, p_co = rh.fill(sym, s_rh, qty), core.fill(sym, s_co, qty)
    if p_rh is None or p_co is None:
        return None, None, None
    return cash_of(direction, opening, p_rh, p_co, qty, engine._fees(rh, core, sym)), p_rh, p_co


class AutoTrader:
    def __init__(self, rh, core, store, bot, boosts, scanner_fn, pairs_fn, accounts_fn=lambda: [],
                 hedger_fn=lambda: None, orders=None, fills_fn=None):
        self.rh, self.core, self.store, self.bot, self.boosts = rh, core, store, bot, boosts
        # (t0_ms, t1_ms) -> our real trades on both venues (the journal); live results come from these
        self.fills_fn = fills_fn
        self.finalize: list[dict] = json.loads(store.get("auto_finalize", "[]") or "[]")
        self.scanner_fn, self.pairs_fn, self.accounts_fn, self.hedger_fn = scanner_fn, pairs_fn, accounts_fn, hedger_fn
        self.blocked = ""            # why new entries are paused
        self.in_zone: dict[str, int] = {}
        self.zone_side: dict[str, str] = {}             # the side in_zone was counted for
        self.exit_runs: dict[str, int] = {}
        self.closed_at: dict[str, float] = {}
        self.odds_cache: dict[str, tuple] = {}
        self.pending: dict[str, dict] = {}      # sym -> an open/close whose fills have not landed yet
        self._closing: set[str] = set()         # a close being sent right now (the tick and the dashboard race)
        self._entering: set[str] = set()        # a new entry's RH order in flight (not in pending/positions yet)
        self.naked_since: dict[str, float] = {}  # since when RH has a leg Core has not mirrored
        self.naked_try: dict[str, float] = {}    # last attempt to close such a leg
        self.gone_runs: dict[str, int] = {}     # ticks a live position has been missing on RH (closed by hand)
        self.acct_risk: list[dict] = []         # per account: label, move_to_liq_pct (fresh data only)
        self.acct_cut = False                   # the account guard is closing bot positions
        self.acct_alert_ts = 0.0
        self.acct_cut_ts = 0.0
        self.acct_paused = False                # new entries paused by the account guard (told once per pause)
        self.acct_pause_told = False
        self.announce: dict[str, dict] = {}     # sym -> new live entry waiting for its Core hedge to say "зайшов"
        self.missed: dict[str, float] = {}      # sym -> when a tight RH order last missed its price
        self.miss_count = 0
        self.orders = orders                    # RhOrders: the shared RH signer (live mode)
        self.pairs_by: dict[str, dict] = {}
        self.exit_since: dict[str, tuple] = {}            # sym -> (exit reason, since when it has held)
        self.watch: list[dict] = []                       # what the bot sees per market (for the dashboard)
        self._day_cache: tuple | None = None              # (day start, checked at, $ spent today)
        self._day_peak: dict | None = None                # {"day", "usd"}: the day's highest cost so far (kept in kv)
        self._day_limited = ""                            # the day the day limit stopped entries ('' = not now)
        self.spread_hist: dict[str, deque] = {}           # sym -> recent (ts, spread bps), for the jolt check
        store.db.execute("""CREATE TABLE IF NOT EXISTS auto_cycles (id INTEGER PRIMARY KEY AUTOINCREMENT,
            sym TEXT, direction TEXT, mode TEXT, opened INTEGER, closed INTEGER, max_usd REAL, chunks INTEGER,
            pnl_usd REAL, funding_usd REAL, reason TEXT, entry_bps REAL, exit_spread_bps REAL)""")
        # the cycle as valued at the exit signal: pnl − signal_usd = what the fill delay cost
        for t in ("auto_cycles", "auto_cycles_archive"):
            have = [r[1] for r in store.db.execute(f"PRAGMA table_info({t})")]
            if have and "signal_usd" not in have:
                store.db.execute(f"ALTER TABLE {t} ADD COLUMN signal_usd REAL")
            # what the bot saw at each entry (expected, zone, costs, depth...), to tune the entry rules later
            if have and "entry_signal" not in have:
                store.db.execute(f"ALTER TABLE {t} ADD COLUMN entry_signal TEXT")
        store.db.commit()
        self.positions: dict[str, dict] = json.loads(store.get("auto_positions", "{}") or "{}")
        self.mk = MakerExit(self)                         # the limit-exit test (one position at a time)
        self._new_rules()

    def _new_rules(self) -> None:
        """New selection rules = a fresh paper record: earlier cycles move to auto_cycles_archive (kept, not
        counted) and paper positions opened under the old rules are dropped. Live positions are never dropped."""
        ver = str(cfg().get("rules_version", 1))
        if self.store.get("auto_rules", "1") == ver:
            return
        db = self.store.db
        db.execute("CREATE TABLE IF NOT EXISTS auto_cycles_archive AS SELECT *, '' AS rules FROM auto_cycles WHERE 0")
        cols = ", ".join(r[1] for r in db.execute("PRAGMA table_info(auto_cycles)"))
        db.execute(f"INSERT INTO auto_cycles_archive ({cols}, rules) SELECT {cols}, ? FROM auto_cycles",
                   (self.store.get("auto_rules", "1"),))
        db.execute("DELETE FROM auto_cycles")
        db.commit()
        self.positions = {k: p for k, p in self.positions.items() if p.get("live")}
        self._save()
        self.store.set("auto_rules", ver)
        log.info("auto: rules v%s, paper record restarted", ver)

    # --- state ---------------------------------------------------------------

    @property
    def mode(self) -> str:
        m = self.store.get("auto_mode", "dry")
        return m if m in MODES else "dry"

    def live_blocker(self) -> str | None:
        why = self.orders.ready() if self.orders else "немає API-ключа RH на сервері"
        if why:
            return why
        h = self.hedger_fn()
        if h is None or h.mode != "live":
            return "авто-хедж Core не в live (/live): без нього нога Core не відкриється"
        return None

    def set_mode(self, mode: str) -> str:
        c = cfg()
        if mode not in MODES:
            return "Невідомий режим. /auto dry · /auto live · /auto off · /auto close"
        if mode == "live":
            why = self.live_blocker()
            if why:
                return f"🤖 Не можу увімкнути живий режим: {esc(why)}"
            paper = [s for s, p in self.positions.items() if not p.get("live")]
            for s in paper:   # paper positions do not exist on the exchange: drop them
                del self.positions[s]
            self._save()
            self.store.set("auto_mode", "live")
            return (f"🤖⚡️ <b>ЖИВИЙ РЕЖИМ</b>: ордери на RH через API, Core хеджує авто-хедж.\n"
                    f"Шматки {usd(self.chunk(c), False)} до {usd(self.max_usd(c), False)} на ногу, до {c['max_positions']} позицій, "
                    f"маржа ≤ {c['max_margin_pct']:g}% кожного акаунта, закриття за {c['liq_close_pct']:g}% до ліквідації, "
                    f"стоп {usd(-c['stop_usd'])} на {usd(c['stop_per_usd'], False)} ноги." + (f"\nПаперові позиції скинуто: {', '.join(paper)}" if paper else "")
                    + "\nЗупинити нові ордери: /auto off · закрити позиції бота: /auto close")
        self.store.set("auto_mode", mode)
        if mode == "off":
            live = [s for s, p in self.positions.items() if p.get("live")]
            return ("🤖 Авто-трейдер вимкнено: нових ордерів не буде."
                    + (f"\nВідкриті живі позиції бота лишаються (захеджовані): {', '.join(live)}. Закрити: /auto close"
                       if live else "") + "\nУвімкнути: /auto dry або /auto live")
        return (f"🤖 Авто-трейдер: <b>сухий режим</b>. Нічого не торгує; ціни бере з затримкою "
                f"(RH {c['dry_rh_latency_sec']:g} с, Core {c['dry_core_latency_sec']:g} с), як у реальності.\n"
                f"Шматки {usd(c['chunk_usd'], False)} до {usd(c['max_usd'], False)} на ногу. Підсумок: /auto")

    def chunk(self, c: dict, sym: str | None = None) -> float:
        """One entry/add. With a market given: normal markets take normal_chunk_usd (a smaller piece costs less
        on the book, so more moments pass the entry filter); deep_symbols keep the full chunk."""
        base = min(c["chunk_usd"], c["live_chunk_usd"]) if self.mode == "live" else c["chunk_usd"]
        if sym is None or sym in c.get("deep_symbols", []) or not c.get("normal_chunk_usd"):
            return base
        return min(base, c["normal_chunk_usd"])

    def scan_rows(self, c: dict) -> dict:
        """Scanner rows, each market valued at its own chunk size."""
        small, big = self.chunk(c, ""), self.chunk(c)
        rows = {r["sym"]: r for r in self.scanner_fn(small, ZONES["window_hours"])}
        if small != big:
            deep = set(c.get("deep_symbols", []))
            rows.update({r["sym"]: r for r in self.scanner_fn(big, ZONES["window_hours"]) if r["sym"] in deep})
        return rows

    def max_usd(self, c: dict, sym: str | None = None) -> float:
        """Largest leg; deep_symbols (books that take it without moving: the cost per $ stays the same)
        go up to deep_max_usd."""
        base = min(c["max_usd"], c["live_max_usd"]) if self.mode == "live" else c["max_usd"]
        deep = bool(sym and sym in c.get("deep_symbols", []))
        if deep:
            base = max(base, c.get("deep_max_usd") or 0)
        bs = c.get("balance_sizing") or {}
        cap = self.balance_cap(c) if bs else None
        if cap is None:            # balances unknown: the configured ceilings
            return base
        step = bs.get("round_usd") or 500
        lim = cap * (bs.get("deep_share", 0.5) if deep else bs.get("normal_share", 0.25))
        return min(base, lim // step * step)

    def balance_cap(self, c: dict) -> float | None:
        """All bot legs one account can carry: the smaller balance × leverage × max_margin_pct.
        None while a balance is unknown. Cached for a second (asked per market per tick)."""
        now = time.time()
        hit = getattr(self, "_cap_cache", None)
        if hit and now - hit[0] < 1:
            return hit[1]
        tot = [a.get("total") for a in (self.accounts_fn() or []) if a]
        cap = min(tot) * c["leverage"] * c["max_margin_pct"] / 100 if len(tot) == 2 and all(tot) else None
        self._cap_cache = (now, cap)
        return cap

    @staticmethod
    def stop_for(notional: float, c: dict) -> float:
        """Stop in $ grows with the position: stop_usd per stop_per_usd of leg ($5 per $1000), never below stop_usd."""
        per = c.get("stop_per_usd") or 0
        return c["stop_usd"] * max(1.0, notional / per) if per else c["stop_usd"]

    def next_chunk(self, c: dict, have: float, r: dict | None = None) -> float:
        """Size of the next chunk: a full one, or what is left up to max_usd (1000 base + a 500 add).
        0 when the position is full (less than $50 left), or on a thin market (book under thin_depth_usd:
        one chunk there, no adds)."""
        if have and r is not None and r.get("depth_usd", 0) < c.get("thin_depth_usd", 0):
            return 0.0
        sym = r.get("sym") if r else None
        left = self.max_usd(c, sym) - have
        if left < 50:
            return 0.0
        size = self.chunk(c, sym)
        bs = c.get("book_sizing") or {}
        if bs and r is not None:
            by_book = self.book_chunk(c, r, min(left, bs.get("max_order_usd") or left))
            if by_book:
                size = max(size, by_book)
        return min(size, left)

    def book_chunk(self, c: dict, r: dict, hi: float) -> float | None:
        """book_sizing: the largest piece (in step_usd steps, up to hi) at which this cycle, valued on the books
        right now at that size, still passes the bot's own entry filters — the expected result at least the
        market's min_expected_bps and the round trip no dearer than max_cost_bps. None when it cannot be
        valued (outside the entry zone, no history or no price)."""
        sym = r.get("sym")
        if not sym or r.get("adv_bps") is None or r.get("pct") is None or r["pct"] < c["entry_pct"]:
            return None
        m_co = self.core.mid(sym)
        if not m_co:
            return None
        floor_bps, max_cost = self.min_expected(c, sym, r), c["max_cost_bps"]

        def ok(size: float) -> bool:
            e, x = engine.round_trip_edges(self.rh, self.core, sym, r["direction"], size / m_co, m_co)
            if e is None:
                return False
            rt = (e + x) * 1e4
            return rt + r["adv_bps"] >= floor_bps and -rt <= max_cost

        step = (c.get("book_sizing") or {}).get("step_usd") or 250
        lo, top = 0, int(hi // step)          # a bigger fill only costs more, so the answer is a threshold
        while lo < top:
            mid = (lo + top + 1) // 2
            if ok(mid * step):
                lo = mid
            else:
                top = mid - 1
        return lo * step

    def _save(self) -> None:
        self.store.set("auto_positions", json.dumps(self.positions))

    # --- valuation -----------------------------------------------------------

    def value(self, p: dict) -> dict:
        """Mark a position: exit now and the whole cycle if closed now."""
        qty = sum(c["qty"] for c in p["chunks"])
        entry = sum(c["cash"] for c in p["chunks"])
        exit_cash, _, _ = leg_cash(self.rh, self.core, p["sym"], p["direction"], qty, opening=False)
        m_rh, m_co = self.rh.mid(p["sym"]), self.core.mid(p["sym"])
        notional = sum(c["usd"] for c in p["chunks"])
        pr = self.pairs_by.get(p["sym"]) or {}
        if p.get("live") and pr.get("status") == "хедж" and pr.get("locked_usd") is not None \
                and pr.get("exit_now_usd") is not None:
            # live: the exchange's own entry prices (what really filled), as on the Positions page —
            # not the books read after our order had already moved them
            entry, exit_cash = pr["locked_usd"] - p.get("entry_fees", 0.0), pr["exit_now_usd"]
            real = self._fills_entry(p, pr)
            if real is not None:
                entry = real
        out = {"qty": qty, "usd": notional, "entry_usd": entry, "exit_now_usd": exit_cash,
               "funding_usd": p.get("funding", 0.0),
               "spread_bps": (m_rh - m_co) / m_co * 1e4 if m_rh and m_co else None, "if_closed_usd": None}
        if exit_cash is not None:
            out["if_closed_usd"] = entry + exit_cash + out["funding_usd"]
        out["liq_pct"] = self.liq_distance(p)
        return out

    def liq_distance(self, p: dict):
        """% the price may still move before the nearer leg is liquidated. Paper: at the configured leverage
        (each account sees its own leg: a hedge is neutral overall but one side loses on a move).
        Live: the exchange's own liquidation prices, whichever is nearer."""
        c = cfg()
        if p.get("live"):
            pr = self.pairs_by.get(p["sym"]) or {}
            vals = [x for x in (pr.get("liq_dist_rh_pct"), pr.get("liq_dist_core_pct")) if x is not None]
            if vals:
                return min(vals)
        qty = sum(x["qty"] for x in p["chunks"])
        if not qty:
            return None
        a_rh = sum(x["rh"] * x["qty"] for x in p["chunks"]) / qty
        a_co = sum(x["core"] * x["qty"] for x in p["chunks"]) / qty
        m_rh, m_co = self.rh.mid(p["sym"]), self.core.mid(p["sym"])
        if not m_rh or not m_co:
            return None
        # paper legs as if isolated at paper_leverage (the real accounts are cross margin: live uses their prices)
        k = 1 / c.get("paper_leverage", 5) - c["mmf"]
        if p["direction"] == "long_rh":
            liq_rh, liq_co = a_rh * (1 - k), a_co * (1 + k)       # long RH falls, short Core rises
            return min((m_rh - liq_rh) / m_rh, (liq_co - m_co) / m_co) * 100
        liq_rh, liq_co = a_rh * (1 + k), a_co * (1 - k)
        return min((liq_rh - m_rh) / m_rh, (m_co - liq_co) / m_co) * 100

    def bot_notional(self) -> float:
        return sum(x["usd"] for p in self.positions.values() for x in p["chunks"])

    def margin_room(self, add_usd: float, c: dict) -> str:
        """'' if both accounts can carry the new chunk within max_margin_pct of their balance; else why not.
        Paper positions are not on the accounts, so their margin is added; live ones already are."""
        paper = sum(x["usd"] for p in self.positions.values() if not p.get("live") for x in p["chunks"])
        need = (paper + add_usd) / c["leverage"]
        for a in self.accounts_fn() or []:
            if not a or not a.get("total"):
                continue
            used = a["total"] * a.get("margin_used_pct", 0) / 100
            if (used + need) / a["total"] * 100 > c["max_margin_pct"]:
                return (f"мало маржі на {a['label']}: ${used:,.0f} зайнято + ${need:,.0f} бот > "
                        f"{c['max_margin_pct']:g}% від ${a['total']:,.0f}")
        return ""

    # --- loop ----------------------------------------------------------------

    async def tick(self, now: float | None = None) -> None:
        now = now or time.time()
        c = cfg()
        pairs = self.pairs_fn()
        self.pairs_by = {p["sym"]: p for p in pairs}
        await self._settle_all(now, c)
        await self._finalize(now)
        await self._announce(now)
        await self.mk.tick(now)
        await self._account_guard(now, c)       # also when off: live positions stay on the accounts
        if self.mode == "off":
            return
        rows = self.scan_rows(c)
        mine = set(self.positions) | set(self.pending)
        manual = [p for p in pairs if p["sym"] not in mine and (p.get("rh") or p.get("core"))]
        real = {p["sym"] for p in manual}
        self._real = real
        # a manual position close to liquidation: the bot adds nothing until it is safe again
        risky = [f"{p['sym']} {min(x for x in (p.get('liq_dist_rh_pct'), p.get('liq_dist_core_pct')) if x is not None):.0f}%"
                 for p in manual if any(x is not None and x <= CONFIG.get("guard", {}).get("close_pct", 5) * 2
                                        for x in (p.get("liq_dist_rh_pct"), p.get("liq_dist_core_pct")))]
        self.blocked = f"ручна позиція близько до ліквідації ({', '.join(risky)})" if risky else ""
        if self.mode == "live" and self.live_blocker():
            self.blocked = self.live_blocker()
        worst = min(self.acct_risk, key=lambda x: x["pct"]) if self.acct_risk else None
        if worst and worst["pct"] < c["acct_block_pct"]:
            self.blocked = (f"рахунок {worst['label']}: до ліквідації ~{worst['pct']:.0f}% спільного руху "
                            f"(< {c['acct_block_pct']:g}%) — поповни {worst['label']}")
        await self._day_limit(now, c)
        for sym in set(self.universe()) | set(self.positions):
            self._note_spread(sym, now, c)
        dt_h = c["tick_sec"] / 3600
        for p in self.positions.values():   # funding accrues on held positions (estimate)
            d = 1 if p["direction"] == "short_rh" else -1
            rate = d * (self.rh.funding_pct_hour(p["sym"]) - self.core.funding_pct_hour(p["sym"])) / 100
            p["funding"] = p.get("funding", 0.0) + rate * sum(x["usd"] for x in p["chunks"]) * dt_h
        for sym in list(self.positions):
            if sym in self.pending or await self._unhedged(self.positions[sym], now, c):
                continue
            if not await self._gone(self.positions[sym], now, c):
                await self._manage(self.positions[sym], now, c)
        for sym in self.universe():
            r = rows.get(sym)
            if not r or not (r.get("boosted") or r.get("any_side")) or sym in real or sym in self.pending or sym in self.gone_runs \
                    or sym in self.mk.active:
                self.in_zone[sym] = 0
                continue
            await self._maybe_enter(r, now, c)
        order = {"go": 0, "busy": 0, "in": 1, "wait": 2, "skip": 3}
        self.watch = sorted((self._watch_row(s, rows.get(s), real, now, c) for s in self.universe()),
                            key=lambda w: (order[w["state"]], -(w["expected_bps"] if w["expected_bps"] is not None else -1e9)))
        self._save()

    def day_spent(self, now: float) -> float:
        """$ today's closed cycles cost (both venues, fees and funding in): the "витрати" of the daily summary,
        today = since midnight in display_tz. 0 when the day is in plus. Read at most every 30 s."""
        tz = ZoneInfo(CONFIG.get("display_tz") or "Europe/Rome")
        t0 = dt.datetime.fromtimestamp(now, tz).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        hit = self._day_cache
        if hit and hit[0] == t0 and 0 <= now - hit[1] < 30:
            return hit[2]
        try:
            pnl = self.store.db.execute("SELECT COALESCE(SUM(pnl_usd), 0) FROM cycles WHERE closed >= ?",
                                        (int(t0 * 1000),)).fetchone()[0]
        except Exception:          # no journal table (tests, a fresh database)
            pnl = 0.0
        spent = max(0.0, -(pnl or 0.0))
        self._day_cache = (t0, now, spent)
        return spent

    async def _day_limit(self, now: float, c: dict) -> None:
        """day_loss_limit_usd: once today's costs reach it, no new entries until midnight (told once a day).
        The day's highest cost counts: a later win does not reopen entries, raising the limit does."""
        lim = c.get("day_loss_limit_usd") or 0
        day = dt.datetime.fromtimestamp(now, ZoneInfo(CONFIG.get("display_tz") or "Europe/Rome")).date().isoformat()
        if self._day_peak is None:
            self._day_peak = json.loads(self.store.get("auto_day_peak", "{}") or "{}")
        if self._day_peak.get("day") != day:
            self._day_peak = {"day": day, "usd": 0.0}
        spent = self.day_spent(now) if lim else 0.0
        if spent > self._day_peak["usd"] + 1e-9:
            self._day_peak["usd"] = round(spent, 4)
            self.store.set("auto_day_peak", json.dumps(self._day_peak))
        top = self._day_peak["usd"]
        if lim and top >= lim:
            self.blocked = self.blocked or (f"денний ліміт витрат ${lim:g} вичерпано (сьогодні до ${top:.2f}) — "
                                            f"нові входи після 00:00")
            self._day_limited = day
            if self.store.get("auto_day_limit_told", "") != day:
                self.store.set("auto_day_limit_told", day)
                await self.bot.send(f"⛔ 🤖 Денний ліміт витрат ${lim:g} вичерпано: сьогодні ${top:.2f}. "
                                    f"Нових входів до 00:00 немає, відкриті позиції бот веде як завжди.")
        elif self._day_limited:
            why = ("Новий день: денний ліміт витрат скинуто" if self._day_limited != day
                   else f"Денний ліміт витрат тепер ${lim:g}" if lim else "Денний ліміт витрат вимкнено")
            self._day_limited = ""
            await self.bot.send(f"▶️ 🤖 {why}, входи знову йдуть.")

    def _note_spread(self, sym: str, now: float, c: dict) -> None:
        try:
            m_rh, m_co = self.rh.mid(sym), self.core.mid(sym)
        except (KeyError, TypeError, ZeroDivisionError):
            return
        if not m_rh or not m_co:
            return
        h = self.spread_hist.setdefault(sym, deque())
        h.append((now, (m_rh - m_co) / m_co * 1e4))
        while h and now - h[0][0] > c["jolt_sec"]:
            h.popleft()

    def jolt(self, sym: str, c: dict) -> float | None:
        """How far the spread swung within jolt_sec, if more than jolt_bps (a fast market: prices seen now
        are not the prices the legs would fill at). None when calm or the check is off."""
        h = self.spread_hist.get(sym)
        if not c["jolt_bps"] or not h:
            return None
        swing = max(x for _, x in h) - min(x for _, x in h)
        return swing if swing > c["jolt_bps"] else None

    def boosted_week(self) -> set:
        return set(self.boosts.this_week()) if self.boosts else set()

    def universe(self) -> list[str]:
        """This week's earnings-boost markets plus the configured extras."""
        return sorted(self.boosted_week() | set(cfg().get("extra_symbols", [])))

    @staticmethod
    def settling(now: float, c: dict) -> str:
        """hour_settle_min: in the first minutes of an hour its funding rates (so the boosted side) still move."""
        settle = c.get("hour_settle_min") or 0
        if settle and engine.hourly_boost(now) and now % 3600 < settle * 60:
            return f"перші {settle:g} хв години: ставки фандингу ще не встоялись, бік бусту невідомий"
        return ""

    def no_entry(self, r: dict, c: dict, now: float | None = None) -> str:
        """Why the bot does not enter this market now ('' if it may): a pause, the first minutes of an hour
        (the hourly boost side is not settled yet), excluded by hand, or a thin book (the spread there can jump
        100-200 bps and stay; history: 37% of ANTHROPIC entries went 50+ bps against)."""
        now = time.time() if now is None else now
        until = regime_start(c, "entries_paused_until")   # e.g. the first hours after a weekly direction flip
        if until and now < until:
            return "пауза входів до " + dt.datetime.fromtimestamp(until).strftime("%d.%m %H:%M")
        if self.settling(now, c):
            return self.settling(now, c)
        if r["sym"] in c.get("exclude_symbols", []):
            return "виключено: спред стрибає на 100+ bps і не завжди повертається"
        if r.get("depth_usd", 0) < max(self.chunk(c, r["sym"]), c.get("thin_depth_usd", 0)):
            return f"тонкий стакан (${r.get('depth_usd', 0) / 1000:,.0f}k < ${c.get('thin_depth_usd', 0) / 1000:,.0f}k) — не входить"
        return ""

    @staticmethod
    def min_expected(c: dict, sym: str, r: dict | None = None) -> float:
        """Entry threshold for one market. The Core hedge slips very differently by market (since 20.11: MU,
        SKHY, COIN ~0.5-1.4 bps a hedge, QQQ/NVDA/AMD/XAG ~0-0.5), so each may have its own; else the default.
        Equal funding rates (row any_side): no 2.5x boost that hour, fewer points per $, so the entry must be
        cheaper — at least min_expected_bps_equal, and never looser than the market's usual threshold."""
        base = (c.get("min_expected_bps_by_symbol") or {}).get(sym, c["min_expected_bps"])
        equal = c.get("min_expected_bps_equal")
        return max(base, equal) if equal is not None and r and r.get("any_side") else base

    def _entry_ok(self, r: dict, c: dict, now: float | None = None) -> bool:
        prem = ((getattr(self.boosts, "premium", {}) or {}).get(r["sym"]) or {}).get("pct")
        return (not self.no_entry(r, c, now) and r.get("pct") is not None and r["pct"] >= c["entry_pct"]
                and r.get("now_rt_bps") is not None and -r["now_rt_bps"] <= c["max_cost_bps"]
                and r.get("expected_bps") is not None and r["expected_bps"] >= self.min_expected(c, r["sym"], r)
                and r.get("depth_usd", 0) >= self.chunk(c, r["sym"])
                and (prem is None or prem >= c["min_premium_pct"]))

    async def odds(self, r: dict, c: dict, now: float):
        """Share of similar past moments (current regime only) after which the spread came back by
        cost + profit within odds_hours. Cached per market for a minute."""
        key = (r["sym"], r["direction"])
        hit = self.odds_cache.get(key)
        if hit and now - hit[0] < 60:
            return hit[1]
        ts, s = self.store.window(r["sym"], 7 * 24)
        since = regime_start(c)
        i = bisect.bisect_left(ts, since) if since else 0
        ts, s = list(ts[i:]), list(s[i:])
        d = 1 if r["direction"] == "short_rh" else -1
        need = -r["now_rt_bps"] + c["profit_bps"]
        hours = min(c["odds_hours"], max(1.0, (now - since) / 3600 / 3)) if since else c["odds_hours"]
        o = await asyncio.to_thread(reversion_odds, ts, [v * 1e4 for v in s], d, r["spread_bps"], need,
                                    int(hours * 3600))
        p = (o or {}).get("p")
        self.odds_cache[key] = (now, p)
        return p

    def stale_feed(self, sym: str, now: float, c: dict) -> str:
        """Why entering now is unsafe because a book is stale ('' if both are fresh)."""
        lim, wall = c.get("max_book_age_sec", 10), time.time()   # book ts is wall time (now may be simulated)
        for name, inst in (("RH", self.rh), ("Core", self.core)):
            b = inst.books.get(sym)
            ts = getattr(b, "ts", 0) if b else 0   # never-filled book: no price, the entry stops on its own
            if ts and wall - ts > lim:
                return f"{name}: стакан застарів ({wall - ts:.0f} с) — біржа не відповідає, входів немає"
        return ""

    async def _maybe_enter(self, r: dict, now: float, c: dict) -> None:
        sym = r["sym"]
        ok = self._entry_ok(r, c, now) and self.jolt(sym, c) is None
        if ok and c["min_odds"]:
            p = await self.odds(r, c, now)
            r["odds"] = p
            ok = p is not None and p >= c["min_odds"]
        if self.zone_side.get(sym) != r["direction"]:   # the side changed (hourly boost): confirm it from scratch
            self.zone_side[sym], self.in_zone[sym] = r["direction"], 0
        self.in_zone[sym] = self.in_zone.get(sym, 0) + 1 if ok else 0
        if self.in_zone[sym] < c["confirm_runs"]:
            return
        p = self.positions.get(sym)
        have = sum(x["usd"] for x in p["chunks"]) if p else 0.0
        chunk = self.next_chunk(c, have, r)
        if p is None:
            if len(self.positions) >= c["max_positions"] or now - self.closed_at.get(sym, 0) < c["reentry_cooldown_min"] * 60:
                return
        else:
            if p["direction"] != r["direction"]:   # the boost flipped: never add the other way into an old position
                return
            last = p["chunks"][-1]
            if (not chunk or now - last["ts"] < c["chunk_gap_sec"] or r["entry_bps"] < last["entry_bps"] - 0.5):
                return
        if self.blocked:
            return
        if self.stale_feed(sym, now, c):   # e.g. Core API down: the RH leg would fill and Core could not hedge it
            return
        # never bigger than the books take: the whole position (with this chunk) within the cycle cost cap
        if have + chunk > self.book_room(r):
            return
        room = self.margin_room(chunk, c)
        if room:
            self.blocked = room
            return
        if self.reserve_block(sym, chunk, c, new=p is None):
            return
        m_co = self.core.mid(sym)
        if not m_co:
            return
        qty = chunk / m_co
        if self.rh.fill(sym, sides(r["direction"], True)[0], qty) is None:
            return
        self.in_zone[sym] = 0
        act = {"kind": "open", "sym": sym, "direction": r["direction"], "ts": now, "qty": qty, "usd": chunk,
               "row": {k: r.get(k) for k in ("entry_bps", "spread_bps", "now_rt_bps", "expected_usd",
                                             "expected_bps", "pct")}, "rh": None, "core": None,
               "signal": self.entry_signal(r, now, chunk, have)}
        if self.mode == "live":
            self._entering.add(sym)       # the hedge of this fill is the bot's own: no separate Telegram card
            try:
                if not await self._send_rh(act, opening=True, c=c):
                    return
            finally:
                self._entering.discard(sym)
        self.pending[sym] = act
        await self._settle(sym, now, c)

    def own_markets(self) -> set:
        """Markets where an RH change is the bot's own trade right now (entry, add, hold, exit)."""
        return set(self.positions) | set(self.pending) | self._entering | self._closing

    def entry_signal(self, r: dict, now: float, chunk: float, have: float) -> dict:
        """The entry as the bot saw it, saved with the cycle (rounded, small)."""
        keys = ("expected_bps", "pct", "now_rt_bps", "entry_bps", "exit_bps", "spread_bps", "adv_bps", "z",
                "depth_usd", "max_usd", "odds", "funding_day_usd")
        out = {k: (round(r[k], 4) if isinstance(r.get(k), float) else r.get(k)) for k in keys if r.get(k) is not None}
        h = self.spread_hist.get(r["sym"])
        if h:
            out["swing_bps"] = round(max(x for _, x in h) - min(x for _, x in h), 2)
        out.update(ts=int(now), usd=chunk, have_usd=have)
        return out

    def reserved_for(self, sym: str, c: dict) -> list[str]:
        """Reserved markets still waiting for their entry (no bot or manual position there), other than sym."""
        busy = set(self.positions) | set(self.pending) | set(getattr(self, "_real", set()))
        return [s for s in c.get("reserve_symbols", []) if s != sym and s not in busy and s in self.universe()]

    def reserve_block(self, sym: str, chunk: float, c: dict, new: bool) -> str:
        """Why this entry would leave no room for a reserved market ('' if it leaves room): one free slot and
        margin plus the account guard distance for one more chunk of each reserved market."""
        wait = self.reserved_for(sym, c)
        if not wait:
            return ""
        keep = sum(self.chunk(c, s) for s in wait)
        names = ", ".join(wait)
        if new and len(self.positions) + len(wait) >= c["max_positions"]:
            return f"слот тримаю для {names}"
        if self.margin_room(chunk + keep, c):
            return f"маржу тримаю для {names}"
        for a in self.accounts_fn() or []:
            if not a or not a.get("total") or a.get("move_to_liq_pct") is None:
                continue
            notional = a.get("notional") or 0
            mmf = (a["total"] * a.get("maint_pct", 0) / 100 / notional) if notional else c["mmf"]
            mm = a["total"] * a.get("maint_pct", 0) / 100 + (chunk + keep) * mmf
            net = abs(a.get("net_usd") or 0) + chunk + keep
            pct = (a["total"] - mm) / (net + mm) * 100
            if pct < c["acct_block_pct"]:
                return f"запас рахунку {a['label']} тримаю для {names}"
        return ""

    def book_room(self, r: dict) -> float:
        """Largest leg the books take now with the cycle within the alert cap (as in the scanner)."""
        if r.get("max_usd") is not None:
            return r["max_usd"]
        return engine.max_size_usd(self.rh, self.core, r["sym"], r["direction"], (r.get("adv_bps") or 0) / 1e4,
                                   engine.cap_bps())

    @staticmethod
    def _target_usd(notional: float, c: dict, held_sec: float = 0.0, quick_ok: bool = False) -> float:
        """Exit only with a real plus: profit_bps of the leg size, at least exit_min_usd;
        after stale_hours in the position a small minus (-stale_loss_per_1k per $1k of leg) is fine too."""
        t = max(c["exit_min_usd"], c["profit_bps"] / 1e4 * notional)
        if c.get("min_hold_min") and held_sec < c["min_hold_min"] * 60 and not quick_ok:
            return max(t, c.get("early_exit_usd", 0.0))
        if c.get("stale_hours") and held_sec >= c["stale_hours"] * 3600:
            t = min(t, -c.get("stale_loss_per_1k", 0.0) * notional / 1000)
        return t

    def avg_hold_min(self, mode: str, extra_sec: float | None = None, c: dict | None = None) -> float | None:
        """Mean hold (minutes) of the last avg_hold_n closed cycles of `mode`, plus one of extra_sec if given."""
        c = c or cfg()
        n = int(c.get("avg_hold_n") or 20)
        rows = [r[0] for r in self.store.db.execute(
            "SELECT closed - opened FROM auto_cycles WHERE mode = ? AND closed IS NOT NULL ORDER BY closed DESC LIMIT ?",
            (mode, n - (1 if extra_sec is not None else 0)))]
        if extra_sec is not None:
            rows.append(extra_sec)
        return sum(rows) / len(rows) / 60 if rows else None

    def quick_ok(self, p: dict, held_sec: float, c: dict) -> bool:
        """May this position leave before min_hold_min at the usual target? Yes while the average stays up."""
        if not c.get("min_hold_min") or held_sec >= c["min_hold_min"] * 60:
            return True
        avg = self.avg_hold_min("live" if p.get("live") else "dry", held_sec, c)
        return avg is not None and avg >= c["min_hold_min"]

    async def _account_guard(self, now: float, c: dict) -> None:
        """Watch each account as a whole (manual positions included). Close only the bot's own live positions."""
        risk = []
        for a in self.accounts_fn() or []:
            if a and a.get("move_to_liq_pct") is not None and (a.get("age_sec") is None or a["age_sec"] < 60):
                risk.append({"label": a["label"], "pct": a["move_to_liq_pct"]})
        self.acct_risk = risk
        if not risk:
            return
        worst = min(risk, key=lambda x: x["pct"])
        # one line when entries pause and one when they resume (it used to repeat every 30 min)
        paused = worst["pct"] < c["acct_block_pct"]
        if paused and not self.acct_paused:
            self.acct_paused = True
            self.acct_pause_told = now - self.acct_alert_ts > 900
            if self.acct_pause_told:
                self.acct_alert_ts = now
                await self.bot.send(f"⏸ Входи на паузі: {esc(worst['label'])} ~{worst['pct']:.0f}% до ліквідації, якщо всі "
                                    f"позиції підуть проти нього (поріг {c['acct_block_pct']:g}%). Поповни {esc(worst['label'])}.")
        elif not paused and self.acct_paused:
            self.acct_paused = False
            if self.acct_pause_told:
                await self.bot.send(f"▶️ Входи знову йдуть ({esc(worst['label'])} ~{worst['pct']:.0f}% до ліквідації)")
        if not self.acct_cut and worst["pct"] < c["acct_close_pct"]:
            self.acct_cut = True
        elif self.acct_cut and worst["pct"] >= c["acct_resume_pct"]:
            self.acct_cut = False
            await self.bot.send(f"🟩 Рахунки знову з запасом (~{worst['pct']:.0f}%): захист рахунку зупинено.")
        if not self.acct_cut or self.pending or self._closing or now - self.acct_cut_ts < 20:
            return                                   # one close at a time; let the account data catch up
        live = [p for p in self.positions.values() if p.get("live")]
        if not live:
            return
        p = max(live, key=lambda x: sum(ch["usd"] for ch in x["chunks"]))
        self.acct_cut_ts = now
        if await self.close(p, "захист рахунку", now, signal_usd=self.value(p).get("if_closed_usd")):
            await self.bot.send(f"🛡 🤖 Захист рахунку: {esc(worst['label'])} ~{worst['pct']:.0f}% до ліквідації — "
                                f"закриваю {esc(p['sym'])} (найбільша позиція бота).")

    @staticmethod
    def entry_slip(p: dict, v: dict, c: dict) -> float:
        """$ a live entry filled worse than its signal promised (the books moved in the second the hedge
        took), when that is at least bad_fill_bps of the leg; else 0. That money is gone either way: such a
        position leaves as soon as the rest of the cycle is back at 0 (the cycle as the signal saw it)."""
        lim = c.get("bad_fill_bps") or 0
        if not p.get("live") or not lim or v.get("entry_usd") is None:
            return 0.0
        planned = sum(x.get("entry_bps", 0.0) / 1e4 * x["usd"] for x in p["chunks"])
        slip = planned - v["entry_usd"]
        return slip if slip >= lim / 1e4 * v["usd"] else 0.0

    @staticmethod
    def bad_fill_exit(slip: float, if_closed: float, target: float, held_sec: float, c: dict) -> bool:
        """Leave a bad entry with its slippage written off — only after bad_fill_wait_min: half of such
        entries (MU twice) came back to 0 on their own. A full plus still exits at once (the usual rule)."""
        return bool(slip) and -slip <= if_closed < target and held_sec >= c.get("bad_fill_wait_min", 0) * 60

    async def _unhedged(self, p: dict, now: float, c: dict) -> bool:
        """A live RH leg Core has not mirrored for unhedged_close_sec (Core down, hedge orders failing):
        close the RH leg rather than sit on a naked position. Only once Core's positions were read this run,
        else a 0 there means 'unknown', not 'no leg'. True while it handles the position (no other trading)."""
        sym, lim = p["sym"], c.get("unhedged_close_sec", 90)
        q_rh = self.rh.position_qty(sym) if p.get("live") and lim else 0.0
        if (not q_rh or sym in self._closing or sym in self.mk.active or not getattr(self.core, "last_pos_ts", 0)
                or abs(q_rh + self.core.position_qty(sym)) <= abs(q_rh) * 0.1):
            self.naked_since.pop(sym, None)
            return False
        t0 = self.naked_since.setdefault(sym, now)
        if now - t0 < lim or now - self.naked_try.get(sym, 0) < 30:
            return True
        self.naked_try[sym] = now
        log.warning("auto: %s RH %.6g vs Core %.6g for %.0f s — closing the RH leg", sym, q_rh,
                    self.core.position_qty(sym), now - t0)
        if await self.close(p, "не вдалося захеджувати", now):
            self.naked_since.pop(sym, None)
        return True

    async def _gone(self, p: dict, now: float, c: dict) -> bool:
        """A live position whose RH leg was closed by hand on the exchange: book the cycle from our real fills
        (the Hedger closes Core by itself) instead of holding a phantom that blocks a slot."""
        sym = p["sym"]
        if not p.get("live") or sym in self._closing or sym in self.mk.active or now - p["opened"] < 120:
            return False
        fresh = getattr(self.rh, "last_pos_ts", None) and time.time() - self.rh.last_pos_ts < 30
        held = sum(x["qty"] for x in p["chunks"])
        if not fresh or abs(self.rh.position_qty(sym)) >= held * 0.5:
            self.gone_runs.pop(sym, None)
            return False
        self.gone_runs[sym] = self.gone_runs.get(sym, 0) + 1
        if self.gone_runs[sym] < 5:                 # ~15 s of consistent data, not one odd snapshot
            return True                             # meanwhile do not trade it
        self.gone_runs.pop(sym, None)
        s_rh, s_co = sides(p["direction"], False)
        fs = self._fills(sym, p["opened"], now)

        def vwap(inst, side):
            x = [f for f in fs if f["inst"] == inst and f["side"] == side]
            q = sum(f["size"] for f in x)
            return sum(f["price"] * f["size"] for f in x) / q if q else None
        a = {"kind": "close", "sym": sym, "direction": p["direction"], "ts": now, "qty": held, "live": True,
             "reason": "закрито вручну на біржі", "signal_usd": None,
             "rh": vwap("rh", s_rh) or self.rh.mid(sym), "core": vwap("core", s_co) or self.core.mid(sym)}
        if a["rh"] is None or a["core"] is None:
            return True
        cash = cash_of(p["direction"], False, a["rh"], a["core"], held, engine._fees(self.rh, self.core, sym))
        await self._closed(a, cash, now)
        return True

    async def _manage(self, p: dict, now: float, c: dict) -> None:
        v = self.value(p)
        if v["if_closed_usd"] is None:
            return
        reason = None
        key = p["sym"]
        if key in self.mk.active:
            await self.mk.step(p, v, now, c)
            return
        if v.get("liq_pct") is not None and v["liq_pct"] <= c["liq_close_pct"]:
            # close even at a small minus, jolt or not: never let a leg get liquidated
            await self.close(p, "захист від ліквідації", now, signal_usd=v["if_closed_usd"])
            return
        if self.jolt(key, c) is not None:   # a fast market: what we see now is not what we would get
            self.exit_since.pop(key, None)
            self.exit_runs[key] = 0
            return
        held = now - p["opened"]
        target = self._target_usd(v["usd"], c, held, self.quick_ok(p, held, c))
        slip = self.entry_slip(p, v, c)
        if self.bad_fill_exit(slip, v["if_closed_usd"], target, held, c):
            reason = BAD_FILL
        elif v["if_closed_usd"] >= target:
            reason = "коло в плюс" if v["if_closed_usd"] >= 0 else "довго в позиції, коло майже в 0"
        elif v["if_closed_usd"] <= -self.stop_for(v["usd"], c):
            reason = "стоп"
        elif now - p["opened"] >= c["max_hold_hours"] * 3600:
            reason = "задовго"
        elif c["zone_exit"]:
            pct = self._zone_since_entry(p, v["spread_bps"], now)
            if pct is not None and pct <= ZONES["zone_q"] and p.get("rt_usd") is not None \
                    and v["if_closed_usd"] >= p["rt_usd"] * len(p["chunks"]):
                reason = "зона виходу"
        self.exit_runs[key] = self.exit_runs.get(key, 0) + 1 if reason else 0
        if not reason:
            self.exit_since.pop(key, None)
            return
        if self.exit_since.get(key, (None,))[0] != reason:
            self.exit_since[key] = (reason, now)
        hold = {"коло в плюс": c["exit_hold_sec"], "довго в позиції, коло майже в 0": c["exit_hold_sec"], "зона виходу": c["exit_hold_sec"],
                "стоп": c["stop_hold_sec"]}.get(reason, 0)
        need = c["confirm_runs"]
        if reason in ("коло в плюс", "довго в позиції, коло майже в 0") and \
                v["if_closed_usd"] - target >= c.get("exit_cushion_per_1k", 0) * v["usd"] / 1000 > 0:
            hold, need = 0, 1                         # well above the target: take it now
        if self.exit_runs[key] < need or now - self.exit_since[key][1] < hold:
            return
        self.exit_since.pop(key, None)
        if self.mk.wants(p, reason, c, now) and await self.mk.start(p, reason, v, now, c):
            return
        await self.close(p, reason, now, signal_usd=v["if_closed_usd"])

    async def close(self, p: dict, reason: str, now: float | None = None, signal_usd: float | None = None) -> bool:
        now = now or time.time()
        c = cfg()
        if p["sym"] in self.pending or p["sym"] in self._closing:
            return False
        if p["sym"] in self.mk.active:
            if await self.mk.close_now(p, now):
                return True                          # the limit took all of it
            p = self.positions[p["sym"]]
        self._closing.add(p["sym"])
        try:
            return await self._close(p, reason, now, c, signal_usd)
        finally:
            self._closing.discard(p["sym"])

    async def _close(self, p: dict, reason: str, now: float, c: dict, signal_usd: float | None) -> bool:
        qty = sum(x["qty"] for x in p["chunks"])
        act = {"kind": "close", "sym": p["sym"], "direction": p["direction"], "ts": now, "qty": qty,
               "reason": reason, "rh": None, "core": None, "signal_usd": signal_usd}
        if p.get("live"):
            if not await self._send_rh(act, opening=False, c=c):
                return False
        self.pending[p["sym"]] = act
        await self._settle(p["sym"], now, c)
        return True

    async def close_one(self, sym: str) -> str | None:
        """Close one bot position by hand (dashboard). None if sent, else why not."""
        p = self.positions.get(sym)
        if not p:
            return "у бота немає такої позиції"
        if sym in self.pending or sym in self._closing:
            return "вже закривається"
        v = self.value(p)
        if not await self.close(p, "вручну з дашборду", signal_usd=v.get("if_closed_usd")):
            return self.live_blocker() or "ордер не пройшов — дивись Telegram"
        return None

    async def close_all(self) -> str:
        if not self.positions:
            return "🤖 У бота немає відкритих позицій."
        done = [s for s, p in list(self.positions.items()) if s not in self.pending and await self.close(p, "вручну")]
        return f"🤖 Закриваю позиції бота: {', '.join(done) or '—'} (результат прийде окремо)"

    def _zone_since_entry(self, p: dict, spread_bps, now: float):
        if spread_bps is None:
            return None
        h = max(ZONES["window_hours"], min(24.0, (now - p["opened"]) / 3600))
        _, hist = self.store.window(p["sym"], h)
        if len(hist) < 30:
            return None
        d = 1 if p["direction"] == "short_rh" else -1
        s = spread_bps / 1e4
        return sum(1 for x in hist if x * d < s * d) / len(hist)

    # --- fills ---------------------------------------------------------------

    async def _settle_all(self, now: float, c: dict) -> None:
        for sym in list(self.pending):
            await self._settle(sym, now, c)

    async def _settle(self, sym: str, now: float, c: dict) -> None:
        """Complete a pending open/close once its legs have filled.
        Paper: each leg takes the book price at its own delay after the signal.
        Live: done when the RH position has moved (the Hedger mirrors Core); prices are read off the books then."""
        a = self.pending.get(sym)
        if not a:
            return
        opening = a["kind"] == "open"
        s_rh, s_co = sides(a["direction"], opening)
        if a.get("live"):
            moved = abs(self.rh.position_qty(sym) - a["rh_before"])
            # an IOC is one transaction: any move is its whole fill. A wide order is a fill once half is in
            # (as before); a tight one may fill only part — that part is taken as it is
            if moved < a["qty"] * 0.5 and not (a.get("tight") and moved > 1e-12):
                # REST reads the position back right after the order, so a tight miss is known in seconds
                if now - a["ts"] > (min(2.0, c["live_fill_wait_sec"]) if a.get("tight") else c["live_fill_wait_sec"]):
                    del self.pending[sym]
                    if a.get("tight"):   # the signal's price was gone: nothing traded, nothing lost
                        self.missed[sym] = now
                        self.miss_count += 1
                        log.info("auto live: %s %s at the signal price did not fill, retry later", sym, a["kind"])
                    else:
                        await self.bot.send(f"⚠️ 🤖 {esc(sym)}: ордер на RH не виконався за {c['live_fill_wait_sec']:g} с "
                                            f"({'вхід' if opening else 'вихід'}); спробую ще, коли буде сигнал.")
                return
            if not opening and a.get("tight") and moved < a["qty"] * 0.98:
                del self.pending[sym]
                await self._partial_exit(sym, a, moved, now)
                return
            if opening and moved < a["qty"]:
                a["usd"] = a["usd"] * moved / a["qty"]
            a["qty"] = min(moved, a["qty"]) if opening else a["qty"]
            # the real RH fill price; the books right after our own order are already moved by it
            a["rh"] = self._real_px("rh", sym, a["ts"]) or a["rh"] or self.rh.fill(sym, s_rh, a["qty"]) or self.rh.mid(sym)
            a["core"] = self.core.fill(sym, s_co, a["qty"]) or self.core.mid(sym)   # the Hedger fills Core next
        else:
            if a["rh"] is None and now - a["ts"] >= c["dry_rh_latency_sec"]:
                a["rh"] = self.rh.fill(sym, s_rh, a["qty"])
            if a["core"] is None and now - a["ts"] >= c["dry_core_latency_sec"]:
                a["core"] = self.core.fill(sym, s_co, a["qty"])
            if a["rh"] is None or a["core"] is None:
                if now - a["ts"] > 60:   # a book vanished: give up on this action
                    del self.pending[sym]
                return
        del self.pending[sym]
        cash = cash_of(a["direction"], opening, a["rh"], a["core"], a["qty"], engine._fees(self.rh, self.core, sym))
        if opening:
            await self._opened(a, cash, now)
        else:
            await self._closed(a, cash, now)

    async def _partial_exit(self, sym: str, a: dict, moved: float, now: float,
                            how: str | None = None, pause: bool = True) -> None:
        """A tight exit filled only part on RH: the Hedger closes that part on Core, the rest stays open
        and leaves on the next signal. The exact result still comes from all fills once flat.
        Telegram hears of it only with `how` (the maker-exit test); a plain partial is quiet — the close
        line reports the whole cycle."""
        p = self.positions.get(sym)
        if not p:
            return
        held = sum(x["qty"] for x in p["chunks"])
        keep = max(0.0, 1 - moved / held) if held else 0.0
        p["peak_usd"] = max(p.get("peak_usd", 0.0), sum(x["usd"] for x in p["chunks"]))
        if a.get("signal_usd") is not None:
            p["partial_signal"] = p.get("partial_signal", 0.0) + a["signal_usd"] * (1 - keep)
        for x in p["chunks"]:
            for k in ("qty", "usd", "cash"):
                x[k] *= keep
        p["entry_fees"] = p.get("entry_fees", 0.0) * keep
        self._save()
        if pause:
            self.missed[sym] = now
        log.info("auto live: %s exit filled %.4g of %.4g on RH; the rest waits", sym, moved, held)
        if not how:
            return
        await self.bot.send(f"🤖 ✂️ <b>ЧАСТКОВИЙ ВИХІД</b> · {esc(sym)} · {a['reason']}\n"
                            f"{how}: {moved / held * 100:.0f}% позиції; авто-хедж закриває "
                            f"цю частину на Core. Решта ({usd(sum(x['usd'] for x in p['chunks']), False)} на ногу) "
                            f"вийде на наступному сигналі.")

    def _fills(self, sym: str, t0: float, t1: float) -> list[dict]:
        if not self.fills_fn:
            return []
        try:
            return [f for f in self.fills_fn(int(t0 * 1000), int(t1 * 1000) + 1) if f["sym"] == sym]
        except Exception as e:   # the journal is a nice-to-have here; never break trading on it
            log.warning("auto: fills %s: %s", sym, e)
            return []

    def _fills_entry(self, p: dict, pr: dict):
        """What a live cycle has really cost so far: the cash of all our fills in it on both venues (fees
        in), with the unmatched lot rest (Core rounded up) valued at mid. The exchange's average entry
        forgets realized P&L when a leg is closed and reopened inside the cycle — e.g. a Core leg closed by
        a parallel order whose RH order missed, then hedged back at a new price (QQQ 26.11: −$3.4 shown,
        −$0.8 real). None unless the fills add up to the live positions (fills still arriving, a trade
        outside this cycle): then the exchange's entry stays. Cached for 2 s per market."""
        sym, now = p["sym"], time.time()
        cache = self.__dict__.setdefault("_fx_cache", {})
        hit = cache.get(sym)
        if hit and now - hit[0] < 2 and hit[1] == p["opened"]:
            return hit[2]
        out = None
        fs = self._fills(sym, p["opened"] - 30, now)
        pos = {k: (pr.get(k) or {}).get("qty") or 0.0 for k in ("rh", "core")}
        q = min(abs(pos["rh"]), abs(pos["core"]))
        if fs and q:
            adj, ok = 0.0, True
            for k, inst in (("rh", self.rh), ("core", self.core)):
                net = sum(f["size"] * (1 if f["side"] == "buy" else -1) for f in fs if f["inst"] == k)
                mid = inst.mid(sym)
                if abs(net - pos[k]) > 1e-6 + 1e-3 * abs(pos[k]) or not mid:
                    ok = False
                    break
                adj += (net - (q if pos[k] > 0 else -q)) * mid
            if ok:
                out = sum(f["usd"] * (1 if f["side"] == "sell" else -1) - (f.get("fee_usd") or 0) for f in fs) + adj
        cache[sym] = (now, p["opened"], out)
        return out

    def _real_px(self, inst: str, sym: str, since: float):
        """Volume-weighted price of our fills on one venue since `since` (None if none yet)."""
        fs = [f for f in self._fills(sym, since - 2, since + 120) if f["inst"] == inst]
        size = sum(f["size"] for f in fs)
        return sum(f["price"] * f["size"] for f in fs) / size if size else None

    async def _finalize(self, now: float) -> None:
        """A live cycle's exact result from our real trades on both venues, once both legs are flat."""
        if not self.finalize:
            return
        keep = []
        for f in self.finalize:
            if now < f["due"]:
                keep.append(f)
                continue
            pr = self.pairs_by.get(f["sym"]) or {}
            open_legs = any(abs((pr.get(k) or {}).get("qty") or 0) > 0 for k in ("rh", "core"))
            fs = self._fills(f["sym"], f["t0"], now)
            net = {k: sum(x["size"] * (1 if x["side"] == "buy" else -1) for x in fs if x["inst"] == k) for k in ("rh", "core")}
            flat = all(abs(net[k]) <= 1e-6 + 1e-3 * f["qty"] for k in net) and fs
            if (open_legs or not flat) and f["tries"] < 60:      # Core not closed yet / fills still arriving
                f["tries"] += 1
                f["due"] = now + 5
                keep.append(f)
                continue
            if not flat:
                log.warning("auto: %s cycle %s — no clean round trip in the fills, estimate kept", f["sym"], f["id"])
                await self.bot.send(self.close_line(f["id"], f["sym"], f["est"], estimate=True))
                continue
            cash = sum(x["usd"] * (1 if x["side"] == "sell" else -1) - (x.get("fee_usd") or 0) for x in fs)
            pnl = cash + f["funding"]
            self.store.db.execute("UPDATE auto_cycles SET pnl_usd = ? WHERE id = ?", (pnl, f["id"]))
            self.store.db.commit()
            await self.bot.send(self.close_line(f["id"], f["sym"], pnl))
            log.info("auto live: %s cycle %s exact %.4f (estimate %.4f)", f["sym"], f["id"], pnl, f["est"])
        self.finalize = keep
        self.store.set("auto_finalize", json.dumps(keep))

    def close_line(self, cycle_id: int, sym: str, pnl: float, estimate: bool = False, dry: bool = False) -> str:
        """The one Telegram line of a closed cycle: market, leg size, result (+ a short reason if unusual)."""
        row = self.store.db.execute("SELECT max_usd, reason FROM auto_cycles WHERE id = ?", (cycle_id,)).fetchone()
        size, reason = row if row else (None, "")
        why = SHORT_REASON.get(reason, reason or "")
        return (f"{'✅' if pnl >= 0 else '🔻'} Закрив {esc(sym)}" + (f" ${size:,.0f}" if size else "")
                + f" · результат {'≈ ' if estimate else ''}<b>{usd(pnl)}</b>" + (f" · {esc(why)}" if why else "")
                + (" (сухий режим)" if dry else ""))

    async def _announce(self, now: float) -> None:
        """"Зайшов і захеджив" once the exchange shows the pair hedged (Core mirrors the new RH leg),
        not at the RH fill. Not hedged within 2 min: dropped — the unhedged guard reports and closes it."""
        for sym, x in list(self.announce.items()):
            if sym not in self.positions or now - x["ts"] > 120:
                del self.announce[sym]
            elif (self.pairs_by.get(sym) or {}).get("status") == "хедж":
                del self.announce[sym]
                await self.bot.send(f"🟢 Зайшов і захеджив ${x['usd']:,.0f} {esc(sym)}")

    async def _opened(self, a: dict, cash: float, now: float) -> None:
        c = cfg()
        sym, r = a["sym"], a["row"]
        p = self.positions.get(sym)
        first = p is None
        if first:
            rt = None if r.get("now_rt_bps") is None else r["now_rt_bps"] / 1e4 * a["usd"]
            p = self.positions[sym] = {"sym": sym, "direction": a["direction"], "opened": now, "chunks": [],
                                       "funding": 0.0, "rt_usd": rt, "live": bool(a.get("live"))}
        p["chunks"].append({"ts": now, "qty": a["qty"], "usd": a["usd"], "cash": cash, "rh": a["rh"], "core": a["core"],
                            "entry_bps": r.get("entry_bps") or 0.0, "spread_bps": r.get("spread_bps") or 0.0,
                            "signal": a.get("signal")})
        self._save()
        total = sum(x["usd"] for x in p["chunks"])
        # Telegram: one line per new position, once its hedge is in (live: _announce); adds are quiet,
        # the close line carries the final size
        if first and p["live"]:
            self.announce[sym] = {"usd": a["usd"], "ts": now}
        elif first:
            await self.bot.send(f"🧪 Зайшов ${a['usd']:,.0f} {esc(sym)} (сухий режим)")
        log.info("auto %s: enter %s chunk %d total %.0f", self.mode, sym, len(p["chunks"]), total)

    async def _closed(self, a: dict, exit_cash: float, now: float) -> None:
        sym = a["sym"]
        p = self.positions.pop(sym, None)
        if p is None:
            return
        notional = sum(x["usd"] for x in p["chunks"])
        entry = sum(x["cash"] for x in p["chunks"])
        pnl = entry + exit_cash + p.get("funding", 0.0)
        live = bool(p.get("live"))
        if p.get("partial_signal") is not None and a.get("signal_usd") is not None:
            a["signal_usd"] += p["partial_signal"]     # the part that left earlier, valued at its own signal
        if p.get("peak_usd"):
            notional = max(notional, p["peak_usd"])    # the leg's size before a partial exit
        if live and a.get("signal_usd") is not None:
            # live: until Core is closed too, the best estimate is the real position valued at the signal;
            # the exact result from our fills on both venues replaces it (_finalize)
            pnl = a["signal_usd"]
            entry, exit_cash = None, None
        avg_entry = sum(x["entry_bps"] * x["usd"] for x in p["chunks"]) / (sum(x["usd"] for x in p["chunks"]) or 1)
        m_rh, m_co = self.rh.mid(sym), self.core.mid(sym)
        spread = (m_rh - m_co) / m_co * 1e4 if m_rh and m_co else None
        self.store.db.execute(
            """INSERT INTO auto_cycles (sym, direction, mode, opened, closed, max_usd, chunks, pnl_usd, funding_usd,
               reason, entry_bps, exit_spread_bps, signal_usd, entry_signal) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (sym, p["direction"], "live" if p.get("live") else "dry", int(p["opened"]), int(now), notional,
             len(p["chunks"]), pnl, p.get("funding", 0.0), a["reason"], avg_entry, spread, a.get("signal_usd"),
             json.dumps([x["signal"] for x in p["chunks"] if x.get("signal")] or None)))
        cycle_id = self.store.db.execute("SELECT last_insert_rowid()").fetchone()[0]
        self.store.db.commit()
        if live:
            # Telegram hears of a live close once, with the exact result from both venues' fills (_finalize)
            self.finalize.append({"id": cycle_id, "sym": sym, "t0": p["opened"] - 60, "due": now + 5, "tries": 0,
                                  "qty": sum(x["qty"] for x in p["chunks"]), "funding": p.get("funding", 0.0),
                                  "est": pnl})
            self.store.set("auto_finalize", json.dumps(self.finalize))
        self._save()
        self.closed_at[sym] = now
        self.exit_runs[sym] = 0
        self.announce.pop(sym, None)
        if not live:
            await self.bot.send(self.close_line(cycle_id, sym, pnl, dry=True))
        log.info("auto %s: exit %s %s %.2f", self.mode, sym, a["reason"], pnl)

    def _log_books(self, sym: str, act: dict, limit_px) -> None:
        """Both books as the bot saw them at the signal (to compare with the fills later)."""
        now = time.time()
        parts = []
        for name, inst in (("RH", self.rh), ("Core", self.core)):
            b = inst.books.get(sym)
            bb, ba = b.best() if b else (None, None)
            age = (now - b.ts) * 1000 if b and getattr(b, "ts", 0) else -1
            parts.append(f"{name} {bb}/{ba} ({age:.0f} ms)")
        log.info("auto signal %s %s %s: %s · limit %s · signal %s", sym, act["kind"], act.get("reason", ""),
                 " · ".join(parts), f"{limit_px:.6g}" if limit_px else "wide", act.get("signal_usd"))

    async def _fire_core(self, act: dict, opening: bool, c: dict) -> None:
        """Send the Core leg with the RH order: an IOC at the price Core shows at the signal plus
        parallel_core_slack_bps. Whatever happens (RH misses, Core misses), the Hedger evens Core to −RH."""
        hed = self.hedger_fn()
        if not hed or getattr(hed, "mode", "") != "live" or not hasattr(hed, "fire"):
            return
        sym = act["sym"]
        side = sides(act["direction"], opening)[1]
        book = self.core.books.get(sym)
        w = book.worst(side, act["qty"]) if book else None
        if not w:
            return
        slack = c.get("parallel_core_slack_bps", 2.0) / 1e4
        try:
            await hed.fire(sym, side == "buy", act["qty"], w * (1 + slack) if side == "buy" else w * (1 - slack),
                           reduce_only=not opening, wait_sec=c.get("parallel_core_wait_sec", 1.5))
        except Exception as e:      # the Hedger still hedges after the RH fill
            log.warning("auto: parallel Core %s: %s", sym, e)

    async def _send_rh(self, act: dict, opening: bool, c: dict) -> bool:
        """Market IOC on RH with a price limit. The Hedger then mirrors the change on Core."""
        sym = act["sym"]
        why = self.live_blocker()
        if why:
            self.blocked = why
            return False
        if not opening and act.get("reason") != "захист від ліквідації" and self.stale_feed(sym, time.time(), c) \
                and self.core.position_qty(sym):
            return False                  # hedged pair, Core down: closing RH alone would leave Core naked
        if (opening or act.get("reason") in TIGHT_EXITS) and \
                act["ts"] - self.missed.get(sym, 0) < c.get("live_miss_pause_sec", 0):
            return False                  # its price just went: give the books a moment, not an order a tick
        step = 10 ** -int(self.rh.markets[sym]["supported_size_decimals"])
        act.update({"live": True, "qty": round(act["qty"] / step) * step, "rh_before": self.rh.position_qty(sym)})
        side = sides(act["direction"], opening)[0]
        is_buy = side == "buy"
        # entries and exits in plus: the RH limit is the price the signal saw (the last book level the order
        # needs), a hair of slack. If that price is gone the IOC fills nothing (or part) instead of slipping.
        # Stops and the guards keep the wide limit: they must get out.
        limit_px = None
        tight = c.get("live_tight_bps", 0)
        if opening and tight:   # entries may take a little more than exits: a missed entry is a lost cycle
            tight = c.get("live_tight_open_bps", tight)
        act["tight"] = False
        if tight and (opening or act.get("reason") in TIGHT_EXITS):
            book = self.rh.books.get(sym)
            w = book.worst(side, act["qty"]) if book else None
            if w:
                limit_px = w * (1 + tight / 1e4) if is_buy else w * (1 - tight / 1e4)
                act["tight"] = True
        self._log_books(sym, act, limit_px)
        if self.orders.count_last_hour() >= c["live_max_orders_per_hour"]:
            err = f"ліміт {c['live_max_orders_per_hour']} ордерів на годину"
        else:
            # parallel_core: the Core leg goes out at the same moment (tight orders only), not after the RH fill.
            # Off since 17.12: over 26.11-17.12 it filled no better than RH first (0.45 vs 0.50 bps), while 143 of
            # 774 entries missed on RH and closing their Core legs cost $15.85 more, mostly in fast markets
            core_t = asyncio.create_task(self._fire_core(act, opening, c)) \
                if act["tight"] and c.get("parallel_core") and (opening or not c.get("parallel_core_open_only", True)) else None
            err = await self.orders.place(sym, is_buy, act["qty"], reduce_only=not opening, slip_pct=c["live_slippage_pct"],
                                          limit_px=limit_px)
            if core_t:
                await core_t
        if err:
            if "ліміт" in err or "застаріли" in err:
                self.blocked = err
            else:
                await self.bot.send(f"⚠️ 🤖 {esc(sym)}: ордер на RH не прийнято ({'вхід' if opening else 'вихід'})\n"
                                    f"<code>{esc(err)[:300]}</code>")
            return False
        return True

    # --- reporting -----------------------------------------------------------

    def cycles(self, limit: int = 100) -> list[dict]:
        keys = ("id", "sym", "direction", "mode", "opened", "closed", "max_usd", "chunks", "pnl_usd", "funding_usd",
                "reason", "entry_bps", "exit_spread_bps", "signal_usd", "entry_signal")
        rows = self.store.db.execute(f"SELECT {', '.join(keys)} FROM auto_cycles ORDER BY closed DESC LIMIT ?", (limit,))
        out = [dict(zip(keys, r)) for r in rows.fetchall()]
        for x in out:
            x["entry_signal"] = json.loads(x["entry_signal"]) if x["entry_signal"] else None
        return out

    def stats(self, mode: str | None = None) -> dict:
        where, args = ("WHERE mode = ?", (mode,)) if mode else ("", ())
        n, pnl, vol, wins, slip, n_sig = self.store.db.execute(
            "SELECT COUNT(*), COALESCE(SUM(pnl_usd),0), COALESCE(SUM(max_usd),0), COALESCE(SUM(pnl_usd > 0),0), "
            f"COALESCE(SUM(pnl_usd - signal_usd),0), COUNT(signal_usd) FROM auto_cycles {where}", args).fetchone()
        # volume = both legs in and out = 4 × the leg size
        return {"cycles": n, "pnl_usd": pnl, "volume_usd": vol * 4, "wins": wins,
                "per10k_usd": pnl / (vol * 4) * 1e4 if vol else None,
                "delay_usd": slip if n_sig else None}   # what the fill delay cost vs the exit signals

    def _watch_row(self, sym: str, r: dict | None, real: set, now: float, c: dict) -> dict:
        """One market as the bot sees it now, with the first reason it would not enter."""
        out = {"sym": sym, "boosted": sym in self.boosted_week(), "expected_bps": None, "pct": None,
               "max_usd": None, "state": "wait", "why": "", "min_bps": self.min_expected(c, sym, r)}
        if r:
            out.update({k: r.get(k) for k in ("expected_bps", "pct", "max_usd", "now_rt_bps", "dir_label")})
        prem = ((getattr(self.boosts, "premium", {}) or {}).get(sym) or {}).get("pct")
        p = self.positions.get(sym)
        chunk = self.next_chunk(c, sum(x["usd"] for x in p["chunks"]) if p else 0.0, r)
        if sym in real:
            out.update(state="skip", why="ваша ручна позиція — бот не чіпає")
        elif not r:
            out.update(state="skip", why="немає даних")
        elif not (r.get("boosted") or r.get("any_side")):
            out.update(state="skip", why=("ставки фандингу на RH і Core однакові — цієї години бусту немає"
                                          if engine.hourly_boost(now) else "не бустований") + (", лише вихід" if p else ""))
        elif sym in self.pending:
            out.update(state="busy", why="ордер виконується…")
        elif sym in self.mk.active:
            out.update(state="busy", why=f"🧪 лімітний вихід на RH @ {self.mk.active[sym]['price']:g}…")
        elif p and r and p["direction"] != r["direction"]:
            out.update(state="in", why=f"стара позиція ({DIR_LABEL[p['direction']]}) — "
                       + ("цієї години дешевший інший бік" if r.get("any_side") else "буст тепер на іншому боці")
                       + ", лише вихід, без доборів")
        elif p and self.settling(now, c):
            out.update(state="in", why="у позиції; " + self.settling(now, c) + " — без доборів")
        elif p and not chunk:
            out.update(state="in", why="у позиції, повний розмір" if (r or {}).get("depth_usd", 0) >= c["thin_depth_usd"]
                       else "у позиції, тонкий стакан — без доборів")
        elif self.jolt(sym, c) is not None:
            out.update(state="wait", why=f"ринок смикається ({self.jolt(sym, c):.0f} bps за хв)")
        elif not p and self.no_entry(r, c, now):
            out.update(state="skip", why=self.no_entry(r, c, now))
        elif r.get("pct") is None or r["pct"] < c["entry_pct"]:
            out.update(why="спред ще не в зоні входу" + (f" ({r['pct'] * 100:.0f}% < {c['entry_pct'] * 100:.0f}%)"
                                                          if r.get("pct") is not None else ""))
        elif r.get("now_rt_bps") is None or -r["now_rt_bps"] > c["max_cost_bps"]:
            out.update(why=f"коло дороге: {-(r.get('now_rt_bps') or 0):.1f} bps > {c['max_cost_bps']:g}")
        elif r.get("expected_bps") is None or r["expected_bps"] < self.min_expected(c, sym, r):
            out.update(why=f"очікування {r.get('expected_bps') or 0:+.2f} bps < {self.min_expected(c, sym, r):+g}" + (" (година без бусту)" if r.get("any_side") else ""))
        elif prem is not None and prem < c["min_premium_pct"]:
            out.update(why=f"Premium {prem:.0f}% < {c['min_premium_pct']:g}%")
        elif (sum(x["usd"] for x in p["chunks"]) if p else 0) + chunk > self.book_room(r):
            out.update(why=f"стакан тримає лише ${self.book_room(r):,.0f}")
        elif not p and now - self.closed_at.get(sym, 0) < c["reentry_cooldown_min"] * 60:
            out.update(why="пауза після виходу")
        elif not p and len(self.positions) >= c["max_positions"]:
            out.update(why=f"вже {c['max_positions']} позиції")
        elif self.reserve_block(sym, chunk, c, new=p is None):
            out.update(why=self.reserve_block(sym, chunk, c, new=p is None))
        elif self.blocked:
            out.update(state="wait", why=self.blocked)
        else:
            out.update(state="go", why="добирає шматок" if p else "входить")
        if p and out["state"] not in ("busy", "go"):
            out["state"] = "in"
        return out

    def summary_line(self) -> str:
        s = self.stats()
        if not s["cycles"]:
            return "Поки жодного завершеного кола."
        return (f"Усього: {s['cycles']} кіл · {usd(s['pnl_usd'])} · у плюс {s['wins']} · "
                f"{usd(s['per10k_usd'])} на $10k обсягу")

    def snapshot(self) -> dict:
        c = cfg()
        open_ = []
        for p in self.positions.values():
            v = self.value(p)
            open_.append({"sym": p["sym"], "dir_label": DIR_LABEL[p["direction"]], "opened": p["opened"],
                          "chunks": len(p["chunks"]), "target_usd": self._target_usd(v["usd"], c, time.time() - p["opened"],
                                                          self.quick_ok(p, time.time() - p["opened"], c)), "live": bool(p.get("live")),
                          "entry_spread_bps": sum(x["spread_bps"] * x["usd"] for x in p["chunks"]) / v["usd"],
                          "stop_usd": -self.stop_for(v["usd"], c), "closing": p["sym"] in self.pending, **v})
        return {"mode": self.mode, "cfg": c, "open": open_, "cycles": self.cycles(30), "stats": self.stats(),
                "stats_live": self.stats("live"), "avg_hold_min": self.avg_hold_min(self.mode if self.mode != "off" else "live"), "stats_dry": self.stats("dry"), "watch": self.watch,
                "universe": self.universe(), "boosted": sorted(self.boosted_week()),
                "blocked": self.blocked, "day_spent_usd": self.day_spent(time.time()), "bot_notional": self.bot_notional(), "acct_risk": self.acct_risk, "acct_cut": self.acct_cut,
                "miss_count": self.miss_count, "maker": self.mk.snapshot(),
                "chunk_usd": self.chunk(c), "normal_chunk_usd": self.chunk(c, ""), "max_usd": self.max_usd(c), "balance_cap": self.balance_cap(c),
                "deep_max_usd": self.max_usd(c, (c.get("deep_symbols") or [None])[0]),
                "live_ready": self.live_blocker() is None, "live_blocker": self.live_blocker()}

    def status_text(self) -> str:
        snap = self.snapshot()
        mode = {"dry": "сухий режим (лише записує)", "off": "вимкнено", "live": "⚡️ ЖИВИЙ"}.get(snap["mode"], snap["mode"])
        lines = [f"🤖 <b>АВТО-ТРЕЙДЕР</b> · {mode}",
                 f"Ринки: {esc(', '.join(snap['universe']) or 'немає бустів тижня')} · шматки "
                 f"{usd(snap['chunk_usd'], False)} до {usd(snap['max_usd'], False)}"]
        for o in snap["open"]:
            held = int(time.time() - o["opened"]) // 60
            liq = "" if o.get("liq_pct") is None else f" · до ліквідації {o['liq_pct']:.0f}%"
            lines.append(f"• {'⚡️' if o['live'] else ''}{esc(o['sym'])} {usd(o['usd'], False)} · {held // 60}г{held % 60:02d}хв · "
                         f"якщо закрити зараз {usd(o['if_closed_usd'])}{liq}")
        if not snap["open"]:
            lines.append("Відкритих позицій бота немає.")
        if snap["blocked"]:
            lines.append(f"⏸ Нові входи на паузі: {esc(snap['blocked'])}")
        lines.append(self.summary_line())
        for cyc in snap["cycles"][:5]:
            lines.append(f"  {esc(cyc['sym'])} {usd(cyc['pnl_usd'])} · {esc(cyc['reason'])}")
        lines.append("Живий режим: " + ("готовий (/auto live)" if snap["live_ready"] else esc(snap["live_blocker"])))
        lines.append("Керування: /auto dry · /auto live · /auto off · /auto close")
        return "\n".join(lines)

    async def run(self) -> None:
        await asyncio.sleep(150)   # books, history and the earnings calendar first
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("auto")
            await asyncio.sleep(cfg()["tick_sec"])
