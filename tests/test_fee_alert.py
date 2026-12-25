"""A change of the taker fee an account pays is told in Telegram once per change (no network).
Run: python -m tests.test_fee_alert"""
import asyncio
import os
import tempfile
import time
from pathlib import Path

os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "f.db")
from app import main  # noqa: E402
from app.autotrader import cfg  # noqa: E402
from app.journal import Journal  # noqa: E402

rh, core, j = main.rh, main.core, main.journal
rh.account_index, core.account_index = 1, 2
sent = []


async def fake_send(text, chat=None, buttons=None):
    sent.append(text)


main.bot.send = fake_send
now = int(time.time() * 1000)
c = cfg()
leg = c["live_max_usd"]
RHW = 0.0005                                   # the Robinhood Wallet tier: 0.05% of every fill


def fill(tid, ago_ms, acc, fee, sym="AAPL"):
    """Our market sell of $5,000 `ago_ms` back; `fee` in millionths of notional, as the exchange sends it."""
    return {"trade_id": tid, "timestamp": now - ago_ms, "market_symbol": sym, "price": "100", "size": "50",
            "usd_amount": "5000", "ask_account_id": acc, "bid_account_id": 9, "is_maker_ask": False,
            "taker_fee": fee, "maker_fee": 0}


def told():
    """What the alert loop sends on its next pass."""
    sent.clear()
    asyncio.run(main.tell_fee_changes())
    return list(sent)


# a new database: the first fills only show what the accounts pay, there is nothing to compare them with
assert rh.taker_fee_override is None and core.taker_fee_override is None
main.on_own_trades(rh, {"10": [fill(1, 9000, 1, 0)]})
main.on_own_trades(core, {"10": [fill(2, 9000, 2, 0)]})
assert rh.taker_fee_override == 0 and core.taker_fee_override == 0 and told() == []

# the stream replays old fills after a reconnect, and an older fill must not count as news
main.on_own_trades(rh, {"10": [fill(1, 9000, 1, 0), fill(3, 60_000, 1, 150)]})
assert rh.taker_fee_override == 0 and told() == []

# RH starts taking 0.05%: the scanner prices with it at once and Telegram gets one message
main.on_own_trades(rh, {"10": [fill(4, 8000, 1, 500)]})
assert abs(rh.taker_fee_override - RHW) < 1e-12
msgs = told()
assert len(msgs) == 1, msgs
m = msgs[0]
assert "КОМІСІЯ · RH" in m and "почала брати 0.05%" in m and "Robinhood Wallet" in m, m
assert f"${2 * RHW * leg:,.2f} на кожне коло по ${leg:,.0f}" in m, m           # $5.00 on a $5,000 round trip
assert "<code>/fees rh 0</code>" in m, m
stops = 2 * RHW * 1e4 > c["max_cost_bps"]      # two RH fills per round trip: 10 bps against the entry limit
assert ("нових пар не відкриватиме" in m) == stops and ("нових пар буде менше" in m) != stops, m
assert told() == []                            # told once

main.on_own_trades(rh, {"10": [fill(5, 7000, 1, 500)]})   # the same rate again: no news
assert told() == []

# Core is told separately and without the Robinhood Wallet hint
main.on_own_trades(core, {"10": [fill(6, 7000, 2, 280)]})
msgs = told()
assert len(msgs) == 1 and "КОМІСІЯ · Core" in msgs[0] and "почала брати 0.028%" in msgs[0], msgs
assert "Robinhood" not in msgs[0] and "<code>/fees core 0</code>" in msgs[0], msgs
main.on_own_trades(core, {"10": [fill(7, 6500, 2, 0)]})
msgs = told()
assert len(msgs) == 1 and "КОМІСІЯ · Core" in msgs[0] and "більше не бере (було 0.028%)" in msgs[0], msgs

# /fees rh 0 sent too early: a manual rate is not news, the next real fill at 0.05% is
reply = asyncio.run(main.handle_command("/fees rh 0"))
assert "RH: 0%" in reply and rh.taker_fee_override == 0 and told() == [], reply
main.on_own_trades(rh, {"10": [fill(8, -5000, 1, 500)]})
msgs = told()
assert len(msgs) == 1 and "почала брати 0.05%" in msgs[0], msgs

# the fee is gone, and the bot restarts before the alert loop gets to it: the change waits in the database
main.on_own_trades(rh, {"10": [fill(9, -6000, 1, 0)]})
waiting = Journal(main.store, rh, core).fee_changes           # what a fresh start reads back
assert waiting == j.fee_changes and len(waiting) == 1 and waiting[0]["inst"] == "rh", waiting
assert abs(waiting[0]["old"] - RHW) < 1e-12 and waiting[0]["new"] == 0, waiting
msgs = told()
assert len(msgs) == 1 and "КОМІСІЯ · RH" in msgs[0] and "більше не бере (було 0.05%)" in msgs[0], msgs
assert Journal(main.store, rh, core).fee_changes == [] and told() == []

# the fills themselves are stored with the fee they paid
rows = main.store.db.execute("SELECT trade_id, ROUND(fee_usd, 4) FROM fills WHERE inst = 'rh' ORDER BY trade_id").fetchall()
assert rows == [(1, 0.0), (3, 0.75), (4, 2.5), (5, 2.5), (8, 2.5), (9, 0.0)], rows

# other rates: no guess about the cause, and a fee that leaves room under the entry limit only thins the entries
t = main.fee_text("rh", 0.0, 0.00015, False)
assert "почала брати 0.015%" in t and "Robinhood" not in t and "Перевір тариф рахунку" in t, t
assert "нових пар буде менше" in t and "не відкриватиме" not in t, t
t = main.fee_text("rh", RHW, 0.00015, False)
assert "тепер бере 0.015% з кожної угоди (було 0.05%)" in t, t
print("ok")
