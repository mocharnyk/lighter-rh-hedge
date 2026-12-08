"""Offline checks for the leverage keeper. Run: python -m tests.test_leverage"""
import asyncio

from app.leverage import Leverage, current_imf, wanted_imf


class Resp:
    def __init__(self, d):
        self.d = d

    def raise_for_status(self):
        pass

    def json(self):
        return self.d


class Http:
    def __init__(self, details):
        self.details = details

    async def get(self, path, params=None):
        return Resp({"order_book_details": [self.details[params["market_id"]]]})


class Inst:
    def __init__(self, label, markets, positions, details):
        self.label, self.markets = label, markets
        self.account = {"positions": positions}
        self.http = Http(details)


class Signer:
    CROSS_MARGIN_MODE = 0

    def __init__(self):
        self.calls = []

    async def update_leverage(self, mid, mode, lev):
        self.calls.append((mid, mode, round(lev, 4)))
        return None, None, None


async def main():
    assert wanted_imf(10, 400) == 1000 and wanted_imf(10, 2000) == 2000   # a 5x-max market stays at 5x
    markets = {"XAU": {"market_id": 40}, "AMZN": {"market_id": 11}, "META": {"market_id": 7}, "OPENAI": {"market_id": 9}}
    details = {40: {"min_initial_margin_fraction": 400, "default_initial_margin_fraction": 5000},
               11: {"min_initial_margin_fraction": 400, "default_initial_margin_fraction": 5000},
               7: {"min_initial_margin_fraction": 400, "default_initial_margin_fraction": 5000},
               9: {"min_initial_margin_fraction": 2000, "default_initial_margin_fraction": 5000}}
    pos = [{"market_id": 40, "initial_margin_fraction": "50.00"},   # 2x → 10x
           {"market_id": 11, "initial_margin_fraction": "6.66"},    # 15x → 10x
           {"market_id": 7, "initial_margin_fraction": "10.00"}]    # already 10x: untouched
    inst = Inst("RH", markets, pos, details)
    assert current_imf(inst, 40) == 5000 and current_imf(inst, 9) is None
    s = Signer()
    lv = Leverage(lambda: {"leverage": 10}, lambda: list(markets), [(inst, lambda: s)])
    lv.gap = 0
    done = await lv.ensure()
    assert sorted(s.calls) == [(9, 0, 5.0), (11, 0, 10.0), (40, 0, 10.0)], s.calls   # OPENAI never touched: default 2x → its max 5x
    assert "RH XAU 10x" in done
    s.calls.clear()
    await lv.ensure()                     # nothing left to change for the touched ones
    assert (40, 0, 10.0) not in s.calls and (11, 0, 10.0) not in s.calls, s.calls
    print("ok")


asyncio.run(main())
