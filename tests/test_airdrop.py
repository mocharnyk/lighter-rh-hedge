"""Airdrop seller: only LIT above the start balance is sold, in IOC tries capped under the best bid.
Run: python -m tests.test_airdrop"""
import asyncio

from app.airdrop import DropSeller, lit_free

CFG = {"mode": "live", "asset": "LIT", "market_id": 2049, "min_qty": 5, "slice_pct": 3, "min_price": 0,
       "retry_sec": 0, "size_decimals": 2, "price_decimals": 4}


class Store(dict):
    get = lambda self, k, d=None: dict.get(self, k, d)
    set = dict.__setitem__


class Bot:
    def __init__(self):
        self.sent = []

    async def send(self, t):
        self.sent.append(t)


class Acc:
    def __init__(self, lit):
        self.lit = lit
        self.account = None
        self.http = self

    async def refresh_account(self):
        self.account = {"assets": [{"symbol": "LIT", "balance": str(self.lit), "locked_balance": "0"}]}

    async def get(self, path, params=None):
        book = {"bids": [{"price": "2.00", "remaining_base_amount": "300"},
                         {"price": "1.95", "remaining_base_amount": "300"},
                         {"price": "1.50", "remaining_base_amount": "10000"}]}
        return type("R", (), {"raise_for_status": lambda s: None, "json": lambda s: book})()


class Signer:
    ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

    def __init__(self, acc):
        self.acc, self.orders = acc, []

    async def create_order(self, **kw):
        self.orders.append(kw)
        # the book takes what sits down to the limit (2.00 and 1.95 levels: 600 LIT)
        self.acc.lit -= min(kw["base_amount"] / 100, 600 if len(self.orders) == 1 else 1e9)
        return None, None, None


async def main():
    assert lit_free(None, "LIT") is None and lit_free({"assets": []}, "LIT") == 0.0
    core, rh, bot = Acc(0.39), Acc(0.0), Bot()
    s = Signer(core)
    d = DropSeller(core, rh, Store(), bot, lambda: s, dict(CFG))
    d.cfg["poll_sec"] = 0
    await d.step(now=1)
    assert d.baseline == 0.39 and not s.orders and not bot.sent      # LIT already there is not the drop
    core.lit = 0.39 + 1000.0                                          # the drop lands
    await d.step(now=2)
    o = s.orders[0]
    assert o["is_ask"] and o["base_amount"] == 100000 and o["market_index"] == 2049, o
    assert o["price"] == 19400, o                                     # 3% under the 2.00 best bid
    assert "Прийшов дроп" in bot.sent[0], bot.sent
    await d.step(now=3)                                               # the rest goes on the next try
    assert len(s.orders) == 2 and s.orders[1]["base_amount"] == 40000, s.orders
    assert any("Продав дроп" in t for t in bot.sent), bot.sent
    assert abs(core.lit - 0.39) < 1e-9 and d.baseline == 0.39
    await d.step(now=4)
    assert len(s.orders) == 2                                         # nothing new: nothing sold
    # dry: tells, never sells
    core2 = Acc(10.0)
    s2 = Signer(core2)
    d2 = DropSeller(core2, Acc(0), Store(), Bot(), lambda: s2, dict(CFG, mode="dry"))
    await d2.step(now=1)
    core2.lit = 500.0
    await d2.step(now=2)
    assert not s2.orders and "сухий" in d2.bot.sent[0]
    # min_price floor wins over slice_pct
    q, lim, _ = DropSeller.plan([(2.0, 100)], 50, 3, 1.99, 2)
    assert lim == 1.99 and q == 50
    print("ok airdrop")


asyncio.run(main())
