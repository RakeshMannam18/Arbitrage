"""
Logging and trade recording utilities for the arbitrage bot.

- Console: rich colored output with log levels
- File:    rotating plain-text log  (logs/arbitrage.log)
- Trades:  append-only JSON Lines   (logs/trades.jsonl)
"""

from __future__ import annotations

import json
import logging
import logging.handlers
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from rich import box

# ── paths ──────────────────────────────────────────────────────────────────
LOG_DIR = Path("logs")
LOG_DIR.mkdir(exist_ok=True)

LOG_FILE   = LOG_DIR / "arbitrage.log"
TRADE_FILE = LOG_DIR / "trades.jsonl"

# ── console (shared rich instance) ─────────────────────────────────────────
console = Console(highlight=False)


def get_logger(name: str = "arbitrage") -> logging.Logger:
    """
    Return a logger that writes:
      - coloured output to the terminal via RichHandler
      - plain rotating text to logs/arbitrage.log
    Call this once per module: log = get_logger(__name__)
    """
    logger = logging.getLogger(name)
    if logger.handlers:          # already configured
        return logger

    logger.setLevel(logging.DEBUG)

    # ── terminal handler ────────────────────────────────────────────────────
    rich_handler = RichHandler(
        console=console,
        show_time=True,
        show_path=False,
        rich_tracebacks=True,
        markup=True,
    )
    rich_handler.setLevel(logging.INFO)

    # ── rotating file handler ───────────────────────────────────────────────
    file_handler = logging.handlers.RotatingFileHandler(
        LOG_FILE,
        maxBytes=5 * 1024 * 1024,  # 5 MB per file
        backupCount=5,
        encoding="utf-8",
    )
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s  %(levelname)-8s  %(name)s  %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S",
        )
    )

    logger.addHandler(rich_handler)
    logger.addHandler(file_handler)
    return logger


# ── trade / event recorder ─────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(tz=timezone.utc).isoformat()


def record_event(event_type: str, data: dict[str, Any]) -> None:
    """
    Append a structured event to logs/trades.jsonl.
    Each line is a self-contained JSON object with a UTC timestamp.
    """
    entry = {"ts": _now_iso(), "event": event_type, **data}
    with TRADE_FILE.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry) + "\n")


# ── rich table helpers ─────────────────────────────────────────────────────

def print_scan_table(rows: list) -> None:
    """Print scan results as a rich coloured table."""
    if not rows:
        console.print("[yellow]No positive net spreads found.[/yellow]")
        return

    table = Table(
        title="[bold cyan]Arbitrage Scan Results[/bold cyan]",
        box=box.ROUNDED,
        show_lines=False,
        header_style="bold magenta",
    )
    table.add_column("Symbol",     style="bold white",  no_wrap=True)
    table.add_column("Buy @",      style="cyan",        no_wrap=True)
    table.add_column("Sell @",     style="green",       no_wrap=True)
    table.add_column("Buy Price",  justify="right",     style="white")
    table.add_column("Sell Price", justify="right",     style="white")
    table.add_column("Gross bps",  justify="right",     style="yellow")
    table.add_column("Net bps",    justify="right")

    for r in rows:
        net_style = "bright_green" if r.est_net_bps >= 10 else "green" if r.est_net_bps > 0 else "red"
        table.add_row(
            r.symbol,
            r.buy_exchange,
            r.sell_exchange,
            f"{r.buy_price:.8f}",
            f"{r.sell_price:.8f}",
            f"{r.gross_bps:.2f}",
            f"[{net_style}]{r.est_net_bps:.2f}[/{net_style}]",
        )

    console.print(table)


def print_plan(plan) -> None:
    """Print a RiskAssessment plan as a rich panel."""
    from rich.panel import Panel
    body = (
        f"[bold]Symbol:[/bold]  {plan.symbol}\n"
        f"[bold]Route:[/bold]   {plan.buy_exchange} → {plan.sell_exchange}\n"
        f"[bold]Amount:[/bold]  {plan.amount:.8f}  "
        f"[bold]Notional:[/bold] {plan.notional:.4f}\n"
        f"[bold]Buy @[/bold]    {plan.buy_price:.8f}  "
        f"[bold]Sell @[/bold]   {plan.sell_price:.8f}\n"
        f"[bold]Gross:[/bold]   {plan.gross_bps:.2f} bps  "
        f"[bold]Net est:[/bold] [bright_green]{plan.est_net_bps:.2f} bps[/bright_green]"
    )
    console.print(Panel(body, title="[bold cyan]Execution Plan[/bold cyan]", expand=False))


def print_outcome(outcome) -> None:
    """Print an ExecutionOutcome with colour-coded status."""
    colour = "bright_green" if outcome.ok else "red"
    status = "✓ FILLED" if outcome.ok else "✗ INCOMPLETE"
    console.print(
        f"[{colour}][bold]{status}[/bold][/{colour}]  "
        f"buy_status=[cyan]{outcome.buy_status}[/cyan]  "
        f"sell_status=[cyan]{outcome.sell_status}[/cyan]  "
        f"buy_filled=[white]{outcome.buy_filled}[/white]  "
        f"sell_filled=[white]{outcome.sell_filled}[/white]"
    )
    if not outcome.ok:
        console.print(f"  [dim]{outcome.reason}[/dim]")
