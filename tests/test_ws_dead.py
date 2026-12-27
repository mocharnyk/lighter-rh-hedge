"""A websocket that looks connected but sends nothing gets replaced. Run: python -m tests.test_ws_dead"""
import asyncio
import json

import websockets

from app import feeds

feeds.SUBSCRIBE_SEC = 0.4
CFG = {"label": "T", "rest": "http://127.0.0.1:1", "ws": ""}
STAT = {"market_stats": {"1": {"market_id": 1, "mark_price": "5"}}}


async def run(behave, max_idle=None, sec=2.5):
    """Serve each new connection with behave(n, ws), n = 1, 2, ...; returns (connections, stats messages)."""
    conns = []

    async def server(ws):
        conns.append(ws)
        await ws.send(json.dumps({"type": "connected"}))   # Lighter greets before any subscription
        await ws.recv()
        await behave(len(conns), ws)
        await ws.wait_closed()

    async with websockets.serve(server, "127.0.0.1", 0) as srv:
        inst = feeds.Instance("core", {**CFG, "ws": f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}"})
        inst.by_id = {1: "X"}
        got = []

        def handler(m):
            inst._on_stats(m)
            if "market_stats" in m:
                got.append(m)
        task = asyncio.create_task(inst._ws_loop(["market_stats/all"], handler, max_idle=max_idle))
        await asyncio.sleep(sec)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return len(conns), len(got), inst


async def send(ws, kind):
    await ws.send(json.dumps({"type": f"{kind}/market_stats", **STAT}))


async def lost_subscription(n, ws):       # 27.12.2026: the first connection never confirms
    if n > 1:
        await send(ws, "subscribed")


async def goes_silent(n, ws):             # confirmed, then nothing more on the first connection
    await send(ws, "subscribed")
    while n > 1:
        await asyncio.sleep(0.1)
        await send(ws, "update")


async def quiet(n, ws):                   # confirmed and rightly silent: an account without trades
    await send(ws, "subscribed")


async def main():
    (c1, g1, i1), (c2, g2, _), (c3, g3, _) = await asyncio.gather(
        run(lost_subscription), run(goes_silent, max_idle=0.5), run(quiet))
    assert c1 == 2 and g1 == 1 and i1.stats["X"]["mark_price"] == "5" and i1.last_stats_ts > 0, (c1, g1)
    assert c2 == 2 and g2 > 3, (c2, g2)
    assert c3 == 1 and g3 == 1, (c3, g3)      # no max_idle: a quiet stream is left alone

asyncio.run(main())
print("ok")
