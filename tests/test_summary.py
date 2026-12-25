"""/summary: period parsing and the text over a throwaway DB (no network)."""
import os
import tempfile
import time
from pathlib import Path

os.environ["DB_PATH"] = str(Path(tempfile.mkdtemp()) / "s.db")
from app import main  # noqa: E402

assert main.summary_period("") is None
assert main.summary_period("день") == "day" and main.summary_period("тиждень") == "week"
assert main.summary_period("все") == "all" and main.summary_period("week") == "week"
assert main.summary_period("абв") == "?"
assert "Формат" in main.summary_text("абв")
assert "Сьогодні:</b> об'єм $0.0k · витрати $0.00" in main.summary_text("день")

now_ms = int(time.time() * 1000)
main.store.db.executemany("""INSERT INTO cycles (sym, direction, opened, closed, volume_usd, pnl_usd, fees_usd,
    max_notional, entry_spread_bps, exit_spread_bps, fills) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                          [("NVDA", "short_rh", now_ms - 60_000, now_ms - 1000, 8000, 0.40, 0, 2000, 1, 1, 4),
                           ("AAPL", "short_rh", now_ms - 60_000, now_ms - 2000, 8000, -0.10, 0, 2000, 1, 1, 4),
                           ("TSLA", "long_rh", 1_000_000, 2_000_000, 4000, -1.00, 0, 1000, 1, 1, 4)])
main.store.db.commit()
main.journal.funding_fn = None
day = main.summary_text("день")
assert "Сьогодні:</b> об'єм $16.0k · в плюсі +$0.30" in day, day
assert "Весь час" not in day and "тиждень" not in day, day
allt = main.summary_text("все")
assert "Весь час:</b> об'єм $20.0k · витрати $0.70" in allt, allt
week = main.summary_text("тиждень")
assert "Цей тиждень" in week and "Минулий тиждень" in week and "дроп ще не прийшов" in week, week
both = main.summary_text("")
assert both.startswith("📊") and all(x in both for x in ("Сьогодні", "Цей тиждень", "Минулий тиждень", "Весь час")), both
print("ok")

# the 2-hourly push: slots on the Rome clock at even hours
import datetime as dt  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402
R = ZoneInfo("Europe/Rome")
t = dt.datetime(2026, 11, 20, 13, 59, 30, tzinfo=R).timestamp()
assert main.summary_slot(t, 2) == dt.datetime(2026, 11, 20, 12, 0, tzinfo=R).timestamp()
assert main.summary_slot(t + 31, 2) == dt.datetime(2026, 11, 20, 14, 0, tzinfo=R).timestamp()
assert main.summary_slot(dt.datetime(2026, 11, 20, 0, 5, tzinfo=R).timestamp(), 2) == dt.datetime(2026, 11, 20, 0, 0, tzinfo=R).timestamp()
print("ok slots")

# Telegram, trades only: a cycle made by hand gets one line; the bot's own cycles send their own line
line = main.manual_cycle_line({"sym": "AAPL", "pnl_usd": -0.12, "max_notional": 2000})
assert line == "🔻 Закрив AAPL $2,000 · результат <b>−$0.12</b> (вручну)", line
assert not main.bot_cycle("AAPL")                 # no auto trader in this test: nothing is the bot's
assert main.trading_only() is True                # config.json: trades and safety alerts only
print("ok telegram lines")

# points come from RH volume now (Lighter stopped live points on 25.12.2026)
from app.points import Points  # noqa: E402
main.points = Points(type("RH", (), {"account_index": 1})(), main.store, "0xabc")
main.store.db.execute("INSERT INTO fills (inst, trade_id, sym, ts, side, price, size, usd, fee_usd, taker) "
                      "VALUES ('rh', 1, 'X', ?, 'buy', 1, 1, 100000, 0, 1)", (int(time.time() * 1000) - 500,))
main.store.db.commit()
text = main.summary_text("")
assert "live" not in text and "поінти ≈ +3.6–5.0" in text and "дроп ≈ +3.6–5.0" in text, text

# the streak warning is sent once per points week
import asyncio  # noqa: E402
sent = []


async def fake_send(t, **kw):
    sent.append(t)
main.bot = type("Bot", (), {"send": staticmethod(fake_send)})()
main.points.streak_risk = lambda: {"ends": 123, "hours_left": 20.0, "volume_usd": 30_000, "need_usd": 50_000,
                                   "next_boost": 1.25, "next_boost_full": 1.40}
for _ in range(3):
    asyncio.run(main.tell_streak_risk())
assert len(sent) == 1 and "$30,000" in sent[0] and "×1.25 замість ×1.40" in sent[0], sent
main.points = None
print("ok points in the summary")
