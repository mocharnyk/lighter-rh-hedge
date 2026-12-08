"""Offline checks for the auto-hedger in dry mode. Run: python -m tests.test_hedger"""
import asyncio
import time

from app.feeds import Book
from app.hedger import Hedger

MARKET = {"market_id": 10, "supported_size_decimals": 2, "supported_price_decimals": 2,
          "min_base_amount": "0.05", "min_quote_amount": "10"}


class Inst:
    def __init__(self):
        self.markets = {"AAPL": dict(MARKET), "TSLA": dict(MARKET, market_id=11)}
        self.qty = {"AAPL": 0.0, "TSLA": 0.0}
        self.last_pos_ts = time.time()
        self.account_index = 1
        b = Book()
        b.apply({"bids": [{"price": "270.00", "size": "100"}], "asks": [{"price": "270.10", "size": "100"}]}, True)
        self.books = {"AAPL": b, "TSLA": b}

    position_qty = lambda self, s: self.qty[s]
    mid = lambda self, s: 270.05
    fill = lambda self, s, side, q: self.books[s].walk(side, q)


class Store(dict):
    get = lambda self, k, d=None: dict.get(self, k, d)
    set = dict.__setitem__


class Bot:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)


async def main():
    rh, core, bot = Inst(), Inst(), Bot()
    core.qty["TSLA"] = 2.0          # unrelated Core position, must never be touched
    h = Hedger(rh, core, Store(), bot, ["AAPL", "TSLA"])
    assert h.mode == "dry"

    await h._step()                 # first look: nothing hedged, nothing adopted
    assert h.managed == set() and not bot.sent

    rh.qty["AAPL"] = -3.0           # phone: short 3 AAPL on RH
    await h._step()
    assert h.managed == {"AAPL"}, h.managed
    assert len(bot.sent) == 1 and "купити 3" in bot.sent[0], bot.sent
    assert abs(h.dry_offset["AAPL"] - 3.0) < 1e-9

    await h._step()                 # virtual fill → already hedged, no repeat
    assert len(bot.sent) == 1, bot.sent

    rh.qty["AAPL"] = -1.0           # phone: partial close
    await h._step()
    assert "продати 2" in bot.sent[-1], bot.sent[-1]

    rh.qty["AAPL"] = 0.0            # phone: fully closed
    await h._step()
    assert "продати 1" in bot.sent[-1], bot.sent[-1]
    await h._step()
    assert "AAPL" not in h.managed  # both flat → released
    assert not any("TSLA" in s for s in bot.sent)

    rh.last_pos_ts = time.time() - 999   # stale data → no action at all
    rh.qty["AAPL"] = -5.0
    n = len(bot.sent)
    await h._step()
    assert len(bot.sent) == n

    rh.last_pos_ts = time.time()
    await h.set_mode("off")
    await h._step()                 # off: tracks managed set, sends nothing
    assert len(bot.sent) == n and "AAPL" in h.managed

    msg = await h.set_mode("live")  # no API key configured → refused
    assert h.mode == "off" and "Не можу" in msg, msg

    # Core leg is rounded up so it is never smaller than RH (full hedge boost)
    await h.set_mode("dry")
    rh.qty["AAPL"] = 0.0
    await h._step()
    h.dry_offset.clear()
    rh.qty["AAPL"] = -0.0463        # like the real test: lot step 0.01 here → Core must be 0.05
    await h._step()
    assert abs(h.dry_offset["AAPL"] - 0.05) < 1e-9, h.dry_offset
    rh.qty["AAPL"] = 0.0
    await h._step()
    assert abs(h.dry_offset["AAPL"]) < 1e-9, h.dry_offset

    # shortfall below the $10 minimum order: top up with a minimum order (Core ends ≥ RH), then stop
    h.dry_offset.clear()
    rh.qty["AAPL"] = -1.0
    await h._step()                                  # opens 1.00 on Core
    rh.qty["AAPL"] = -1.02                           # +0.02 (~$5) more on RH: below the $10 minimum
    await h._step()
    assert h.dry_offset["AAPL"] >= 1.02 - 1e-9, h.dry_offset           # topped up, not left short
    n = len(bot.sent)
    await h._step()
    assert len(bot.sent) == n                        # slightly over-hedged now: no more orders
    rh.qty["AAPL"] = 0.0
    await h._step()
    h.dry_offset.clear()

    # no cap by default: 20 AAPL (~$5.4k) is hedged in full
    await h.set_mode("dry")
    rh.qty["AAPL"] = -20.0
    await h._step()
    assert abs(h.dry_offset["AAPL"] - 20.0) < 1e-9, h.dry_offset
    rh.qty["AAPL"] = 0.0
    await h._step()

    # with a cap configured the hedge stops at the cap
    h.cfg = dict(h.cfg, max_notional_usd=3000)
    # cap: 20 AAPL ≈ $5.4k > $3k limit → hedge only up to the cap
    await h.set_mode("dry")
    rh.qty["AAPL"] = -20.0
    await h._step()
    assert any("ліміт" in s for s in bot.sent), bot.sent[-2:]
    assert abs(h.dry_offset["AAPL"] - round(3000 / 270.05, 2)) < 1e-9, h.dry_offset
    print("ok")


async def live_quiet():
    """Live: the auto trader's own markets get their Core order, but no ⚡️ card (the bot reports them);
    a market traded by hand keeps its card."""
    rh, core, bot = Inst(), Inst(), Bot()
    h = Hedger(rh, core, Store(), bot, ["AAPL", "TSLA"])
    orders = []

    class Signer:
        ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

        async def create_order(self, **kw):
            orders.append(kw)
            return None, None, None
    h.signer, h.mode = Signer(), "live"
    h.quiet_fn = lambda: {"AAPL"}
    await h._step()                                   # first look
    rh.qty["AAPL"], rh.qty["TSLA"] = -3.0, -1.0
    await h._step()
    assert len(orders) == 2, orders
    assert not any("AAPL" in s for s in bot.sent), bot.sent
    assert any(s.startswith("⚡️ Хедж TSLA: Core купити 1") for s in bot.sent), bot.sent
    print("ok quiet")


async def parallel():
    """The Core leg sent with the RH order: managed at once, no double hedge while it lands, and any
    mismatch is evened to -RH (RH missed -> the Core leg is closed; Core missed -> hedged after the wait)."""
    rh, core, bot = Inst(), Inst(), Bot()
    h = Hedger(rh, core, Store(), bot, ["AAPL", "TSLA"])
    orders = []

    class Signer:
        ORDER_TYPE_MARKET, ORDER_TIME_IN_FORCE_IMMEDIATE_OR_CANCEL, DEFAULT_IOC_EXPIRY = 1, 0, 0

        async def create_order(self, **kw):
            orders.append(kw)
            return None, None, None
    h.signer, h.mode = Signer(), "live"
    await h._step()                                    # first look
    assert await h.fire("AAPL", True, 1.854, 270.2, wait_sec=0.2) is None
    o = orders[-1]
    assert o["base_amount"] == 186 and o["price"] == 27020 and not o["reduce_only"] and not o["is_ask"], o   # lot up
    assert "AAPL" in h.managed
    # both filled: RH -1.854, Core +1.86 -> nothing more to send, even right away
    rh.qty["AAPL"], core.qty["AAPL"] = -1.854, 1.86
    await h._step()
    assert len(orders) == 1, orders
    # RH missed, Core filled: within the wait nothing, after it Core is closed back to 0
    rh.qty["AAPL"], core.qty["AAPL"] = 0.0, 0.0
    h.inflight.clear(); h.managed.discard("AAPL"); h.last_rh = {"AAPL": 0.0, "TSLA": 0.0}
    await h.fire("AAPL", True, 1.0, 270.2, wait_sec=0.2)
    await h._step()                                    # a step before the Core fill shows (all matched)
    core.qty["AAPL"] = 1.0
    await h._step()
    assert len(orders) == 2, orders                    # still waiting for the RH fill to show
    await asyncio.sleep(0.25)
    await h._step()
    assert len(orders) == 3 and orders[-1]["is_ask"] and orders[-1]["reduce_only"], orders[-1]   # orphan closed
    # Core missed, RH filled: hedged the usual way once the wait is over
    core.qty["AAPL"], rh.qty["AAPL"] = 0.0, 0.0
    await h._step(); h.inflight.clear(); h.failures.clear()
    await h.fire("TSLA", False, 1.0, 269.9, wait_sec=0.2)
    rh.qty["TSLA"] = 1.0
    await h._step()
    n = len(orders)
    await asyncio.sleep(0.25)
    await h._step()
    assert len(orders) == n + 1 and orders[-1]["is_ask"] and orders[-1]["base_amount"] == 100, orders[-1]
    h.mode = "dry"
    assert await h.fire("AAPL", True, 1.0, 270.2) == "хедж не live"
    print("ok parallel")


asyncio.run(main())
asyncio.run(live_quiet())
asyncio.run(parallel())


async def warm():
    """Nonces are fetched at start, not on the first order."""
    from app.timing import warm_nonces
    got = []

    class NM:
        api_keys_list = [4]

        async def _ensure_nonce(self, k):
            got.append(k)
    await warm_nonces(type("S", (), {"nonce_manager": NM()})())
    await warm_nonces(object())                       # no nonce manager: nothing to do
    assert got == [4], got
    print("ok warm")


asyncio.run(warm())
