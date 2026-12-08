"""How often did the spread revert enough to close a cycle at break-even?

Work in "favourability" x = d·s (bps): high x is a good moment to enter, and a cycle opened at x0
breaks even once x has fallen by the round-trip cost c (book crossing both ways + fees).
For every past moment whose x was within a small band of today's level, look ahead `horizon`
and record whether (and how fast) x dropped by c. Pure functions on plain lists so they can run
in a worker thread on a copy of the history.
"""
import bisect
import statistics

GRID_SEC = 300   # resample to 5 minutes: history mixes 5-minute candles and 10-second samples


def resample(ts: list[int], s: list[float], grid: int = GRID_SEC) -> tuple[list[int], list[float]]:
    out_t, out_s = [], []
    for t, v in zip(ts, s):
        b = t - t % grid
        if out_t and out_t[-1] == b:
            out_s[-1] = v          # keep the last value in each bucket
        else:
            out_t.append(b)
            out_s.append(v)
    return out_t, out_s


def reversion_odds(ts: list[int], s_bps: list[float], d: int, now_bps: float, cost_bps: float,
                   horizon_sec: int, min_samples: int = 20) -> dict | None:
    t, v = resample(ts, s_bps)
    if len(t) < 50:
        return None
    x = [d * a for a in v]
    x_now = d * now_bps
    mad = statistics.median(abs(a - statistics.median(x)) for a in x) or 0.5
    band = max(0.5, 0.35 * mad)
    need = max(cost_bps, 0.0)
    last_start = t[-1] - horizon_sec
    hits, times, n = 0, [], 0
    for i, (ti, xi) in enumerate(zip(t, x)):
        if ti > last_start:
            break
        if abs(xi - x_now) > band:
            continue
        n += 1
        target = xi - need
        end = bisect.bisect_right(t, ti + horizon_sec, lo=i + 1)
        for j in range(i + 1, end):
            if x[j] <= target:
                hits += 1
                times.append(t[j] - ti)
                break
    if n < min_samples:
        return {"samples": n, "p": None, "median_min": None, "band_bps": band}
    return {"samples": n, "p": hits / n, "median_min": statistics.median(times) / 60 if times else None,
            "band_bps": band}
