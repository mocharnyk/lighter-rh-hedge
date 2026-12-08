"""Keep the same leverage (CONFIG["leverage"], cross margin) on every market we trade, on both accounts.

RH opens a market at 2x by default (initial margin 50%), so a few hedged legs used up the whole RH margin
while Core sat at 15x. This loop sets each wanted market to the configured leverage (or the market's own
maximum if lower) through the account's API key. It only touches the leverage setting, never positions."""
import asyncio
import logging

log = logging.getLogger("leverage")


def wanted_imf(lev: float, min_imf: int | None) -> int:
    """Initial margin fraction in 1/10000 for `lev`, not below the market's minimum (its max leverage)."""
    imf = int(10_000 / lev)
    return max(imf, min_imf or 0)


def current_imf(inst, market_id: int) -> int | None:
    """The account's imf for a market (None if the account never touched it: the market default applies)."""
    for p in (inst.account or {}).get("positions") or []:
        if int(p.get("market_id", -1)) == market_id and p.get("initial_margin_fraction") is not None:
            return round(float(p["initial_margin_fraction"]) * 100)
    return None


class Leverage:
    def __init__(self, cfg_fn, symbols_fn, accounts, bot=None):
        """accounts: [(inst, signer_fn)] — signer_fn() returns the account's lighter.SignerClient or None."""
        self.cfg_fn, self.symbols_fn, self.accounts, self.bot = cfg_fn, symbols_fn, accounts, bot
        self.details: dict[tuple[str, int], dict] = {}   # (label, market_id) -> margin fractions
        self.failed: dict[tuple[str, str], str] = {}
        self.gap = 3.0

    async def _details(self, inst, market_id: int) -> dict:
        key = (inst.label, market_id)
        if key not in self.details:
            r = await inst.http.get("/orderBookDetails", params={"market_id": market_id})
            r.raise_for_status()
            self.details[key] = (r.json().get("order_book_details") or [{}])[0]
        return self.details[key]

    async def ensure(self) -> list[str]:
        lev = float(self.cfg_fn().get("leverage") or 0)
        if lev <= 0:
            return []
        done = []
        for inst, signer_fn in self.accounts:
            signer = signer_fn()
            if signer is None or inst.account is None:
                continue
            for sym in sorted(self.symbols_fn()):
                m = inst.markets.get(sym)
                if not m:
                    continue
                mid = int(m["market_id"])
                try:
                    d = await self._details(inst, mid)
                    want = wanted_imf(lev, d.get("min_initial_margin_fraction"))
                    have = current_imf(inst, mid)
                    if have is None:
                        have = d.get("default_initial_margin_fraction")
                    if have == want:
                        continue
                    _tx, _resp, err = await signer.update_leverage(mid, signer.CROSS_MARGIN_MODE, 10_000 / want)
                    if err:
                        raise RuntimeError(err)
                    # reflect it at once; the next account poll brings the exchange's own value
                    for p in (inst.account or {}).get("positions") or []:
                        if int(p.get("market_id", -1)) == mid:
                            p["initial_margin_fraction"] = f"{want / 100:.2f}"
                    done.append(f"{inst.label} {sym} {10_000 / want:g}x")
                    self.failed.pop((inst.label, sym), None)
                    await asyncio.sleep(self.gap)   # the exchange rate-limits txs; orders come first
                except Exception as e:
                    msg = str(e).splitlines()[0][:120]
                    if self.failed.get((inst.label, sym)) != msg:
                        log.warning("%s %s leverage: %s", inst.label, sym, msg)
                    self.failed[(inst.label, sym)] = msg
                    if "429" in msg:   # rate limited: stop this pass, retry on the next one
                        break
        if done:
            log.info("leverage set: %s", ", ".join(done))
        return done

    async def run(self) -> None:
        await asyncio.sleep(60)   # signers and account data first
        while True:
            try:
                await self.ensure()
            except Exception:
                log.exception("leverage")
            await asyncio.sleep(600)
