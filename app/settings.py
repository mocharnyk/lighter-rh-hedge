"""Runtime settings: secrets from the environment, tunables from config.json."""
import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

INSTANCES = {
    "rh": {
        "label": "RH",
        "rest": "https://api.rh.lighter.xyz/api/v1",
        "ws": "wss://api.rh.lighter.xyz/stream",
        "trade_url": "https://robinhoodchain.lighter.xyz/trade/",
    },
    "core": {
        "label": "Core",
        "rest": "https://mainnet.zklighter.elliot.ai/api/v1",
        "ws": "wss://mainnet.zklighter.elliot.ai/stream",
        "trade_url": "https://app.lighter.xyz/trade/",
    },
}


def _load_env_file() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_env_file()

L1_ADDRESS = os.environ.get("L1_ADDRESS", "")
ACCOUNT_INDEX = {
    "rh": int(os.environ["RH_ACCOUNT_INDEX"]) if os.environ.get("RH_ACCOUNT_INDEX") else None,
    "core": int(os.environ["CORE_ACCOUNT_INDEX"]) if os.environ.get("CORE_ACCOUNT_INDEX") else None,
}
CORE_API_KEY = os.environ.get("CORE_API_KEY_PRIVATE", "")
CORE_API_KEY_INDEX = int(os.environ["CORE_API_KEY_INDEX"]) if os.environ.get("CORE_API_KEY_INDEX") else None
RH_READ_TOKEN = os.environ.get("RH_READ_TOKEN", "")
# trade-only API key on the RH account, for the auto trader's live mode (never the wallet key)
RH_API_KEY = os.environ.get("RH_API_KEY_PRIVATE", "")
RH_API_KEY_INDEX = int(os.environ["RH_API_KEY_INDEX"]) if os.environ.get("RH_API_KEY_INDEX") else None
TG_TOKEN = os.environ.get("TG_TOKEN", "")
TG_CHAT_ID = os.environ.get("TG_CHAT_ID", "")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8810"))
DB_PATH = Path(os.environ.get("DB_PATH", str(ROOT / "data" / "lighter.db")))
PUBLIC_URL = os.environ.get("PUBLIC_URL", "http://127.0.0.1:8810")

_cfg = ROOT / "config.json"
if not _cfg.exists():
    _cfg = ROOT / "config.example.json"
CONFIG = json.loads(_cfg.read_text(encoding="utf-8"))

_CLASS_OF = {sym: cls for cls, syms in CONFIG["classes"].items() for sym in syms}

CLASS_LABEL = {
    "crypto": "крипта",
    "commodity": "сировина",
    "etf": "ETF",
    "stock": "акція",
    "preipo": "pre-IPO",
    "unknown": "?",
}
DIR_LABEL = {"short_rh": "шорт RH / лонг Core", "long_rh": "лонг RH / шорт Core"}


def asset_class(sym: str) -> str:
    return _CLASS_OF.get(sym, "unknown")


def boost_direction(sym: str):
    return CONFIG["boost_direction"].get(asset_class(sym))
