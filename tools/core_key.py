"""Interactive: put a Lighter Core API key into .env.

    python -m tools.core_key

Either paste an existing API key, or create a new one: the wallet private key is asked
once, used in memory to sign the key registration, and never written anywhere.
"""
import asyncio
import getpass
import os
import time
from pathlib import Path

import httpx
import lighter

ROOT = Path(__file__).resolve().parent.parent
ENV = ROOT / ".env"
BASE = "https://mainnet.zklighter.elliot.ai"
DEFAULT_INDEX = 10


def read_env() -> dict:
    out = {}
    for line in ENV.read_text(encoding="utf-8").splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def write_env(updates: dict) -> None:
    lines = [l for l in ENV.read_text(encoding="utf-8").splitlines()
             if l.split("=", 1)[0].strip() not in updates]
    lines += [f"{k}={v}" for k, v in updates.items()]
    tmp = ENV.with_suffix(".tmp")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(ENV)


def core_account_index(l1: str) -> int:
    r = httpx.get(f"{BASE}/api/v1/accountsByL1Address", params={"l1_address": l1}, timeout=15)
    r.raise_for_status()
    subs = r.json()["sub_accounts"]
    main = [s for s in subs if s.get("account_type") == 0] or subs
    return int(main[0]["index"])


async def verify(account_index: int, key_index: int, priv: str) -> str | None:
    client = lighter.SignerClient(url=BASE, account_index=account_index, api_private_keys={key_index: priv})
    try:
        return client.check_client()
    finally:
        await client.close()


async def create(account_index: int, key_index: int) -> str:
    priv, pub, err = lighter.create_api_key()
    if err:
        raise SystemExit(f"Не вдалося згенерувати ключ: {err}")
    eth = getpass.getpass("Приватний ключ гаманця 0x… (не відображається, ніде не зберігається): ").strip()
    client = lighter.SignerClient(url=BASE, account_index=account_index, api_private_keys={key_index: priv})
    try:
        _, err = await client.change_api_key(eth_private_key=eth, new_pubkey=pub, api_key_index=key_index)
    finally:
        del eth
    if err:
        await client.close()
        raise SystemExit(f"Lighter відхилив реєстрацію ключа: {err}")
    print("Ключ зареєстровано, чекаю підтвердження…")
    for _ in range(12):
        time.sleep(5)
        if client.check_client() is None:
            await client.close()
            return priv
    await client.close()
    raise SystemExit("Ключ не з'явився на Lighter за хвилину — спробуйте ще раз пізніше.")


async def main() -> None:
    env = read_env()
    l1 = env.get("L1_ADDRESS", "")
    account_index = core_account_index(l1)
    print(f"Lighter Core, акаунт #{account_index} ({l1})\n")
    print("1 — у мене вже є API-ключ (індекс + приватний ключ API)")
    print("2 — створити новий ключ (знадобиться приватний ключ гаманця один раз)")
    choice = input("Ваш вибір [1/2]: ").strip()
    if choice == "1":
        key_index = int(input("Індекс API-ключа: ").strip())
        priv = getpass.getpass("Приватний ключ API (не відображається): ").strip().removeprefix("0x")
    elif choice == "2":
        raw = input(f"Індекс для нового ключа [{DEFAULT_INDEX}] (не беріть той, що вже використовується): ").strip()
        key_index = int(raw or DEFAULT_INDEX)
        priv = await create(account_index, key_index)
    else:
        raise SystemExit("Скасовано.")
    err = await verify(account_index, key_index, priv)
    if err:
        raise SystemExit(f"Ключ не пройшов перевірку на Lighter: {err}")
    write_env({"CORE_API_KEY_INDEX": str(key_index), "CORE_API_KEY_PRIVATE": priv})
    del priv
    print("✅ Ключ перевірено і збережено. Перезапустіть процес, щоб підхопити .env.")


if __name__ == "__main__":
    asyncio.run(main())
