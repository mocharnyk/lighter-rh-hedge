"""How long an order takes to leave: the SDK signs it (and waits for its nonce lock), then sends it over
REST. The signer's send_tx is wrapped so the two parts can be told apart in the logs."""
import time


def instrument(signer) -> None:
    """Record the duration of every send_tx on the signer (signer.last_send_ms)."""
    orig = signer.send_tx

    async def send_tx(*args, **kwargs):
        t = time.perf_counter()
        try:
            return await orig(*args, **kwargs)
        finally:
            signer.last_send_ms = (time.perf_counter() - t) * 1000

    signer.last_send_ms = None
    signer.send_tx = send_tx


class OrderClock:
    """Wrap one create_order call: `with OrderClock(signer) as c: ...`, then str(c)."""

    def __init__(self, signer):
        self.signer = signer

    def __enter__(self):
        if self.signer is not None and hasattr(self.signer, "last_send_ms"):
            self.signer.last_send_ms = None
        self.t = time.perf_counter()
        return self

    def __exit__(self, *_):
        self.total_ms = (time.perf_counter() - self.t) * 1000
        self.send_ms = getattr(self.signer, "last_send_ms", None)
        return False

    def __str__(self):
        if self.send_ms is None:
            return f"order {self.total_ms:.0f} ms"
        return f"order {self.total_ms:.0f} ms (sign+wait {self.total_ms - self.send_ms:.0f} · send {self.send_ms:.0f})"


async def warm_nonces(signer) -> None:
    """Fetch the SDK's nonces now: otherwise the first order after every restart waits a REST round trip
    for it (seen: 400-830 ms 'sign+wait' on the first RH and Core orders after a deploy)."""
    nm = getattr(signer, "nonce_manager", None)
    if nm is None:
        return
    for key in list(getattr(nm, "api_keys_list", None) or []):
        try:
            await nm._ensure_nonce(key)
        except Exception:
            pass
