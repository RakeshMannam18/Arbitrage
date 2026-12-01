from __future__ import annotations

import ccxt

from arbitrage.config import ExchangeCredentials

SUPPORTED = ("binance", "bybit", "bitget")


def _options(name: str) -> dict:
    opts: dict = {
        "defaultType": "spot",
        # Only load spot markets: faster start-up and no futures symbols mixed into scans.
        "fetchMarkets": {"types": ["spot"]},
    }
    if name == "binance":
        # Avoids "Timestamp for this request is outside of the recvWindow" when the PC clock drifts.
        opts["adjustForTimeDifference"] = True
        opts["recvWindow"] = 10_000
    if name == "bybit":
        opts["recvWindow"] = 10_000
    return opts


def _config(name: str, creds: ExchangeCredentials) -> dict:
    cfg = {
        "apiKey": creds.api_key or None,
        "secret": creds.api_secret or None,
        "enableRateLimit": True,
        "timeout": 15_000,  # ms; a hung request should fail, not freeze the app
        "options": _options(name),
    }
    if creds.password:
        cfg["password"] = creds.password
    return cfg


def _apply_sandbox(ex, name: str, creds: ExchangeCredentials):
    if creds.sandbox:
        try:
            ex.set_sandbox_mode(True)
        except ccxt.NotSupported as e:
            raise ValueError(f"{name} has no sandbox/testnet support in ccxt; set {name.upper()}_SANDBOX=false") from e
    return ex


def make_exchange(name: str, creds: ExchangeCredentials):
    """Synchronous (REST) client for a supported exchange."""
    if name not in SUPPORTED:
        raise ValueError(f"Unknown exchange: {name}")
    return _apply_sandbox(getattr(ccxt, name)(_config(name, creds)), name, creds)


def make_exchange_pro(name: str, creds: ExchangeCredentials):
    """Async WebSocket client (ccxt.pro) for a supported exchange."""
    import ccxt.pro as ccxtpro

    if name not in SUPPORTED:
        raise ValueError(f"Unknown exchange: {name}")
    return _apply_sandbox(getattr(ccxtpro, name)(_config(name, creds)), name, creds)


# Backwards-compatible helpers used by main.py
def make_binance(creds: ExchangeCredentials):
    return make_exchange("binance", creds)


def make_bybit(creds: ExchangeCredentials):
    return make_exchange("bybit", creds)


def make_bitget(creds: ExchangeCredentials):
    return make_exchange("bitget", creds)


def make_binance_pro(creds: ExchangeCredentials):
    return make_exchange_pro("binance", creds)


def make_bybit_pro(creds: ExchangeCredentials):
    return make_exchange_pro("bybit", creds)


def make_bitget_pro(creds: ExchangeCredentials):
    return make_exchange_pro("bitget", creds)
