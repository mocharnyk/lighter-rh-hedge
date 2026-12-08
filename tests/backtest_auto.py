"""Paper backtest of auto-trader entry/exit rules on stored spread history (mid spread, constant cost).
Run on the server: python -m tests.backtest_auto  (reads data/lighter.db, prints a table)."""
import bisect
import sqlite3
import sys

from app.odds import reversion_odds

DB = sys.argv[1] if len(sys.argv) > 1 else "/home/lighter/app/data/lighter.db"
# round-trip cost per symbol (bps, $2k, books + fees), from the live scanner
COST = {"AAPL": 2.0, "NVDA": 3.0, "AMD": 5.0, "TSLA": 3.0, "META": 4.9, "PLTR": 4.5, "MU": 6.3, "MSFT": 3.5,
        "GOOGL": 3.0, "AMZN": 3.0, "BTC": 2.5, "ETH": 3.0}
D = -1   # long RH: favourability x = −s
STOP_BPS = 8.0        # ≈ −$5 on $6k
HOLD = 4 * 3600
REGIME = 1793912400   # 2026-11-05 21:00 UTC: everyone flipped to long RH / short Core


def series(db, sym):
    rows = db.execute("SELECT ts, s FROM spread WHERE sym = ? AND ts >= ? ORDER BY ts", (sym, REGIME)).fetchall()
    return [r[0] for r in rows], [r[1] * 1e4 for r in rows]


def run(ts, s, cost, entry_pct, profit, use_odds, min_odds=0.75, window=3600, step=30, min_exp=None):
    trades, i, n = [], 0, len(ts)
    lo = 0
    last_check = 0
    while i < n:
        t = ts[i]
        if t - last_check < step:
            i += 1
            continue
        last_check = t
        lo = bisect.bisect_left(ts, t - window, lo)
        win = s[lo:i + 1]
        if len(win) < 60 or t - ts[0] < 3 * 3600:   # warm-up: odds need some history of the new regime
            i += 1
            continue
        x = D * s[i]
        pct = sum(1 for v in win if D * v < x) / len(win)
        if pct < entry_pct:
            i += 1
            continue
        if min_exp is not None:   # the scanner's "expected per cycle": cost back if the spread returns to the hour median
            xs = sorted(D * v for v in win)
            if -cost + (x - xs[len(xs) // 2]) < min_exp:
                i += 1
                continue
        if use_odds:
            hold = min(HOLD, max(3600, (t - ts[0]) / 3))   # same horizon rule as the bot
            o = reversion_odds(ts[:i + 1], s[:i + 1], D, s[i], cost + profit, int(hold))
            if not o or o.get("p") is None or o["p"] < min_odds:
                i += 1
                continue
        # exit: x fell by cost + profit (plus), or rose by STOP, or HOLD passed (mark to market)
        target, stop = x - cost - profit, x + STOP_BPS
        j = i + 1
        res = None
        while j < n and ts[j] - t <= 48 * 3600:
            xj = D * s[j]
            if xj <= target:
                res = (profit, ts[j] - t, "plus"); break
            if xj >= stop:
                res = (-(xj - x) - cost, ts[j] - t, "stop"); break
            j += 1
        if res is None:   # still open at the end of the data (marked to market) or held too long
            res = (-(D * s[j - 1] - x) - cost, ts[j - 1] - t, "open" if j >= n else "hold")
        trades.append(res)
        i = j + 1
    return trades


def main():
    db = sqlite3.connect(DB)
    variants = [("топ 10%, +1 bps", 0.90, 1.0, False, None),
                ("твоє: очік ≥ −0.25, вихід > 0", 0.65, 0.05, False, -0.25),
                ("твоє: очік ≥ −0.25, вихід ≥ +0.25", 0.65, 0.25, False, -0.25),
                ("твоє + топ 10%, вихід ≥ +0.25", 0.90, 0.25, False, -0.25),
                ("очік ≥ 0, вихід ≥ +0.5", 0.65, 0.5, False, 0.0)]
    for name, ep, pr, uo, me in variants:
        tot = []
        per = {}
        for sym, cost in COST.items():
            ts, s = series(db, sym)
            if len(ts) < 1000:
                continue
            tr = run(ts, s, cost, ep, pr, uo, min_exp=me)
            per[sym] = tr
            tot += tr
        if not tot:
            print(name, "no trades"); continue
        wins = sum(1 for p, _, k in tot if k == "plus")
        bps_sum = sum(p for p, _, _ in tot)
        med_min = sorted(d for _, d, _ in tot)[len(tot) // 2] / 60
        print(f"{name:34s} угод {len(tot):4d} · у плюс {wins / len(tot) * 100:5.1f}% · "
              f"сума {bps_sum:+8.1f} bps · сер {bps_sum / len(tot):+5.2f} bps · медіана {med_min:5.0f} хв · "
              f"стопів {sum(1 for *_, k in tot if k == 'stop')} · ще відкриті {sum(1 for *_, k in tot if k == 'open')}")
        print("   " + " ".join(f"{k}:{len(v)}/{sum(1 for *_, q in v if q == 'plus')}" for k, v in per.items()))


main()
