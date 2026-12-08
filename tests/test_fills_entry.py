"""A live cycle is valued from our real fills, not the exchange's average entry. Run: python -m tests.test_fills_entry"""
from app.autotrader import AutoTrader


class Inst:
    def __init__(self, mid):
        self.m = mid

    def mid(self, sym):
        return self.m


def f(inst, side, px, size, ts):
    return {"inst": inst, "sym": "QQQ", "side": side, "price": px, "size": size, "usd": px * size, "fee_usd": 0.0, "ts": ts}


def main():
    a = AutoTrader.__new__(AutoTrader)
    a.rh, a.core = Inst(634.5), Inst(634.5)
    fills = [f("rh", "sell", 633.0, 1.0, 1000_000), f("core", "buy", 633.0, 1.0, 1000_500),
             # parallel Core close whose RH order missed, then the Core leg hedged back at a higher price
             f("core", "sell", 634.5, 1.0, 2000_000), f("core", "buy", 634.6, 1.0, 2000_500)]
    a.fills_fn = lambda t0, t1: [x for x in fills if t0 <= x["ts"] < t1]
    p = {"sym": "QQQ", "opened": 1000.0}
    pr = {"rh": {"qty": -1.0}, "core": {"qty": 1.0}}
    got = a._fills_entry(p, pr)
    assert abs(got - (-0.1)) < 1e-9, got          # exchange entry would say 633.0 - 634.6 = -1.6
    # fills still arriving (Core position bigger than our fills): fall back to the exchange's entry
    a._fx_cache = {}
    assert a._fills_entry(p, {"rh": {"qty": -1.0}, "core": {"qty": 2.0}}) is None
    # Core rounded up a lot: the extra 0.01 is valued at mid, not counted as spent cash
    a._fx_cache = {}
    fills[:] = [f("rh", "sell", 633.0, 1.0, 1000_000), f("core", "buy", 633.0, 1.0, 1000_500),
                f("core", "buy", 633.0, 0.0005, 1000_600)]
    got = a._fills_entry(p, {"rh": {"qty": -1.0}, "core": {"qty": 1.0005}})
    assert abs(got - 0.0005 * (634.5 - 633.0)) < 1e-9, got
    print("ok fills entry")


main()
