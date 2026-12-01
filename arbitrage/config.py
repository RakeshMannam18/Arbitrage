import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

# Always read the project's .env, no matter which folder the program is started from.
ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(ENV_PATH)


@dataclass(frozen=True)
class ExchangeCredentials:
    api_key: str
    api_secret: str
    sandbox: bool
    password: str = ""  # API passphrase (required by Bitget)


def _get_str(name: str) -> str:
    """Env value with surrounding spaces and quotes removed (common copy-paste mistakes)."""
    return (os.getenv(name) or "").strip().strip('"').strip("'").strip()


def _get_bool(name: str, default: bool = False) -> bool:
    v = os.getenv(name)
    if v is None or not v.strip():
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


def binance_creds() -> ExchangeCredentials:
    return ExchangeCredentials(
        api_key=_get_str("BINANCE_API_KEY"),
        api_secret=_get_str("BINANCE_API_SECRET"),
        sandbox=_get_bool("BINANCE_SANDBOX", False),
    )


def bybit_creds() -> ExchangeCredentials:
    return ExchangeCredentials(
        api_key=_get_str("BYBIT_API_KEY"),
        api_secret=_get_str("BYBIT_API_SECRET"),
        sandbox=_get_bool("BYBIT_SANDBOX", False),
    )


def bitget_creds() -> ExchangeCredentials:
    return ExchangeCredentials(
        api_key=_get_str("BITGET_API_KEY"),
        api_secret=_get_str("BITGET_API_SECRET"),
        sandbox=_get_bool("BITGET_SANDBOX", False),
        password=_get_str("BITGET_API_PASSPHRASE"),
    )
