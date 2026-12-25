"""The account guard's levels in the live config (config.json) have to stay in order. Below acct_block_pct the
bot opens nothing new, below acct_close_pct it closes its own positions until acct_resume_pct. If the entry pause
sat at or under the forced close, the bot would buy right up to the line where it starts selling.
Entries alone stop at max_margin_pct of the balance, and that point has to stay above the forced close too.
Run: python -m tests.test_account_guard"""
import os
import tempfile

os.environ.setdefault("DB_PATH", os.path.join(tempfile.mkdtemp(), "t.db"))
from app.autotrader import cfg  # noqa: E402

c = cfg()
block, close, resume = c["acct_block_pct"], c["acct_close_pct"], c["acct_resume_pct"]
assert close < resume <= block, (close, resume, block)

# positions worth k balances, all one way: how far they are from liquidation (the same formula as the dashboard)
k = c["max_margin_pct"] / 100 * c["leverage"]
floor = (1 - c["mmf"] * k) / (k * (1 + c["mmf"])) * 100
assert floor > close, (round(floor, 2), close)          # 13.3% against 12% with 60% of the balance at 10x
print("ok")
