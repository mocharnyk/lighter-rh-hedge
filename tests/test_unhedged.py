"""A live RH leg that Core never mirrors (Core down) is closed after unhedged_close_sec; a hedged one is not."""
import asyncio
import os
import tempfile
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import AutoTrader  # noqa: E402


class Inst:
    def __init__(self, q, seen=1.0):
        self.q, self.last_pos_ts = q, seen

    def position_qty(self, sym):
        return self.q


def bot(rh, core):
    closed = []

    async def close(p, reason, now=None, signal_usd=None):
        closed.append(reason)
        return True
    return SimpleNamespace(rh=Inst(rh), core=core, _closing=set(), mk=SimpleNamespace(active=set()),
                           naked_since={}, naked_try={}, close=close), closed


async def main():
    c = {"unhedged_close_sec": 90}
    p = {"sym": "NVDA", "live": True}
    run = AutoTrader._unhedged

    b, closed = bot(-15.0, Inst(0.0))                  # one leg: waits, then closes
    assert await run(b, p, 1000, c) and not closed
    assert await run(b, p, 1089, c) and not closed
    assert await run(b, p, 1091, c) and closed == ["не вдалося захеджувати"], closed
    assert not b.naked_since

    b, closed = bot(-15.0, Inst(15.0))                 # hedged: nothing
    assert not await run(b, p, 1000, c) and not await run(b, p, 2000, c) and not closed

    b, closed = bot(-15.0, Inst(0.0, seen=0))          # Core positions never read: unknown, not naked
    assert not await run(b, p, 1000, c) and not await run(b, p, 2000, c) and not closed

    b, closed = bot(-15.0, Inst(0.0))                  # Core catches up in time: timer resets
    await run(b, p, 1000, c)
    b.core.q = 15.0
    assert not await run(b, p, 1050, c) and not b.naked_since
    b.core.q = 0.0
    await run(b, p, 1060, c)
    assert await run(b, p, 1100, c) and not closed     # only 40 s since it went naked again

    b, closed = bot(-15.0, Inst(0.0))                  # paper position: not touched
    assert not await run(b, {"sym": "NVDA", "live": False}, 5000, c) and not closed
    print("ok")


asyncio.run(main())
