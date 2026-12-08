"""Offline checks for the cycle journal and the reversion odds. Run: python -m tests.test_journal"""
import tempfile
from pathlib import Path

from app.journal import Journal
from app.odds import reversion_odds
from app.store import Store


class Inst:
    def __init__(self, key, idx):
        self.key, self.account_index, self.taker_fee_override = key, idx, None

    mid = lambda self, sym: 100.0


store = Store(Path(tempfile.mkdtemp()) / "t.db")
rh, core = Inst("rh", 1), Inst("core", 2)
j = Journal(store, rh, core)


def trade(tid, ts, price, size, ask, bid, maker_ask, fee):
    return {"trade_id": tid, "timestamp": ts, "market_symbol": "AAPL", "price": str(price), "size": str(size),
            "usd_amount": str(price * size), "ask_account_id": ask, "bid_account_id": bid, "is_maker_ask": maker_ask,
            "taker_fee": fee, "maker_fee": 0}


import time
now = int(time.time() * 1000)
pair = {"sym": "AAPL", "direction": "short_rh", "spread_bps": -5.0, "rh": {"value": 1000}, "core": {"value": 1000}}
j.track([pair])                                            # cycle opens
# RH: sell 10 @ 101 (taker, 0.015%), later buy back @ 100.5; Core: buy 10 @ 100 (taker 0.028%), sell @ 100.2
t0, t1 = now - 3000, now - 2000
j.on_trades(rh, {"10": [trade(1, t0, 101, 10, 1, 9, False, 150), trade(2, t1, 100.5, 10, 9, 1, True, 150)]})
j.on_trades(core, {"113": [trade(3, t0, 100, 10, 9, 2, True, 280), trade(4, t1, 100.2, 10, 2, 9, False, 280)]})
assert abs(rh.taker_fee_override - 0.00015) < 1e-12 and abs(core.taker_fee_override - 0.00028) < 1e-12
j.on_trades(rh, {"10": [trade(1, t0, 101, 10, 1, 9, False, 150)]})   # duplicate fill ignored
closed = j.track([])                                       # both flat → cycle closes
assert len(closed) == 1, closed
c = closed[0]
# cash: RH +1010 −1005 = +5 ; Core −1000 +1002 = +2 ; fees: (1010+1005)*0.00015 + (1000+1002)*0.00028
fees = 2015 * 0.00015 + 2002 * 0.00028
assert abs(c["pnl_usd"] - (7 - fees)) < 1e-9, c
assert abs(c["fees_usd"] - fees) < 1e-9 and c["fills"] == 4
j.set_manual_fee(core, 0.0)                                # switched Core to Standard
j.on_trades(core, {"113": [trade(3, t0, 100, 10, 9, 2, True, 280)]})   # old fill replayed: keep manual
assert core.taker_fee_override == 0.0
j2 = Journal(store, Inst("rh", 1), core2 := Inst("core", 2))            # restart keeps the manual rate
assert core2.taker_fee_override == 0.0, core2.taker_fee_override
j.on_trades(core, {"113": [trade(5, int(time.time() * 1000) + 5, 100, 1, 9, 2, True, 0)]})
assert core.taker_fee_override == 0.0
s = j.summary()
assert s["total"]["n"] == 1 and s["by_sym"][0]["sym"] == "AAPL"

# reversion odds: spread oscillates ±4 bps every hour → reverting 2 bps within 7h is near-certain
ts = list(range(0, 3 * 86400, 300))
sp = [4.0 * ((i // 6) % 2 * 2 - 1) for i in range(len(ts))]   # square wave between −4 and +4
o = reversion_odds(ts, sp, 1, 4.0, 2.0, 7 * 3600)
assert o["p"] is not None and o["p"] > 0.95, o
o2 = reversion_odds(ts, sp, 1, 4.0, 20.0, 7 * 3600)              # needs 20 bps — never happens
assert o2["p"] == 0, o2
print("ok")

# picker: a "good moment" is the entry zone with an acceptable expected cost
from app.picker import Picker
pk = Picker(None, None, None, None, type("B", (), {"is_muted": lambda self, s: False})(), None, None)
from app.settings import CONFIG
CONFIG["picker"]["max_cycle_cost_bps"] = 100     # the cost cap is checked below
pk.rows = [
    {"sym": "AMD", "pct": 0.96, "expected_bps": -6.5, "premium_pct": 98, "reasons": ["шанс 66% < 70%"]},
    {"sym": "CRCL", "pct": 0.80, "expected_bps": -9.0, "premium_pct": 100, "reasons": []},
    {"sym": "AAPL", "pct": 0.90, "expected_bps": -4.0, "premium_pct": 72, "reasons": ["Premium 72%"]},
    {"sym": "PLTR", "pct": 0.95, "expected_bps": -14.9, "premium_pct": 100, "reasons": []},
]
assert pk.good()["sym"] == "AMD"                  # AAPL fails Premium; best expected wins
assert pk.good(exclude={"AMD"})["sym"] == "CRCL"   # 80% zone and −9 bps pass the softer thresholds
# a cap on what the cycle costs (bps of the leg): dearer moments are not alerted
CONFIG["picker"]["max_cycle_cost_bps"] = 1.0
keep = pk.rows[1]["expected_bps"]
pk.rows[1]["expected_bps"] = -0.9
assert pk.good()["sym"] == "CRCL"
pk.rows[1]["expected_bps"] = -1.1
assert pk.good() is None
pk.rows[1]["expected_bps"] = keep
CONFIG["picker"]["max_cycle_cost_bps"] = 100
# the entry alert says how much the books take within the cap
txt = pk._entry_text({"sym": "AMD", "dir_label": "лонг RH / шорт Core", "expected_usd": -0.1, "expected_bps": -0.5,
                      "pct": 0.9, "entry_bps": -3, "cost_bps": 2, "premium_pct": None, "max_usd": 7500}, "🟢 <b>ВХІД")
assert "По стакану можна до <b>$7,500" in txt, txt
print("ok picker")

# exit zone alert for a held, hedged position
from app.settings import CONFIG as _CFG
_CFG["picker"]["zone_exit_alerts"] = True   # off by default now; still covered
_CFG.setdefault("telegram", {})["trading_only"] = False   # picker alerts are off in config.json; still covered
import asyncio
sent = []
class _Bot:
    is_muted = lambda self, s: False
    async def send(self, text, buttons=None):
        sent.append(text)
class _J:
    open_cycles = lambda self: {"AMD": {"hours": 2.25}}
rows = [{"sym": "AMD", "direction": "short_rh", "pct": 0.1, "expected_bps": -12, "premium_pct": 98, "reasons": []}]
_Bo = type("Bo", (), {"report_info": lambda self, s: None})()
pk2 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows)
pk2.rows = []
pair = {"sym": "AMD", "status": "хедж", "direction": "short_rh", "if_closed_usd": -2.2, "locked_usd": -1.77, "exit_now_usd": -0.43}
asyncio.run(pk2.alerts([pair], []))
assert not any("ВИХОДУ" in s for s in sent), sent                      # one run in the zone: not yet
asyncio.run(pk2.alerts([pair], []))
assert any("ЗОНА ВИХОДУ" in s and "2г15хв" in s for s in sent), sent
n = len(sent)
asyncio.run(pk2.alerts([pair], []))                  # cooldown: no repeat
assert len(sent) == n
pair_plus = {**pair, "if_closed_usd": 0.5}           # whole cycle in plus: the 💰 alert covers it
pk5 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows); pk5.rows = []
sent.clear(); asyncio.run(pk5.alerts([pair_plus], [])); asyncio.run(pk5.alerts([pair_plus], []))
assert not any("ЗОНА ВИХОДУ" in s for s in sent), sent
rows[0]["pct"] = 0.9                                 # bad moment to exit for this short → no alert
pk3 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows); pk3.rows = []
sent.clear(); asyncio.run(pk3.alerts([pair], []))
assert not any("ВИХОДУ" in s for s in sent), sent
print("ok exit zone")

# chunked building: an open hedged market with room gets an "add a chunk" alert; low margin warns
sent.clear()
rows2 = [{"sym": "AMD", "direction": "short_rh", "dir_label": "шорт RH / лонг Core", "pct": 0.95, "entry_bps": -7.0,
          "cost_bps": 9.0, "expected_usd": -1.2, "expected_bps": -6.0, "premium_pct": 98, "reasons": [], "report": None,
          "eligible": False}]
pk4 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows2)
pk4.rows = rows2
pair4 = {"sym": "AMD", "status": "хедж", "direction": "short_rh", "rh": {"value": 3000}, "core": {"value": 3000},
         "if_closed_usd": -1.0, "locked_usd": -1.0, "exit_now_usd": 0.0}
accs = [{"label": "RH", "capacity_usd": 12000}, {"label": "Core", "capacity_usd": 900}]
asyncio.run(pk4.alerts([pair4], accs))
assert any("ДОБРАТИ ШМАТОК" in s and "Маржі вистачить лише" in s for s in sent), sent
assert any("МАРЖА · Core" in s for s in sent), sent
pair4["rh"]["value"] = pair4["core"]["value"] = 19000              # 19k + 2k > 20k: no more chunks
sent.clear(); pk5 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows2); pk5.rows = rows2
asyncio.run(pk5.alerts([pair4], [{"label": "Core", "capacity_usd": 50000}]))
assert not any("ДОБРАТИ" in s for s in sent), sent
print("ok chunks")

# entry alerts carry how long ago (or how soon) the report is
import datetime as _dt
from app.boosts import Boosts
b = Boosts(type("R", (), {"markets": {}})(), [], None)
b.earnings = {"AMD": {"date": _dt.datetime.now(_dt.timezone.utc).date().isoformat(), "time": "time-after-hours"}}
assert _dt.datetime.fromtimestamp(b.report_ts("AMD"), _dt.timezone.utc).hour == 21
pk6 = Picker(None, None, None, b, _Bot(), _J(), lambda size, w: rows2)
pk6.rows = rows2
note = pk6._report_note("AMD")
assert "📊 Звіт через" in note or "📊 Після звіту минуло" in note, note
assert pk6._report_note("PLTR") == "" and pk6.good()["sym"] == "AMD"   # no blackout any more
print("ok report note")

w = b.report_when("AMD")
assert "≈" in w and "Італія" in w and ("через" in w or "тому" in w), w
print("ok report when", w)

# entry zone must hold for two picker runs
rows3 = [dict(rows2[0], zone_runs=1)]
pk7 = Picker(None, None, None, _Bo, _Bot(), _J(), lambda size, w: rows3); pk7.rows = rows3
assert pk7.good() is None
rows3[0]["zone_runs"] = 2
assert pk7.good()["sym"] == "AMD"
print("ok confirm")

# real funding folds into the cycle result
from app.funding import Funding
fs = Funding(store, rh, core, lambda: None)
store.db.executemany("INSERT INTO funding VALUES (?,?,?,?,?)",
                     [("rh", 1, (now - 2500) // 1000, "AAPL", 0.05), ("core", 2, (now - 2500) // 1000, "AAPL", -0.20),
                      ("core", 3, (now + 10 ** 8) // 1000, "AAPL", -9.0)])   # outside the cycle: ignored
store.db.commit()
j.funding_fn = fs.between
c2 = j.cycles()[0]
assert abs(c2["funding_usd"] - (-0.15)) < 1e-9 and abs(c2["pnl_usd"] - (c2["trade_pnl_usd"] - 0.15)) < 1e-9, c2
assert fs.by_leg("AAPL", now - 10000, now) == {"rh": 0.05, "core": -0.20}
print("ok funding")

# exit-in-plus alert: closing itself must be positive for two 10-second checks
_CFG["picker"]["zone_exit_alerts"] = False
_CFG["alerts"]["exit"] = True   # "cycle in plus" alerts are off in config.json (the bot trades); still covered
from app.telegram import Alerts as _Alerts
class _B2:
    watchlist = type("W", (), {"get": lambda self: []})()
    is_muted = lambda self, s: False
al = _Alerts(_B2())
pp = {"sym": "CRCL", "status": "хедж", "skew_pct": 0, "skew_usd": 0, "exit_now_usd": 0.4, "locked_usd": -3.06,
      "funding_usd": -1.5, "if_closed_usd": -4.16, "spread_bps": -8.0, "liq_dist_rh_pct": 30, "liq_dist_core_pct": 40}
assert al.collect([], [pp], [], {}, 2000, 24) == []                       # exit leg in plus, cycle −$4: no alert
assert al.collect([], [pp], [], {}, 2000, 24) == []
pp["if_closed_usd"] = 0.3                                                  # whole cycle in plus
assert al.collect([], [pp], [], {}, 2000, 24) == []                       # first check: not yet
out = al.collect([], [pp], [], {}, 2000, 24)
assert len(out) == 1 and "КОЛО В ПЛЮС" in out[0][0] and "+$0.30" in out[0][0], out
pp["if_closed_usd"] = -0.2
assert al.collect([], [pp], [], {}, 2000, 24) == []
print("ok exit plus")

# exit zone of a held position is measured since its entry, not over a rolling last hour
import time as _t
from app.picker import position_zone, position_hours
class _St:
    def __init__(self, hist): self.hist, self.asked = hist, None
    def window(self, sym, h): self.asked = h; return list(range(len(self.hist))), self.hist
pz = {"direction": "short_rh", "spread_bps": -6.2, "opened": (_t.time() - 3 * 3600) * 1000}
st_ = _St([v / 1e4 for v in [-7.5] * 60 + [-5.0] * 40])     # since entry the spread was mostly lower
pct, h = position_zone(st_, "AAPL", pz)
assert abs(h - 3) < 0.01 and abs(st_.asked - 3) < 0.01, h
assert abs(pct - 0.6) < 1e-9, pct                          # −6.2 is above 60% of the hold: not an exit zone for a short
pz["spread_bps"] = -7.8
assert position_zone(st_, "AAPL", pz)[0] == 0.0            # lowest since entry: exit zone
assert position_hours({"opened": (_t.time() - 600) * 1000}) == 1      # at least 1 h
assert position_hours({"opened": (_t.time() - 50 * 3600) * 1000}) == 24
print("ok position zone")
