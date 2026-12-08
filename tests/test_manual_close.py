"""Dashboard close of a manual pair: the whole RH leg, reduce-only, once; refused for bot pairs and unsafe states."""
import asyncio
import os
import tempfile
import time
from types import SimpleNamespace

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.guard import LiqGuard  # noqa: E402


class Inst:
    def __init__(self, q=0.0, book_age=1.0):
        self.q, self.last_pos_ts = q, time.time()
        self.books = {s: SimpleNamespace(ts=time.time() - book_age) for s in ("XAU", "AMZN")}

    def position_qty(self, sym):
        return self.q


class Orders:
    def __init__(self, err=None, rh=None, fill=1.0):
        self.calls, self.err, self.rh, self.fill = [], err, rh, fill

    def ready(self):
        return None

    def count_last_hour(self):
        return 0

    async def place(self, sym, is_buy, qty, reduce_only, slip_pct, limit_px=None):
        self.calls.append((sym, is_buy, qty, reduce_only))
        if not self.err:
            self.rh.q += (qty if is_buy else -qty) * self.fill
        return self.err


class Bot:
    def __init__(self):
        self.msgs = []

    async def send(self, text):
        self.msgs.append(text)


class Store:
    def get(self, k, d=None):
        return d


def make(pairs, owned=(), err=None, mode="live", paused=(), core_ts=None, signer=True, started=True,
         book_age=1.0, fill=1.0):
    rh_q = next(((p.get("rh") or {}).get("qty", 0) for p in pairs), 0)
    rh, core = Inst(rh_q, book_age), Inst(-rh_q)
    if core_ts is not None:
        core.last_pos_ts = core_ts
    hedger = SimpleNamespace(mode=mode, paused=set(paused), rh=rh, core=core, last_rh={} if started else None,
                             can_go_live=lambda: None if signer else "підписувач ще не готовий")
    o, b = Orders(err, rh, fill), Bot()
    return LiqGuard(Store(), b, o, lambda: pairs, lambda: hedger, lambda: set(owned)), o, b


async def main():
    short = [{"sym": "XAU", "rh": {"qty": -0.5}, "core": {"qty": 0.5}}]
    g, o, b = make(short)
    assert await g.close_manual("XAU") is None
    assert o.calls == [("XAU", True, 0.5, True)], o.calls          # buy back the short, reduce-only
    assert len(b.msgs) == 1
    assert await g.close_manual("XAU") == "вже закривається" and len(o.calls) == 1

    g, o, _ = make([{"sym": "AMZN", "rh": {"qty": 3}, "core": {"qty": -3}}])
    assert await g.close_manual("AMZN") is None and o.calls == [("AMZN", False, 3, True)]

    g, o, _ = make(short, owned={"XAU"})
    assert "бота" in await g.close_manual("XAU") and not o.calls

    g, o, _ = make([{"sym": "XAU", "rh": None, "core": {"qty": 0.5}}])
    assert await g.close_manual("XAU") and not o.calls
    g, o, _ = make(short)
    assert await g.close_manual("QQQ") and not o.calls              # no such pair

    g, o, _ = make(short, mode="dry")
    assert await g.close_manual("XAU") and not o.calls
    g, o, _ = make(short, paused={"XAU"})
    assert "паузі" in await g.close_manual("XAU") and not o.calls
    g, o, _ = make(short, core_ts=time.time() - 60)
    assert "застаріли" in await g.close_manual("XAU") and not o.calls

    g, o, _ = make(short, signer=False)                          # live in the store, Core signer not up yet
    assert "не готовий" in await g.close_manual("XAU") and not o.calls
    g, o, _ = make(short, started=False)                         # Hedger has not looked at RH yet
    assert "не стартував" in await g.close_manual("XAU") and not o.calls
    g, o, _ = make(short, book_age=60)
    assert "стакан" in await g.close_manual("XAU") and not o.calls

    g, o, b = make(short, fill=0)                                # IOC met no price: not a success, retry allowed
    assert "не видно" in await g.close_manual("XAU") and not b.msgs
    assert "не видно" in await g.close_manual("XAU") and len(o.calls) == 2
    g, o, b = make(short, fill=0.6)                              # partial: reported, and a second click finishes it
    assert await g.close_manual("XAU") is None and "Частково" in b.msgs[0]
    assert await g.close_manual("XAU") is None and abs(o.calls[1][2] - 0.2) < 1e-9

    g, o, b = make(short, err="код 400: nope")                    # a failed order can be retried at once
    assert await g.close_manual("XAU") == "код 400: nope" and not b.msgs
    assert await g.close_manual("XAU") == "код 400: nope" and len(o.calls) == 2
    print("ok")


asyncio.run(main())
