"""Scanner rows and hedge-pair state, computed from live feeds + history.

Spread s = (RH mid − Core mid) / Core mid.
Direction short_rh = sell on RH, buy on Core (profits when s falls); long_rh is the mirror.
d = +1 for short_rh, −1 for long_rh, so "good for entry" always means d·s is high.
"""
import datetime as dt
import statistics
import time

from .settings import CLASS_LABEL, CONFIG, DIR_LABEL, asset_class, boost_direction

DEPTH_PCT = 0.001
ZONES = {"window_hours": 1, "zone_q": 0.35, "confirm_runs": 2, **CONFIG.get("zones", {})}


def _d(direction: str) -> int:
    return 1 if direction == "short_rh" else -1


def _fees(rh, core, sym) -> float:
    cfg = CONFIG["taker_fee_pct"]
    return rh.taker_fee(sym) + core.taker_fee(sym) + (cfg["rh"] + cfg["core"]) / 100


def hourly_boost(now: float | None = None) -> bool:
    """From config "boost_hourly_from" (ISO) the hedge boost has no weekly side: each market's is set per hour."""
    iso = CONFIG.get("boost_hourly_from")
    if not iso:
        return False
    return (time.time() if now is None else now) >= dt.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()


def boost_side(rh, core, sym: str, now: float | None = None) -> str | None:
    """The side that gets the 2.5x now. Hourly rule (docs, from 11.12.2026): the one that closes the funding gap
    at the end of the hour — short the venue with the higher rate. Here by the running estimate of this hour's
    rates, so it can still change before the hour ends. None: rates equal — the docs (11.12) give no boost then."""
    if not hourly_boost(now):
        return boost_direction(sym)
    gap = rh.funding_pct_hour(sym) - core.funding_pct_hour(sym)
    return None if abs(gap) < 1e-9 else "short_rh" if gap > 0 else "long_rh"


def round_trip_edges(rh, core, sym: str, direction: str, qty: float, ref: float):
    """Entry and exit edges (fractions of notional, fees included) if both legs were
    taken by market order right now. None when a book is missing or too thin."""
    if direction == "short_rh":
        e1, e2 = rh.fill(sym, "sell", qty), core.fill(sym, "buy", qty)
        x1, x2 = core.fill(sym, "sell", qty), rh.fill(sym, "buy", qty)
    else:
        e1, e2 = core.fill(sym, "sell", qty), rh.fill(sym, "buy", qty)
        x1, x2 = rh.fill(sym, "sell", qty), core.fill(sym, "buy", qty)
    if None in (e1, e2, x1, x2):
        return None, None
    fee = _fees(rh, core, sym)
    return (e1 - e2) / ref - fee, (x1 - x2) / ref - fee


def max_size_usd(rh, core, sym: str, direction: str, adv: float, cap_bps: float,
                 hi: float = 50000, step: float = 250) -> float:
    """The largest size per leg (in `step`s, up to `hi`) at which the whole cycle — both legs across both
    books now, out once the spread is back at its median — costs at most cap_bps. 0 if not even one step."""
    m_co = core.mid(sym)
    if not m_co:
        return 0.0

    def ok(size):
        e, x = round_trip_edges(rh, core, sym, direction, size / m_co, m_co)
        return e is not None and (e + x + adv) * 1e4 >= -cap_bps

    lo, top = 0, int(hi // step)          # deeper fills only cost more, so the answer is a threshold
    while lo < top:
        mid = (lo + top + 1) // 2
        if ok(mid * step):
            lo = mid
        else:
            top = mid - 1
    return lo * step


def cap_bps() -> float:
    """The most a cycle may cost for an entry alert (and the scanner's "by the book" size)."""
    return float(CONFIG.get("picker", {}).get("max_cycle_cost_bps", 1.0))


def _stats(values: list[float]):
    if len(values) < 30:
        return None
    med = statistics.median(values)
    mad = statistics.median(abs(v - med) for v in values) * 1.4826
    return med, mad


def scanner(rh, core, store, symbols, size_usd: float, window_h: float) -> list[dict]:
    # we farm points, so a cheaper-than-usual entry is enough: some minus per cycle is accepted
    sig = {"enter_pct": 0.8, "enter_min_bps": -15, "maybe_pct": 0.6, "maybe_min_bps": -20, "exit_pct": 0.2,
           **CONFIG.get("signals", {})}
    rows = []
    for sym in symbols:
        m_rh, m_co = rh.mid(sym), core.mid(sym)
        if not m_rh or not m_co:
            continue
        s_now = (m_rh - m_co) / m_co
        cls = asset_class(sym)
        boosted = boost_side(rh, core, sym)
        qty = size_usd / m_co
        # entry/exit zones: one model for the chart, the scanner and the alerts (config "zones")
        _, hist = store.window(sym, ZONES["window_hours"])
        st = _stats(hist)

        def evaluate(direction):
            d = _d(direction)
            entry, exit_ = round_trip_edges(rh, core, sym, direction, qty, m_co)
            r = {"direction": direction, "entry_bps": None, "exit_bps": None, "now_rt_bps": None,
                 "expected_bps": None, "expected_usd": None, "per10k_usd": None,
                 "pct": None, "z": None, "adv_bps": None, "max_usd": None}
            if entry is not None:
                r["entry_bps"] = entry * 1e4
                r["exit_bps"] = exit_ * 1e4
                r["now_rt_bps"] = (entry + exit_) * 1e4
            if st:
                med, mad = st
                adv = (s_now - med) * d
                r["adv_bps"] = adv * 1e4
                r["z"] = adv / mad if mad > 0 else None
                r["pct"] = sum(1 for v in hist if v * d < s_now * d) / len(hist)
                if entry is not None:
                    exp = entry + exit_ + adv     # cross in now, cross out once s is back at the median
                    r["expected_bps"] = exp * 1e4
                    r["expected_usd"] = exp * size_usd
                    r["per10k_usd"] = exp * size_usd / (4 * size_usd) * 1e4
                    if r["pct"] >= 1 - ZONES["zone_q"]:   # in the entry zone: how much the books take
                        r["max_usd"] = max_size_usd(rh, core, sym, direction, adv, cap_bps())
            fund = d * (rh.funding_pct_hour(sym) - core.funding_pct_hour(sym)) / 100
            r["funding_day_usd"] = fund * 24 * size_usd
            return r

        if boosted:
            ev = evaluate(boosted)
        else:  # unknown class: show whichever side looks better
            a, b = evaluate("short_rh"), evaluate("long_rh")
            ev = a if (a["expected_bps"] or -1e9) >= (b["expected_bps"] or -1e9) else b

        if not st:
            signal = "мало даних"
        elif ev["entry_bps"] is None:
            signal = "тонкий стакан"
        elif ev["pct"] >= 1 - ZONES["zone_q"]:   # in the entry zone
            signal = "входити" if ev["expected_bps"] >= sig["enter_min_bps"] else "дорого"
        elif ev["pct"] <= ZONES["zone_q"]:       # in the exit zone
            signal = "виходити"
        else:
            signal = "чекати"

        st_rh = rh.stats.get(sym) or {}
        rows.append({
            "sym": sym,
            "cls": cls,
            "cls_label": CLASS_LABEL[cls],
            "boosted": boosted is not None,
            # hourly rule, equal rates: no boost that hour (docs, 11.12); boost_equal_any still lets the cheaper side trade
            "any_side": boosted is None and hourly_boost() and bool(CONFIG.get("boost_equal_any")),
            "dir_label": DIR_LABEL[ev["direction"]],
            "signal": signal,
            "spread_bps": s_now * 1e4,
            "median_bps": st[0] * 1e4 if st else None,
            "depth_usd": min(
                rh.books[sym].depth_usd(DEPTH_PCT) if sym in rh.books else 0,
                core.books[sym].depth_usd(DEPTH_PCT) if sym in core.books else 0,
            ),
            "volume_rh": float(st_rh.get("daily_quote_token_volume") or 0),
            "history_points": len(hist),
            **ev,
        })
    rows.sort(key=lambda r: (r["expected_bps"] is None, -(r["expected_bps"] or 0)))
    return rows


def _signed_positions(inst) -> dict[str, dict]:
    out = {}
    for p in inst.positions():
        q = float(p.get("position") or 0)
        if q == 0:
            continue
        sign = -1 if int(p.get("sign", 1)) < 0 else 1
        out[p["symbol"]] = {
            "qty": sign * q,
            "entry": float(p.get("avg_entry_price") or 0),
            "upnl": float(p.get("unrealized_pnl") or 0),
            "liq": float(p.get("liquidation_price") or 0),
            "value": abs(float(p.get("position_value") or 0)),
        }
    return out


def account_summary(inst) -> dict | None:
    acc = inst.account
    if not acc:
        return None
    total = float(acc.get("total_asset_value") or acc.get("collateral") or 0)
    im = float(acc.get("cross_initial_margin_requirement") or 0)
    mm = float(acc.get("cross_maintenance_margin_requirement") or 0)
    available = float(acc.get("available_balance") or 0)
    notional = sum(abs(float(p.get("position_value") or 0)) for p in inst.positions())
    imf = im / notional if notional and im else None   # effective initial margin per $1 of position
    net = sum((1 if int(p.get("sign", 1)) > 0 else -1) * abs(float(p.get("position_value") or 0))
              for p in inst.positions() if float(p.get("position") or 0))
    return {
        "label": inst.label,
        # how far ALL positions may move together against this account before it is liquidated (%):
        # a hedge leg is one-sided on its own exchange, and stocks move together, so per-position
        # liquidation prices (which assume the rest stand still) understate the risk
        "net_usd": net,
        "move_to_liq_pct": (total - mm) / (abs(net) + mm) * 100 if net and total else None,
        "index": inst.account_index,
        "total": total,
        "available": available,
        "margin_used_pct": im / total * 100 if total else 0,
        "maint_pct": mm / total * 100 if total else 0,
        "notional": notional,
        "imf": imf,
        # how much more position this account can open at the current leverage
        "capacity_usd": available / imf if imf else None,
        "age_sec": time.time() - inst.last_account_ts if inst.last_account_ts else None,
    }


def pairs(rh, core) -> list[dict]:
    a, b = _signed_positions(rh), _signed_positions(core)
    skew_lim = CONFIG["alerts"]["skew_pct"] / 100
    out = []
    for sym in sorted(a.keys() | b.keys()):
        pr, pc = a.get(sym), b.get(sym)
        qr, qc = (pr or {}).get("qty", 0), (pc or {}).get("qty", 0)
        if qr and qc and (qr > 0) != (qc > 0):
            skew = abs(abs(qr) - abs(qc)) / max(abs(qr), abs(qc))
            status = "хедж" if skew <= skew_lim else "перекос"
        elif qr and qc:
            skew, status = 1.0, "не хедж"
        else:
            skew, status = 1.0, "одна нога"
        direction = "short_rh" if (qr < 0 or (not qr and qc > 0)) else "long_rh"
        d = _d(direction)
        q = min(abs(qr), abs(qc)) if qr and qc else 0
        mark_rh, mark_co = rh.mark(sym), core.mark(sym)
        row = {
            "sym": sym,
            "cls_label": CLASS_LABEL[asset_class(sym)],
            "status": status,
            "direction": direction,
            "dir_label": DIR_LABEL[direction],
            "boost_ok": None if (side := boost_side(rh, core, sym)) is None else side == direction,
            "rh": pr, "core": pc,
            "skew_pct": skew * 100,
            "skew_usd": abs(abs(qr) - abs(qc)) * (mark_co or mark_rh or 0),
            "upnl_usd": (pr or {}).get("upnl", 0) + (pc or {}).get("upnl", 0),
            "locked_usd": None, "exit_now_usd": None, "if_closed_usd": None,
            "liq_dist_rh_pct": None, "liq_dist_core_pct": None,
            "spread_bps": None,
        }
        if q and pr and pc:
            row["locked_usd"] = d * (pr["entry"] - pc["entry"]) * q
            if direction == "short_rh":
                x1, x2 = core.fill(sym, "sell", q), rh.fill(sym, "buy", q)
            else:
                x1, x2 = rh.fill(sym, "sell", q), core.fill(sym, "buy", q)
            if x1 is not None and x2 is not None:
                ref = mark_co or x1
                row["exit_now_usd"] = (x1 - x2) * q - _fees(rh, core, sym) * q * ref
                row["if_closed_usd"] = row["locked_usd"] + row["exit_now_usd"]
        for key, pos, mark in (("liq_dist_rh_pct", pr, mark_rh), ("liq_dist_core_pct", pc, mark_co)):
            if pos and pos["liq"] > 0 and mark:
                row[key] = abs(mark - pos["liq"]) / mark * 100
        m_rh, m_co = rh.mid(sym), core.mid(sym)
        if m_rh and m_co:
            row["spread_bps"] = (m_rh - m_co) / m_co * 1e4
        out.append(row)
    return out
