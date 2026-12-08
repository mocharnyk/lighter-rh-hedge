"""Offline checks for Telegram routing. Run: python -m tests.test_telegram"""
import asyncio

from app.telegram import Alerts, Bot


class Store(dict):
    get = lambda self, k, d=None: dict.get(self, k, d)
    set = dict.__setitem__


def msg(chat, sender, text, kind="group"):
    return {"chat": {"id": chat, "type": kind}, "from": {"id": sender}, "text": text}


async def main():
    from app.settings import CONFIG
    CONFIG["alerts"].update({"entry": True, "exit": True})   # signal alerts are off in config.json
    bot = Bot(Store({"tg_chat": "111"}))      # owner user id 111
    bot.enabled = True
    out, cmds = [], []
    bot.send = lambda text, chat=None, buttons=None: _rec(out, text, chat or bot.chat_id)

    async def command(text):
        cmds.append(text)
        return f"reply:{text}"
    bot.command_fn = command

    await bot.handle(msg(-500, 222, "/notify_here"))          # stranger can't redirect alerts
    assert bot.chat_id == "111" and not out
    await bot.handle(msg(-500, 111, "/notify_here@LighterFarmBot"))
    assert bot.chat_id == "-500" and out[-1][1] == "-500"
    await bot.handle(msg(-500, 222, "/live"))                  # partner in the alert group controls too
    assert cmds[-1] == "/live" and out[-1] == ("reply:/live", "-500")
    await bot.handle(msg(-500, 222, "/notify_me"))             # but can't move the alerts away
    assert bot.chat_id == "-500"
    await bot.handle(msg(-777, 222, "/status"))                # nor use the bot from any other chat
    assert cmds[-1] == "/live"
    await bot.handle(msg(-500, 222, "/status"))
    assert cmds[-1] == "/status" and out[-1] == ("reply:/status", "-500")
    await bot.handle(msg(-500, 111, "/dry"))                   # owner controls from the group
    assert cmds[-1] == "/dry" and out[-1][1] == "-500"
    await bot.handle(msg(111, 111, "/stop", "private"))        # and privately; reply goes to private
    assert out[-1] == ("reply:/stop", "111")
    await bot.handle({"chat": {"id": -500, "type": "group"}, "from": {"id": 0}, "migrate_to_chat_id": -100500})
    assert bot.chat_id == "-100500"
    await bot.handle(msg(111, 111, "/notify_me", "private"))
    assert bot.chat_id == "111"

    # watchlist: commands, entry alerts only for watched tickers, buttons
    await bot.handle(msg(111, 111, "/watch aapl", "private"))
    await bot.handle(msg(-500, 222, "/watch HYPE"))            # stranger can't edit the list
    assert bot.watchlist.get() == ["AAPL"], bot.watchlist.get()
    row = lambda s: {"sym": s, "signal": "входити", "pct": 0.95, "boosted": True, "cls_label": "акція",
                     "dir_label": "шорт RH / лонг Core", "expected_usd": 0.4, "expected_bps": 2.7,
                     "entry_bps": -5.0, "spread_bps": -6.0, "median_bps": -8.9, "funding_day_usd": 0.1,
                     "depth_usd": 186000}
    alerts = Alerts(bot)
    assert alerts.collect([row("AAPL"), row("HYPE")], [], [], {}, 1500, 1) == []   # first check in the zone: wait
    got = alerts.collect([row("AAPL"), row("HYPE")], [], [], {}, 1500, 1)
    assert len(got) == 1 and "AAPL" in got[0][0] and "HYPE" not in got[0][0], got
    btns = [b.get("callback_data") for b in got[0][1][0]]
    assert "unwatch:AAPL" in btns and "mute:AAPL" in btns
    # how big a leg the books take is in the alert; a cycle dearer than the cap (1 bps) is not alerted
    from app.telegram import entry_message
    assert "По стакану можна до <b>$7,500" in entry_message(row("AAPL") | {"max_usd": 7500}, 2000, 1)[0]
    assert "📏" not in entry_message(row("AAPL"), 2000, 1)[0]
    dear = lambda s: row(s) | {"expected_bps": -5.4, "expected_usd": -1.09}
    alerts.last.clear()
    alerts.collect([dear("AAPL")], [], [], {}, 1500, 1)
    assert alerts.collect([dear("AAPL")], [], [], {}, 1500, 1) == []

    answers = []
    async def post(path, json=None):
        answers.append(json)
    bot.http.post = post
    await bot.handle_callback({"id": "1", "from": {"id": 222}, "data": "unwatch:AAPL"})
    assert bot.watchlist.get() == ["AAPL"] and "учасники" in answers[-1]["text"]
    await bot.handle_callback({"id": "2", "from": {"id": 111}, "data": "mute:AAPL"})
    assert bot.is_muted("AAPL")
    alerts.last.clear()
    assert alerts.collect([row("AAPL")], [], [], {}, 1500, 12) == []   # muted
    await bot.handle_callback({"id": "3", "from": {"id": 111}, "data": "unwatch:AAPL"})
    assert bot.watchlist.get() == []
    print("ok")


async def _rec(out, text, chat):
    out.append((text, str(chat)))


async def outbox():
    """send() never waits on Telegram: a slow or failing API delays only the messages, in order,
    with one retry for a 5xx."""
    bot = Bot(Store({"tg_chat": "111"}))
    bot.enabled = True
    posted, calls = [], {"n": 0}

    class R:
        def __init__(self, code):
            self.status_code, self.text = code, "Bad Gateway" if code == 502 else "ok"

        def json(self):
            return {}

    async def post(path, json=None):
        calls["n"] += 1
        await asyncio.sleep(0.2)                      # a slow Telegram
        if calls["n"] == 1:
            return R(502)                             # the first try of the first message fails
        posted.append(json["text"])
        return R(200)
    bot.http.post = post
    import app.telegram as T
    real_sleep = T.asyncio.sleep
    t = asyncio.get_running_loop().time()
    for i in range(3):
        await bot.send(f"m{i}")
    assert asyncio.get_running_loop().time() - t < 0.05, "send waited for Telegram"
    T.asyncio.sleep = lambda s: real_sleep(min(s, 0.01))   # skip the 3 s retry pause in the test
    try:
        for _ in range(100):
            if len(posted) == 3:
                break
            await real_sleep(0.05)
    finally:
        T.asyncio.sleep = real_sleep
    assert posted == ["m0", "m1", "m2"] and calls["n"] == 4, (posted, calls)
    print("ok outbox")


asyncio.run(main())
asyncio.run(outbox())
