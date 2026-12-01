"""
CLI: scan Binance vs Bybit vs Bitget spot order books for positive cross-exchange spreads.

Public endpoints work without API keys; keys are only needed for trading endpoints.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path

import sys

from arbitrage.app_config import load_json_config
from arbitrage.applog import action, redact
from arbitrage.exchanges import make_exchange_pro
from arbitrage.risk import RiskConfig
from arbitrage.scanner import common_spot_symbols
from arbitrage.service import (
    assess,
    credentials,
    enabled_exchanges as _enabled_exchanges,
    execute_plan,
    get_exchange,
    scan_spreads,
    simulate_plan,
    split_csv,
)


def _make_pro_exchange(name: str):
    return make_exchange_pro(name, credentials(name))


def cmd_scan(args: argparse.Namespace) -> None:
    cfg = getattr(args, "config_data", None) or {}
    cfg_scan = cfg.get("scan", {}) if isinstance(cfg, dict) else {}

    symbols_str = args.symbols if args.symbols else cfg_scan.get("symbols") or cfg_scan.get("pairs") or ""
    coins_str = args.coins if args.coins else cfg_scan.get("coins") or ""
    quote_str = args.quote.strip() if getattr(args, "quote", None) else ""
    if not quote_str:
        quote_str = cfg_scan.get("quote") or ""
    quotes_str = args.quotes if args.quotes else cfg_scan.get("quotes") or ""
    top = args.top if args.top is not None else cfg_scan.get("top", 20)

    enabled = _enabled_exchanges(cfg)
    if len(enabled) < 2:
        raise SystemExit("Enable at least 2 exchanges in config.exchanges to scan spreads.")

    rows = scan_spreads(
        enabled,
        symbols=split_csv(symbols_str),
        coins=split_csv(coins_str),
        quote=quote_str or None,
        quotes=split_csv(quotes_str),
        top=top,
    )
    if not rows:
        print("No positive net spreads found (or no overlapping symbols / fetch errors).")
        return
    w = max(len(r.symbol) for r in rows)
    print(
        f"{'symbol':<{w}}  {'buy@':<9} {'sell@':<9} "
        f"{'price_buy':>12} {'price_sell':>12} {'gross_bps':>10} {'net_bps':>10}"
    )
    for r in rows:
        print(
            f"{r.symbol:<{w}}  {r.buy_exchange:<9} {r.sell_exchange:<9} "
            f"{r.buy_price:12.8f} {r.sell_price:12.8f} "
            f"{r.gross_bps:10.2f} {r.est_net_bps:10.2f}"
        )


async def _watch_loop(symbols: list[str], pro_exchanges: dict[str, object]) -> None:
    # ccxt.pro uses watch_order_book per symbol per exchange
    async def run_one(sym: str) -> None:
        while True:
            try:
                names = list(pro_exchanges.keys())
                tasks = [pro_exchanges[n].watch_order_book(sym) for n in names]
                results = await asyncio.gather(*tasks, return_exceptions=True)

                books: dict[str, tuple[float, float]] = {}
                for name, res in zip(names, results):
                    if isinstance(res, Exception):
                        continue
                    if not res.get("asks") or not res.get("bids"):
                        continue
                    ask, bid = res["asks"][0][0], res["bids"][0][0]
                    books[name] = (ask, bid)

                if len(books) < 2:
                    continue

                best = 0.0
                for buy_name, (ask, _) in books.items():
                    for sell_name, (_, bid) in books.items():
                        if buy_name == sell_name:
                            continue
                        spread = (bid - ask) / ask * 10_000
                        best = max(best, spread)
                if best > 0:
                    print(f"{sym} best gross ~{best:.1f} bps (no fees in stream)")
            except Exception as e:
                print(f"{sym} watch error: {e}")
                await asyncio.sleep(1)

    await asyncio.gather(*(run_one(s) for s in symbols))


def cmd_watch(args: argparse.Namespace) -> None:
    cfg = getattr(args, "config_data", None) or {}
    cfg_watch = cfg.get("watch", {}) if isinstance(cfg, dict) else {}

    symbols_str = args.symbols if args.symbols else ""
    coins_str = args.coins if args.coins else (cfg_watch.get("coins") or "")
    quote_str = args.quote.strip() if getattr(args, "quote", None) else ""
    if not quote_str:
        quote_str = cfg_watch.get("quote") or ""
    quotes_str = args.quotes if args.quotes else (cfg_watch.get("quotes") or "")

    enabled = _enabled_exchanges(cfg)
    if len(enabled) < 2:
        raise SystemExit("Enable at least 2 exchanges in config.exchanges to watch spreads.")

    if symbols_str:
        syms = [s.strip() for s in symbols_str.split(",") if s.strip()]
        if not syms:
            raise SystemExit("Provide --symbols BTC/USDT,ETH/USDT")
    else:
        coins = [c.strip() for c in coins_str.split(",") if c.strip()]
        if not coins:
            raise SystemExit("Provide either --symbols or --coins (plus optional --quote/--quotes).")
        focus_quote = quote_str if quote_str else None
        focus_quotes = [q.strip() for q in quotes_str.split(",") if q.strip()]
        focus_quotes_set = {q.upper() for q in focus_quotes} if focus_quotes else None
        rest = [get_exchange(name) for name in enabled]
        coins_set = {c.upper() for c in coins}
        common = set(rest[0].markets)
        for i in range(1, len(rest)):
            common &= common_spot_symbols(rest[0], rest[i])

        syms = []
        for s in common:
            if "/" not in s:
                continue
            base, q = s.split("/", 1)
            if base.upper() not in coins_set:
                continue
            if focus_quotes_set is not None:
                if q.upper() not in focus_quotes_set:
                    continue
            elif focus_quote is not None and q.upper() != focus_quote.upper():
                continue
            syms.append(s)

        if not syms:
            raise SystemExit("No overlapping symbols match your filters on enabled exchanges.")

    pro_exchanges: dict[str, object] = {}
    for name in enabled:
        try:
            pro_exchanges[name] = _make_pro_exchange(name)
        except Exception as e:
            print(f"{name} watch disabled: {e}")
    if len(pro_exchanges) < 2:
        raise SystemExit("Need at least 2 enabled exchanges with ccxt.pro support for watch.")

    async def _run() -> None:
        try:
            await _watch_loop(syms, pro_exchanges)
        finally:
            for ex in pro_exchanges.values():  # close websockets cleanly (no "unclosed connector" warnings)
                try:
                    await ex.close()
                except Exception:
                    pass

    print(f"Watching {len(syms)} symbols on {', '.join(pro_exchanges)}. Press Ctrl+C to stop.")
    try:
        asyncio.run(_run())
    except KeyboardInterrupt:
        print("Stopped.")


def cmd_execute(args: argparse.Namespace) -> None:
    """
    Spot-only execution:
    - Scan for best cross-exchange spreads (REST).
    - Apply risk checks and balance-based sizing.
    - Place coordinated limit orders (buy on one exchange, sell on the other).
    """

    cfg = getattr(args, "config_data", None) or {}
    cfg_exec = cfg.get("execute", {}) if isinstance(cfg, dict) else {}

    mode = args.mode or cfg_exec.get("mode", "semi")
    dry_run = bool(args.dry_run) or bool(cfg_exec.get("dry_run", False))
    effective_yes = bool(args.yes) or bool(cfg_exec.get("yes", False))

    if mode == "auto" and not effective_yes and not dry_run:
        raise SystemExit("Automated mode requires --yes (unless --dry-run).")

    enabled = _enabled_exchanges(cfg)
    if len(enabled) < 2:
        raise SystemExit("Enable at least 2 exchanges in config.exchanges to execute.")

    symbols_str = args.symbols if args.symbols else cfg_exec.get("symbols") or cfg_exec.get("pairs") or ""
    coins_str = args.coins if args.coins else cfg_exec.get("coins") or ""
    quote_str = (args.quote or "").strip() or (cfg_exec.get("quote") or "")
    quotes_str = args.quotes if args.quotes else cfg_exec.get("quotes") or ""

    # Pull a wider set than needed, then let risk checks decide.
    top_quotes = args.top_quotes if args.top_quotes is not None else int(cfg_exec.get("top_quotes", 1) or 1)
    rows = scan_spreads(
        enabled,
        symbols=split_csv(symbols_str),
        coins=split_csv(coins_str),
        quote=quote_str or None,
        quotes=split_csv(quotes_str),
        top=max(top_quotes * 3, top_quotes),
    )
    if not rows:
        print("No positive net spreads found.")
        return

    risk_config = RiskConfig(
        min_net_bps=args.min_net_bps if args.min_net_bps is not None else float(cfg_exec.get("min_net_bps", 5.0)),
        max_net_bps=args.max_net_bps if args.max_net_bps is not None else float(cfg_exec.get("max_net_bps", 300.0)),
        max_notional=args.max_notional if args.max_notional is not None else float(cfg_exec.get("max_notional", 100.0)),
        price_offset_bps=args.price_offset_bps if args.price_offset_bps is not None else float(cfg_exec.get("price_offset_bps", 0.0)),
        maker_only=bool(args.maker_only) or bool(cfg_exec.get("maker_only", False)),
    )
    amount = args.amount if args.amount is not None else cfg_exec.get("amount")
    timeout_s = args.timeout_seconds if args.timeout_seconds is not None else float(cfg_exec.get("timeout_seconds", 10.0))
    poll_s = args.poll_interval_seconds if args.poll_interval_seconds is not None else float(cfg_exec.get("poll_interval_seconds", 0.5))

    for attempt, r in enumerate(rows):
        if attempt >= top_quotes:
            break
        try:
            plan = assess(r, risk_config, amount)
        except Exception as e:
            print(f"Risk assessment failed for {r.symbol} ({r.buy_exchange}->{r.sell_exchange}): {redact(str(e))}")
            continue

        if not plan.ok:
            print(f"Skip {plan.symbol} {plan.buy_exchange}->{plan.sell_exchange}: {plan.reason}")
            continue

        print(
            f"Plan {plan.symbol} {plan.buy_exchange}->{plan.sell_exchange}: "
            f"amt={plan.amount:.8f} notional={plan.notional:.4f} "
            f"buy@{plan.buy_price:.8g} sell@{plan.sell_price:.8g} "
            f"net_est={plan.est_net_bps:.2f} bps"
        )
        for w in plan.warnings:
            print(f"  warning: {w}")

        if dry_run:
            simulate_plan(plan)
            print("Dry run enabled: not placing orders.")
            break
        if mode == "semi":
            ans = input("Execute this? [y/N]: ").strip().lower()
            if ans != "y":
                print("Not executed.")
                continue
            # Prices may have moved while waiting for the answer: re-check before sending orders.
            plan = assess(r, risk_config, amount)
            if not plan.ok:
                print(f"Prices changed, no longer passes risk checks: {plan.reason}")
                continue

        try:
            outcome = execute_plan(plan, timeout_seconds=timeout_s, poll_interval_seconds=poll_s)
        except Exception as e:
            print(f"Execution refused or failed: {redact(str(e))}")
            break
        status = "Executed" if outcome.ok else "Execution not fully closed"
        print(f"{status}: {outcome.reason} (buy_status={outcome.buy_status}, sell_status={outcome.sell_status})")
        if outcome.ok or outcome.needs_attention:
            # Stop after success, and never keep trading while a position may be unhedged.
            break


def main() -> None:
    p = argparse.ArgumentParser(description="Binance/Bybit/Bitget arbitrage helpers")
    p.add_argument(
        "--config",
        type=str,
        default="",
        help="Path to JSON config file. If omitted, loads `config.json` then `config.example.json` if present.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("scan", help="One-shot REST scan of overlapping spot pairs")
    s.add_argument("--top", type=int, default=None, help="Max rows to print")
    s.add_argument(
        "--symbols",
        "--pairs",
        type=str,
        default="",
        help="Comma-separated ccxt symbols/pairs (e.g. BTC/USDT). Overrides --coins.",
    )
    s.add_argument(
        "--coins",
        type=str,
        default="",
        help="Comma-separated base coins to focus on (e.g. BTC,ETH). Used when --symbols is empty.",
    )
    s.add_argument(
        "--quote",
        type=str,
        default="",
        help="Quote currency for --coins filtering (e.g. USDT).",
    )
    s.add_argument(
        "--quotes",
        type=str,
        default="",
        help="Comma-separated quote currencies for --coins filtering (e.g. USDT,USDC). Overrides --quote.",
    )
    s.set_defaults(func=cmd_scan)

    w = sub.add_parser(
        "watch",
        help="WebSocket order-book watch (requires ccxt.pro; pip install ccxt[pro])",
    )
    w.add_argument(
        "--symbols",
        type=str,
        default="",
        help="Comma-separated symbols/pairs, e.g. BTC/USDT,ETH/USDT. Overrides --coins.",
    )
    w.add_argument(
        "--coins",
        type=str,
        default="",
        help="Comma-separated base coins to focus on (e.g. BTC,ETH). Used when --symbols is empty.",
    )
    w.add_argument(
        "--quote",
        type=str,
        default="",
        help="Quote currency for --coins filtering (e.g. USDT).",
    )
    w.add_argument(
        "--quotes",
        type=str,
        default="",
        help="Comma-separated quote currencies for --coins filtering (e.g. USDT,USDC). Overrides --quote.",
    )
    w.set_defaults(func=cmd_watch)

    e = sub.add_parser(
        "execute",
        help="Scan and execute spot arbitrage using risk checks (spot-only).",
    )
    e.add_argument("--mode", type=str, choices=["semi", "auto"], default=None)
    e.add_argument("--yes", action="store_true", help="Required for --mode auto.")
    e.add_argument("--top-quotes", type=int, default=None, help="Max quotes to attempt execution for.")
    e.add_argument("--amount", type=float, default=None, help="Optional fixed base amount to trade.")
    e.add_argument("--min-net-bps", type=float, default=None, help="Minimum estimated net edge (bps) to trade.")
    e.add_argument("--max-net-bps", type=float, default=None, help="Reject edges above this (likely bad data). 0 disables.")
    e.add_argument("--max-notional", type=float, default=None, help="Max notional in quote currency.")
    e.add_argument("--price-offset-bps", type=float, default=None, help="Adjust order prices by this many bps.")
    e.add_argument("--maker-only", action="store_true", help="Attempt post-only limit orders (exchange-dependent).")
    e.add_argument("--timeout-seconds", type=float, default=None, help="Wait time for both legs to fill.")
    e.add_argument("--poll-interval-seconds", type=float, default=None, help="Polling interval for order status.")
    e.add_argument("--dry-run", action="store_true", help="Compute risk plans and print what would happen without placing orders.")

    e.add_argument(
        "--symbols",
        "--pairs",
        type=str,
        default="",
        help="Comma-separated ccxt symbols/pairs (e.g. BTC/USDT). Overrides --coins.",
    )
    e.add_argument(
        "--coins",
        type=str,
        default="",
        help="Comma-separated base coins to focus on (e.g. BTC,ETH). Used when --symbols is empty.",
    )
    e.add_argument(
        "--quote",
        type=str,
        default="",
        help="Quote currency for --coins filtering (e.g. USDT).",
    )
    e.add_argument(
        "--quotes",
        type=str,
        default="",
        help="Comma-separated quote currencies for --coins filtering (e.g. USDT,USDC). Overrides --quote.",
    )
    e.set_defaults(func=cmd_execute)

    args = p.parse_args()
    config_data = {}
    try:
        if args.config:
            config_data = load_json_config(args.config)
        else:
            root = Path(__file__).resolve().parent
            for candidate in (root / "config.json", root / "config.example.json"):
                if candidate.exists():
                    config_data = load_json_config(str(candidate))
                    break
    except (FileNotFoundError, ValueError) as e:
        raise SystemExit(f"Config error: {e}")
    args.config_data = config_data

    # One logged action per CLI command (see logs/app.log); exchange calls inside are tagged with its id.
    try:
        with action(f"cli:{args.cmd}", source="cli"):
            args.func(args)
    except KeyboardInterrupt:
        sys.exit(130)
    except SystemExit:
        raise
    except Exception as e:  # show a clean one-line error (details are in logs/app.log)
        raise SystemExit(f"Error: {redact(f'{type(e).__name__}: {e}')}")


if __name__ == "__main__":
    main()
