"""
Shared helpers used by both the CLI (main.py) and the web UI (ui.py).

Keeping the scan logic here means the CLI and the UI always produce the same results.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from dotenv import load_dotenv

from arbitrage.app_config import load_json_config, save_json_config
from arbitrage.applog import action, instrument_exchange
from arbitrage.config import ExchangeCredentials, binance_creds, bitget_creds, bybit_creds
from arbitrage.exchanges import make_exchange
from arbitrage.execution import ExecutionOutcome, execute_spot_arbitrage
from arbitrage.risk import RiskAssessment, RiskConfig, assess_spot_arbitrage
from arbitrage.scanner import SpreadQuote, scan_cross_spread

ALL_EXCHANGES = ["binance", "bybit", "bitget"]
PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.json"
TRADE_LOG_PATH = PROJECT_ROOT / "logs" / "trades.jsonl"

_CREDS = {"binance": binance_creds, "bybit": bybit_creds, "bitget": bitget_creds}

# Exchange clients are reused (markets load once) and refreshed periodically for new listings/delistings.
MARKETS_MAX_AGE_SECONDS = 30 * 60
_EXCHANGE_CACHE: dict[str, tuple[object, float]] = {}
_CACHE_LOCK = threading.Lock()

# Only one live execution at a time, across all browser sessions and threads.
_EXECUTION_LOCK = threading.Lock()

_ENV_KEYS = (
    "BINANCE_API_KEY", "BINANCE_API_SECRET", "BINANCE_SANDBOX",
    "BYBIT_API_KEY", "BYBIT_API_SECRET", "BYBIT_SANDBOX",
    "BITGET_API_KEY", "BITGET_API_SECRET", "BITGET_API_PASSPHRASE", "BITGET_SANDBOX",
    "TRADING_DISABLED", "DASHBOARD_PASSWORD",
)


def trading_disabled() -> bool:
    """Kill switch: TRADING_DISABLED=true in .env blocks all live orders (dry runs still work)."""
    return (os.getenv("TRADING_DISABLED") or "").strip().lower() in ("1", "true", "yes", "on")


def enabled_exchanges(cfg: dict) -> list[str]:
    ex_cfg = cfg.get("exchanges", {}) if isinstance(cfg, dict) else {}
    if not isinstance(ex_cfg, dict) or not ex_cfg:
        return list(ALL_EXCHANGES)
    enabled = [k for k, v in ex_cfg.items() if bool(v)]
    # Stable order
    return [x for x in ALL_EXCHANGES if x in enabled]


def make_rest_exchange(name: str):
    """REST client for an exchange; every HTTP request it makes is logged to logs/requests.jsonl."""
    if name not in _CREDS:
        raise ValueError(f"Unknown exchange: {name}")
    return instrument_exchange(make_exchange(name, _CREDS[name]()), name)


def split_csv(value: str | None) -> list[str] | None:
    """'BTC, ETH' -> ['BTC', 'ETH']; empty -> None."""
    if not value:
        return None
    items = [x.strip() for x in value.split(",") if x.strip()]
    return items or None


def load_default_config() -> tuple[dict, Path | None]:
    """Load config.json, falling back to config.example.json. Returns (data, path). Raises ValueError if invalid."""
    for candidate in (DEFAULT_CONFIG_PATH, PROJECT_ROOT / "config.example.json"):
        if candidate.exists():
            return load_json_config(str(candidate)), candidate
    return {}, None


def save_config(cfg: dict, path: Path = DEFAULT_CONFIG_PATH) -> Path:
    """Atomic write: a crash mid-save can't leave a half-written config.json."""
    return save_json_config(cfg, path)


def _scan_spreads(
    exchanges: list[str],
    symbols: list[str] | None = None,
    coins: list[str] | None = None,
    quote: str | None = None,
    quotes: list[str] | None = None,
    top: int = 20,
    on_progress: Callable[[str, str], None] | None = None,
) -> list[SpreadQuote]:
    """
    Scan every pair of the given exchanges and return the best `top` spreads,
    sorted by estimated net bps (highest first).

    `on_progress(a, b)` is called before each exchange pair is scanned.
    """
    if len(exchanges) < 2:
        raise ValueError("Enable at least 2 exchanges to scan spreads.")

    rest = {name: get_exchange(name) for name in exchanges}
    top_each = max(top * 3, 50)
    rows: list[SpreadQuote] = []
    for i in range(len(exchanges)):
        for j in range(i + 1, len(exchanges)):
            a, b = exchanges[i], exchanges[j]
            if on_progress:
                on_progress(a, b)
            rows.extend(
                scan_cross_spread(
                    rest[a],
                    rest[b],
                    a,
                    b,
                    symbols=symbols,
                    coins=coins,
                    quote=quote,
                    quotes=quotes,
                    top_n=top_each,
                )
            )
    rows.sort(key=lambda r: r.est_net_bps, reverse=True)
    return rows[:top]


# ---------------------------------------------------------------------------
# Credentials / exchange clients
# ---------------------------------------------------------------------------


def credentials(name: str) -> ExchangeCredentials:
    return _CREDS[name]()


def key_status(name: str) -> dict:
    """What is configured for an exchange. Never returns the secrets themselves."""
    c = credentials(name)
    return {
        "exchange": name,
        "has_key": bool(c.api_key and c.api_secret),
        "needs_passphrase": name == "bitget",
        "has_passphrase": bool(c.password),
        "sandbox": c.sandbox,
        "key_hint": f"…{c.api_key[-4:]}" if len(c.api_key) >= 8 else "",
    }


def get_exchange(name: str):
    """Cached REST client (works without keys for public data). Markets are refreshed every 30 min."""
    with _CACHE_LOCK:
        cached = _EXCHANGE_CACHE.get(name)
        if cached is None:
            cached = (make_rest_exchange(name), 0.0)
            _EXCHANGE_CACHE[name] = cached
    ex, loaded_at = cached
    if time.time() - loaded_at > MARKETS_MAX_AGE_SECONDS:
        ex.load_markets(reload=loaded_at > 0)
        with _CACHE_LOCK:
            _EXCHANGE_CACHE[name] = (ex, time.time())
    return ex


def reload_credentials() -> None:
    """Re-read .env (including keys that were removed) and drop cached clients."""
    for key in _ENV_KEYS:
        os.environ.pop(key, None)
    load_dotenv(PROJECT_ROOT / ".env", override=True)
    with _CACHE_LOCK:
        _EXCHANGE_CACHE.clear()


# ---------------------------------------------------------------------------
# Account details
# ---------------------------------------------------------------------------


def _fetch_account(name: str, value_in: str = "USDT") -> dict:
    """
    Balances (non-zero only) with an approximate value in `value_in`, plus open orders.
    Requires API keys with read permission.
    """
    ex = get_exchange(name)
    ex.load_markets()
    bal = ex.fetch_balance()

    totals = bal.get("total") or {}
    free = bal.get("free") or {}
    used = bal.get("used") or {}
    assets = [a for a, t in totals.items() if t]

    # Best-effort valuation through <ASSET>/<value_in> tickers.
    pairs = [f"{a}/{value_in}" for a in assets if a != value_in and f"{a}/{value_in}" in ex.markets]
    prices: dict[str, float] = {value_in: 1.0}
    if pairs:
        try:
            tickers = ex.fetch_tickers(pairs)
            for sym, t in tickers.items():
                px = t.get("last") or t.get("bid")
                if px:
                    prices[sym.split("/")[0]] = float(px)
        except Exception:
            pass

    balances = []
    for a in sorted(assets):
        total = float(totals.get(a) or 0)
        px = prices.get(a)
        balances.append(
            {
                "asset": a,
                "free": float(free.get(a) or 0),
                "in_orders": float(used.get(a) or 0),
                "total": total,
                f"value_{value_in}": round(total * px, 2) if px is not None else None,
            }
        )
    balances.sort(key=lambda r: r[f"value_{value_in}"] or 0, reverse=True)

    open_orders: list[dict] = []
    orders_error = ""
    try:
        # Binance warns (raises) when fetching open orders without a symbol; we accept the rate-limit cost.
        ex.options["warnOnFetchOpenOrdersWithoutSymbol"] = False
        for o in ex.fetch_open_orders():
            open_orders.append(
                {
                    "time": o.get("datetime"),
                    "symbol": o.get("symbol"),
                    "side": o.get("side"),
                    "type": o.get("type"),
                    "price": o.get("price"),
                    "amount": o.get("amount"),
                    "filled": o.get("filled"),
                    "status": o.get("status"),
                    "id": o.get("id"),
                }
            )
    except Exception as e:
        orders_error = str(e)

    fee = None
    try:
        from arbitrage.scanner import estimate_taker_fee_bps

        fee = estimate_taker_fee_bps(ex)
    except Exception:
        pass

    return {
        "exchange": name,
        "balances": balances,
        "total_value": round(sum(b[f"value_{value_in}"] or 0 for b in balances), 2),
        "value_in": value_in,
        "unpriced_assets": [b["asset"] for b in balances if b[f"value_{value_in}"] is None],
        "open_orders": open_orders,
        "orders_error": orders_error,
        "taker_fee_bps": fee,
    }


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _assess(
    quote: SpreadQuote,
    risk_config: RiskConfig,
    amount_override: float | None = None,
) -> RiskAssessment:
    """Re-check a scanned spread against live order books and balances, and size it."""
    return assess_spot_arbitrage(
        ex_buy=get_exchange(quote.buy_exchange),
        ex_sell=get_exchange(quote.sell_exchange),
        symbol=quote.symbol,
        buy_exchange=quote.buy_exchange,
        sell_exchange=quote.sell_exchange,
        config=risk_config,
        amount_override=amount_override,
    )


def _execute_plan(
    plan: RiskAssessment,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.5,
) -> ExecutionOutcome:
    """Place REAL orders for an approved plan, then record the result in logs/trades.jsonl."""
    if trading_disabled():
        raise RuntimeError("Live trading is disabled (TRADING_DISABLED=true in .env).")
    if not plan.ok:
        raise ValueError(f"Plan is not approved: {plan.reason}")
    if not _EXECUTION_LOCK.acquire(blocking=False):
        raise RuntimeError("Another trade is being executed right now. Wait for it to finish.")
    try:
        record_trade_event("execute_start", plan_to_dict(plan))
        try:
            outcome = execute_spot_arbitrage(
                ex_buy=get_exchange(plan.buy_exchange),
                ex_sell=get_exchange(plan.sell_exchange),
                plan=plan,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
            )
        except Exception as e:
            record_trade_event("execute_error", {**plan_to_dict(plan), "error": f"{type(e).__name__}: {e}"})
            raise
        record_trade_event("execute_result", {**plan_to_dict(plan), **asdict(outcome)})
        return outcome
    finally:
        _EXECUTION_LOCK.release()


def plan_to_dict(plan: RiskAssessment) -> dict:
    return asdict(plan)


def record_trade_event(event: str, data: dict) -> None:
    TRADE_LOG_PATH.parent.mkdir(exist_ok=True)
    entry = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **data}
    with TRADE_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, default=str) + "\n")


def read_trade_log(limit: int = 200) -> list[dict]:
    if not TRADE_LOG_PATH.exists():
        return []
    lines = TRADE_LOG_PATH.read_text(encoding="utf-8").splitlines()[-limit:]
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# ---------------------------------------------------------------------------
# Logged entry points (used by the UI and CLI). Each call = one line pair in logs/app.log.
# ---------------------------------------------------------------------------


def scan_spreads(
    exchanges: list[str],
    symbols: list[str] | None = None,
    coins: list[str] | None = None,
    quote: str | None = None,
    quotes: list[str] | None = None,
    top: int = 20,
    on_progress: Callable[[str, str], None] | None = None,
) -> list[SpreadQuote]:
    with action("scan", exchanges=exchanges, symbols=symbols, coins=coins, quote=quote, quotes=quotes, top=top) as a:
        rows = _scan_spreads(exchanges, symbols, coins, quote, quotes, top, on_progress)
        best = f", best {rows[0].symbol} {rows[0].est_net_bps:.1f} bps" if rows else ""
        a["result"] = f"{len(rows)} spreads{best}"
        return rows


def fetch_account(name: str, value_in: str = "USDT") -> dict:
    with action("account", exchange=name) as a:
        acc = _fetch_account(name, value_in)
        a["result"] = (
            f"{len(acc['balances'])} assets, ~{acc['total_value']:,.2f} {value_in}, "
            f"{len(acc['open_orders'])} open orders"
        )
        return acc


def assess(quote: SpreadQuote, risk_config: RiskConfig, amount_override: float | None = None) -> RiskAssessment:
    with action(
        "risk",
        symbol=quote.symbol,
        buy=quote.buy_exchange,
        sell=quote.sell_exchange,
        min_net_bps=risk_config.min_net_bps,
        max_notional=risk_config.max_notional,
        amount=amount_override,
    ) as a:
        plan = _assess(quote, risk_config, amount_override)
        a["result"] = (
            f"PASS amount={plan.amount:.8g} notional={plan.notional:.2f} net={plan.est_net_bps:.1f} bps"
            if plan.ok
            else f"SKIP {plan.reason}"
        )
        return plan


def simulate_plan(plan: RiskAssessment) -> None:
    """Dry run: log the plan, send nothing."""
    with action("dry_run", symbol=plan.symbol, buy=plan.buy_exchange, sell=plan.sell_exchange) as a:
        record_trade_event("dry_run", plan_to_dict(plan))
        a["result"] = f"amount={plan.amount:.8g} notional={plan.notional:.2f} (no orders sent)"


def execute_plan(
    plan: RiskAssessment,
    timeout_seconds: float = 10.0,
    poll_interval_seconds: float = 0.5,
) -> ExecutionOutcome:
    with action(
        "execute",
        symbol=plan.symbol,
        buy=plan.buy_exchange,
        sell=plan.sell_exchange,
        amount=plan.amount,
        buy_price=plan.buy_price,
        sell_price=plan.sell_price,
    ) as a:
        out = _execute_plan(plan, timeout_seconds, poll_interval_seconds)
        a["result"] = ("NEEDS ATTENTION " if out.needs_attention else "") + (
            f"{'FILLED' if out.ok else 'NOT CLOSED'} {out.reason} | "
            f"buy {out.buy_order_id} {out.buy_status} filled={out.buy_filled} | "
            f"sell {out.sell_order_id} {out.sell_status} filled={out.sell_filled}"
        )
        return out


# ---------------------------------------------------------------------------
# API key management (used by the dashboard's Accounts tab)
# ---------------------------------------------------------------------------

ENV_PATH = PROJECT_ROOT / ".env"


def _env_names(name: str) -> dict[str, str]:
    if name not in _CREDS:
        raise ValueError(f"Unknown exchange: {name}")
    p = name.upper()
    names = {"key": f"{p}_API_KEY", "secret": f"{p}_API_SECRET", "sandbox": f"{p}_SANDBOX"}
    if name == "bitget":
        names["passphrase"] = "BITGET_API_PASSPHRASE"
    return names


def save_exchange_keys(
    name: str,
    api_key: str = "",
    api_secret: str = "",
    passphrase: str = "",
    sandbox: bool | None = None,
) -> None:
    """
    Store credentials for one exchange in .env and reload them.
    Blank values keep what is already saved (so you can toggle sandbox without retyping keys).
    Values are never logged.
    """
    from arbitrage.envfile import update_env

    names = _env_names(name)
    updates: dict[str, str | None] = {}
    for field_name, value in (("key", api_key), ("secret", api_secret), ("passphrase", passphrase)):
        value = (value or "").strip()
        if value and field_name in names:
            if any(c.isspace() for c in value):
                raise ValueError(f"The {field_name} contains spaces; check that it was copied correctly.")
            updates[names[field_name]] = value
    if sandbox is not None:
        updates[names["sandbox"]] = "true" if sandbox else "false"
    if not updates:
        return
    with action("save_keys", exchange=name, fields=sorted(k.split("_")[-1].lower() for k in updates)):
        update_env(ENV_PATH, updates)
        reload_credentials()


def remove_exchange_keys(name: str) -> None:
    """Delete one exchange's credentials from .env (sandbox setting is kept)."""
    from arbitrage.envfile import update_env

    names = _env_names(name)
    with action("remove_keys", exchange=name):
        update_env(ENV_PATH, {v: None for k, v in names.items() if k != "sandbox"})
        reload_credentials()


def _exchange_message(e: Exception) -> str:
    """The exchange's own error text (e.g. 'API key is invalid') instead of the raw JSON payload."""
    import re

    from arbitrage.applog import redact

    text = redact(str(e))
    m = re.search(r'"(?:retMsg|msg|message)"\s*:\s*"([^"]+)"', text)
    return (m.group(1) if m else text)[:160].rstrip(".")


def verify_exchange_keys(name: str) -> tuple[bool, str]:
    """
    Prove the saved keys work with a read-only balance request.
    Returns (ok, human-readable message). Never raises for exchange errors.
    """
    import ccxt

    from arbitrage.applog import redact
    from arbitrage.marketutil import retry

    with action("verify_keys", exchange=name) as a:
        try:
            # Some exchanges (e.g. Bybit) already call private endpoints while loading markets once keys are set.
            ex = get_exchange(name)
            bal = retry(ex.fetch_balance)
        except ccxt.AuthenticationError as e:
            a["result"] = "rejected"
            return False, (
                f"Rejected by {name}: {_exchange_message(e)}. "
                "Check the key, secret and passphrase, and that your IP address is allowed."
            )
        except ccxt.PermissionDenied as e:
            a["result"] = "no permission"
            return False, f"The key works but lacks read permission: {_exchange_message(e)}."
        except ccxt.NetworkError as e:
            a["result"] = "network error"
            return False, f"Could not reach {name}: {type(e).__name__}. Check your internet connection."
        except Exception as e:
            a["result"] = "error"
            return False, redact(f"{type(e).__name__}: {e}")[:300]

        assets = [k for k, v in (bal.get("total") or {}).items() if v]
        msg = f"Connected. {len(assets)} asset{'s' if len(assets) != 1 else ''} with a balance."

        # Binance can tell us whether withdrawals are enabled on this key: warn loudly if so.
        if name == "binance":
            try:
                r = ex.sapi_get_account_apirestrictions()
                if str(r.get("enableWithdrawals")).lower() == "true":
                    msg += " WARNING: this key can WITHDRAW funds. Create a key without withdrawal permission."
                    a["result"] = "ok, withdrawals enabled"
                    return True, msg
            except Exception:
                pass
        a["result"] = "ok"
        return True, msg
