"""Interactive: store the RH Read Only Token in .env.

    python -m tools.rh_token

The token only reads account data (points); it cannot trade or withdraw.
"""
import getpass
import os

import httpx

from tools.core_key import read_env, write_env

BASE = "https://api.rh.lighter.xyz/api/v1"


def main() -> None:
    env = read_env()
    l1 = env.get("L1_ADDRESS", "")
    r = httpx.get(f"{BASE}/accountsByL1Address", params={"l1_address": l1}, timeout=15)
    r.raise_for_status()
    idx = int(r.json()["sub_accounts"][0]["index"])
    print(f"Lighter RH, акаунт #{idx} ({l1})")
    token = getpass.getpass("Read Only Token з RH (не відображається): ").strip()
    if not token:
        raise SystemExit("Скасовано.")
    r = httpx.get(f"{BASE}/referral/points", params={"account_index": idx},
                  headers={"Authorization": token}, timeout=15)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if r.status_code != 200 or body.get("code") not in (None, 200):
        raise SystemExit(f"Lighter не прийняв токен: {body.get('message') or r.status_code}")
    write_env({"RH_READ_TOKEN": token})
    del token
    print("✅ Токен перевірено і збережено. Перезапустіть процес, щоб підхопити .env.")


if __name__ == "__main__":
    main()
