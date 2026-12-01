"""
Web dashboard for the arbitrage bot.

Run with:
    streamlit run ui.py

Tabs:
- Scan:     find cross-exchange spreads (public data, read-only)
- Execute:  risk-check scanned spreads and (optionally) place REAL orders
- Account:  API key status, balances and open orders per exchange
- Logs:     every action (scan, risk check, trade, ...) and the exchange API calls it made

API keys are read from `.env` only; they are never typed into or shown on this page.
Presentation helpers live in ui_components.py, styling in assets/theme.css.
"""

from __future__ import annotations

import copy
import hmac
import os
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

import ui_components as ui
from arbitrage.applog import ACTIONS_JSONL, APP_LOG, REQUESTS_JSONL, read_jsonl_tail, read_requests_for, redact
from arbitrage.risk import RiskConfig
from arbitrage.service import (
    ALL_EXCHANGES,
    assess,
    execute_plan,
    fetch_account,
    key_status,
    load_default_config,
    read_trade_log,
    reload_credentials,
    remove_exchange_keys,
    save_config,
    save_exchange_keys,
    scan_spreads,
    simulate_plan,
    split_csv,
    trading_disabled,
    verify_exchange_keys,
)

PLAN_MAX_AGE_SECONDS = 60  # plans older than this must be re-checked before placing orders
POS, NEG, WARN, MUTED = "#2ebd85", "#f0525a", "#e3a43b", "#6f7a8b"

st.set_page_config(page_title="Quantara Arbitrage", page_icon="📈", layout="wide", initial_sidebar_state="collapsed")

_THEME_CSS = Path(__file__).resolve().parent / "assets" / "theme.css"
if _THEME_CSS.exists():
    st.html(f"<style>{_THEME_CSS.read_text(encoding='utf-8')}\n{ui.icon_css()}</style>")


# ================================================================ access control
def _client_is_local() -> bool:
    """True when the browser runs on this PC (localhost). Remote = opened via the network URL."""
    try:
        ip = st.context.ip_address
    except Exception:
        return True
    return ip in (None, "", "127.0.0.1", "::1", "localhost")


_DASHBOARD_PASSWORD = (os.getenv("DASHBOARD_PASSWORD") or "").strip()
IS_LOCAL = _client_is_local()

if _DASHBOARD_PASSWORD and not st.session_state.get("authenticated"):
    _, mid, _ = st.columns([1, 1.2, 1])
    with mid:
        st.html(
            '<div class="q-header" style="justify-content:center;border:none">'
            f'<div class="q-brand"><div class="q-logo">{ui.icon("logo", 20)}</div>'
            '<div><div class="q-brand-name">Quantara</div><div class="q-brand-sub">Sign in to continue</div></div></div></div>'
        )
        with st.form("login"):
            pw = st.text_input("Dashboard password", type="password")
            if st.form_submit_button("Unlock", type="primary", width="stretch"):
                if hmac.compare_digest(pw.encode(), _DASHBOARD_PASSWORD.encode()):
                    st.session_state.authenticated = True
                    st.rerun()
                else:
                    time.sleep(1.0)  # slow down guessing
                    st.error("Wrong password.")
    st.stop()

# Remote visitors without a password configured get a read-only dashboard (no trading, no balances).
READ_ONLY = (not IS_LOCAL) and not _DASHBOARD_PASSWORD
LIVE_BLOCKED_REASON = ""
if trading_disabled():
    LIVE_BLOCKED_REASON = "Live trading is switched off (TRADING_DISABLED=true in .env)."
elif READ_ONLY:
    LIVE_BLOCKED_REASON = (
        "Opened from another device without a DASHBOARD_PASSWORD, so this session is read-only: "
        "live trading and account balances are disabled."
    )


def _num(value, lo: float, hi: float, default: float) -> float:
    """Config value as a float clamped to a widget's range (bad or missing values fall back to default)."""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return float(default)
    if v != v:  # NaN
        return float(default)
    return float(min(max(v, lo), hi))


# ================================================================ config / state
if "cfg" not in st.session_state:
    try:
        cfg, cfg_path = load_default_config()
        st.session_state.cfg_error = ""
    except (ValueError, FileNotFoundError) as e:
        cfg, cfg_path = {}, None
        st.session_state.cfg_error = str(e)
    st.session_state.cfg = cfg
    st.session_state.cfg_path = cfg_path
    st.session_state.results = None
    st.session_state.last_scan = None
    st.session_state.scan_seconds = None
    st.session_state.plans = []  # list of dicts: {quote, plan, error, assessed_at}
    st.session_state.outcomes = {}  # plan index -> dict
    st.session_state.accounts = {}  # exchange -> account dict or {"error": str}

cfg: dict = st.session_state.cfg if isinstance(st.session_state.cfg, dict) else {}
cfg_scan: dict = cfg.get("scan") if isinstance(cfg.get("scan"), dict) else {}
cfg_ex: dict = cfg.get("exchanges") if isinstance(cfg.get("exchanges"), dict) else {}
cfg_exec: dict = cfg.get("execute") if isinstance(cfg.get("execute"), dict) else {}

default_exchanges = [n for n in ALL_EXCHANGES if cfg_ex.get(n, True)]
selected: list[str] = list(st.session_state.get("ex_pills", default_exchanges) or [])
statuses = {n: key_status(n) for n in ALL_EXCHANGES}

# ================================================================ header
dry_now = bool(st.session_state.get("dry_run_toggle", bool(cfg_exec.get("dry_run", True)))) or bool(LIVE_BLOCKED_REASON)
st.html(
    ui.header(
        exchanges={
            n: {
                "enabled": n in selected,
                "keys": statuses[n]["has_key"] and (statuses[n]["has_passphrase"] or not statuses[n]["needs_passphrase"]),
            }
            for n in ALL_EXCHANGES
        },
        mode="off" if trading_disabled() else ("dry" if dry_now else "live"),
        access="readonly" if READ_ONLY else ("password" if _DASHBOARD_PASSWORD else "local"),
    )
)
if st.session_state.get("cfg_error"):
    st.error(f"Could not read the config file, using defaults instead: {st.session_state.cfg_error}")

tab_scan, tab_exec, tab_account, tab_logs = st.tabs(["Scanner", "Execute", "Accounts", "Activity log"])


KEYS_BLOCKED_REASON = (
    "" if IS_LOCAL else
    "API keys can only be managed on this PC (http://localhost:8503). Over the network URL they would "
    "travel unencrypted across your Wi-Fi."
)


@st.dialog("Exchange API keys", width="medium")
def _keys_dialog(name: str) -> None:
    """Add / update / remove one exchange's API keys. Secrets are never displayed or logged."""
    s = key_status(name)
    st.html(
        f'<div class="q-acct-head" style="margin-bottom:4px">{ui.ex_chip(name)}'
        f'{ui.pill("Keys saved " + s["key_hint"], "pos") if s["has_key"] else ui.pill("No keys saved", "neutral")}</div>'
    )
    st.html(ui.banner(
        "Create the key on the exchange website with <b>Read</b> and <b>Spot trading</b> permission only. "
        "<b>Never enable withdrawals.</b> Restrict it to your IP address if the exchange allows it.", "warn"))
    keep = " (leave blank to keep the saved one)" if s["has_key"] else ""
    with st.form(f"keys_form_{name}", border=False):
        api_key = st.text_input("API key" + keep, type="password", autocomplete="off")
        api_secret = st.text_input("API secret" + keep, type="password", autocomplete="off")
        passphrase = ""
        if s["needs_passphrase"]:
            passphrase = st.text_input(
                "API passphrase" + (" (leave blank to keep the saved one)" if s["has_passphrase"] else ""),
                type="password", autocomplete="off",
                help="The passphrase you chose when creating the Bitget API key.",
            )
        sandbox = st.toggle("Testnet / demo account", value=s["sandbox"],
                            help="Use the exchange's test environment instead of your real account.")
        no_withdraw = st.checkbox("I confirm this key does not have withdrawal permission")
        save = st.form_submit_button("Save & test connection", type="primary", width="stretch")

    if save:
        problem = ""
        if KEYS_BLOCKED_REASON:
            problem = KEYS_BLOCKED_REASON
        elif not no_withdraw:
            problem = "Please confirm the key has no withdrawal permission."
        elif not s["has_key"] and not (api_key.strip() and api_secret.strip()):
            problem = "Enter both the API key and the API secret."
        elif s["needs_passphrase"] and not s["has_passphrase"] and not passphrase.strip():
            problem = "Bitget keys also need the API passphrase."
        if problem:
            st.error(problem)
        else:
            try:
                with st.spinner("Saving and checking the keys with a read-only balance request…"):
                    save_exchange_keys(name, api_key, api_secret, passphrase, sandbox)
                    ok, msg = verify_exchange_keys(name)
            except ValueError as e:
                st.error(str(e))
            except Exception as e:
                st.error(f"Could not save the keys: {redact(f'{type(e).__name__}: {e}')}")
            else:
                st.session_state.setdefault("key_msgs", {})[name] = (ok, msg)
                st.session_state.accounts = {}
                st.rerun()

    if s["has_key"] or s["has_passphrase"]:
        st.divider()
        r1, r2 = st.columns([2, 1], vertical_alignment="center")
        with r1:
            st.caption("Disconnect this exchange: deletes its key, secret and passphrase from .env.")
        with r2:
            if st.button("Remove keys", key=f"rm_keys_{name}", width="stretch", disabled=bool(KEYS_BLOCKED_REASON)):
                remove_exchange_keys(name)
                st.session_state.setdefault("key_msgs", {})[name] = (None, "Keys removed.")
                st.session_state.accounts = {}
                st.rerun()


def _tone_style(v) -> str:
    """Pandas Styler: green for positive numbers, red for negative."""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return f"color: {POS}" if f > 0 else (f"color: {NEG}" if f < 0 else "")


# ================================================================ SCANNER
with tab_scan:
    with st.form("scan_form", border=True):
        c1, c2, c3, c4 = st.columns([1.5, 0.8, 1.2, 1.4])
        with c1:
            pills = st.pills(
                "Exchanges",
                options=ALL_EXCHANGES,
                selection_mode="multi",
                default=default_exchanges,
                format_func=ui.ex_name,
                key="ex_pills",
            )
        with c2:
            quote_in = st.text_input("Quote", value=cfg_scan.get("quote") or "", placeholder="USDT")
        with c3:
            coins_in = st.text_input("Coins", value=cfg_scan.get("coins") or "", placeholder="All coins, or BTC, ETH")
        with c4:
            symbols_in = st.text_input(
                "Exact pairs",
                value=cfg_scan.get("symbols") or cfg_scan.get("pairs") or "",
                placeholder="BTC/USDT, ETH/USDT",
                help="When set, the coin and quote filters are ignored.",
            )
        c5, c6, c7, c8, c9 = st.columns([0.8, 0.8, 1.2, 1.0, 1.1], vertical_alignment="bottom")
        with c5:
            top_in = st.selectbox(
                "Max results", [10, 20, 30, 50, 100],
                index=[10, 20, 30, 50, 100].index(min([10, 20, 30, 50, 100], key=lambda x: abs(x - _num(cfg_scan.get("top"), 5, 100, 20)))),
            )
        with c6:
            suspicious_bps = st.number_input(
                "Flag above (bps)", min_value=50, max_value=100_000, value=500, step=50,
                help="Gaps above this are marked suspicious: usually different tokens sharing a ticker, "
                "or deposits/withdrawals paused. 100 bps = 1%.",
            )
        with c7:
            quotes_in = st.text_input(
                "Several quotes", value=cfg_scan.get("quotes") or "", placeholder="USDT, USDC",
                help="Overrides Quote when set.",
            )
        with c8:
            save = st.form_submit_button("Save as default", width="stretch")
        with c9:
            run = st.form_submit_button("Run scan", type="primary", width="stretch")

    selected = list(pills or [])
    exchange_on = {n: n in selected for n in ALL_EXCHANGES}

    if save:
        new_cfg = copy.deepcopy(cfg)
        new_cfg.setdefault("exchanges", {}).update(exchange_on)
        new_cfg.setdefault("scan", {}).update(
            {"symbols": symbols_in.strip(), "pairs": "", "coins": coins_in.strip(), "quote": quote_in.strip(),
             "quotes": quotes_in.strip(), "top": int(top_in)}
        )
        st.session_state.cfg_path = save_config(new_cfg)
        st.session_state.cfg = new_cfg
        st.toast(f"Saved to {st.session_state.cfg_path.name}")

    if run:
        if len(selected) < 2:
            st.warning("Select at least two exchanges to compare.")
        else:
            status = st.status(f"Scanning {' · '.join(map(ui.ex_name, selected))}…", expanded=False)
            started = time.perf_counter()
            try:
                rows = scan_spreads(
                    selected,
                    symbols=split_csv(symbols_in),
                    coins=split_csv(coins_in),
                    quote=quote_in.strip() or None,
                    quotes=split_csv(quotes_in),
                    top=int(top_in),
                    on_progress=lambda a, b: status.write(f"Comparing {ui.ex_name(a)} ↔ {ui.ex_name(b)}"),
                )
            except Exception as e:  # network errors, bad symbols, etc.
                status.update(label="Scan failed", state="error")
                st.error(f"Scan failed: {redact(str(e))}")
            else:
                st.session_state.results = rows
                st.session_state.last_scan = datetime.now()
                st.session_state.scan_seconds = time.perf_counter() - started
                st.session_state.plans = []  # old plans refer to old prices
                st.session_state.outcomes = {}
                status.update(label=f"Scan complete · {len(rows)} spreads in {st.session_state.scan_seconds:.1f}s",
                              state="complete")

    rows = st.session_state.results
    if rows is None:
        st.html(ui.empty(
            "No scan yet",
            "Choose exchanges and filters above, then press Run scan. Prices come from public order books; "
            "nothing is traded from this tab.",
        ))
    elif not rows:
        st.html(ui.empty("No profitable spreads right now",
                         "No pair is cheaper on one exchange than the other after fees. Try more coins or run again later."))
    else:
        plausible = [r for r in rows if r.est_net_bps <= suspicious_bps]
        flagged = len(rows) - len(plausible)
        best = max(plausible, key=lambda r: r.est_net_bps) if plausible else None
        st.html(ui.kpis([
            {"label": "Opportunities", "value": f"{len(plausible)}", "sub": f"{len(rows)} spreads found"},
            {"label": "Best plausible edge", "value": f"+{best.est_net_bps / 100:.2f}%" if best else "—",
             "sub": f"{best.symbol} · {ui.ex_name(best.buy_exchange)} → {ui.ex_name(best.sell_exchange)}" if best else "nothing below the flag limit",
             "tone": "pos" if best else None},
            {"label": "Flagged suspicious", "value": f"{flagged}", "sub": f"above {suspicious_bps:,} bps",
             "tone": "warn" if flagged else None},
            {"label": "Last scan", "value": st.session_state.last_scan.strftime("%H:%M:%S"),
             "sub": f"took {st.session_state.scan_seconds:.1f}s"},
        ]))
        st.html(ui.section("Opportunities", "Net edge is after estimated taker fees on both legs. Green = profitable."))
        st.html(ui.spreads_table(rows, suspicious_bps))

        df = pd.DataFrame([
            {"symbol": r.symbol, "buy_exchange": r.buy_exchange, "sell_exchange": r.sell_exchange,
             "buy_price": r.buy_price, "sell_price": r.sell_price, "gross_bps": round(r.gross_bps, 4),
             "net_bps": round(r.est_net_bps, 4), "top_liquidity_quote": round(r.top_liquidity_quote, 4),
             "suspicious": r.est_net_bps > suspicious_bps}
            for r in rows
        ])
        d1, _, d2 = st.columns([1, 3, 1.4])
        with d1:
            st.download_button("Download CSV", df.to_csv(index=False).encode("utf-8"),
                               file_name=f"spreads_{st.session_state.last_scan:%Y%m%d_%H%M%S}.csv", mime="text/csv",
                               width="stretch")
        with d2:
            st.caption("To trade one of these, open the **Execute** tab.")

    with st.expander("How to read the scanner"):
        st.markdown(
            """
- **Net edge**: price gap between the best ask on the *buy* exchange and the best bid on the *sell* exchange,
  minus estimated taker fees on both sides (about 10 bps each). 100 bps = 1%. Green = profitable.
- **Suspicious**: very large gaps are rarely real. Usually the two exchanges list *different tokens* under the same
  ticker, or deposits/withdrawals are paused so the gap can't be closed.
- **Top-of-book liquidity**: value available at exactly these prices on *both* sides. Larger trades get worse
  prices; the Execute tab sizes trades to the real order-book depth.
- Not included: slippage beyond the top of the book, latency, partial fills, and transfer/withdrawal fees.
"""
        )


# ================================================================ EXECUTE
with tab_exec:
    if LIVE_BLOCKED_REASON:
        st.html(ui.banner(ui.esc(LIVE_BLOCKED_REASON), "neutral"))

    left, right = st.columns([1, 2.1], gap="large")

    # ---- settings panel
    with left:
        with st.container(key="q_card_exec_settings"):
            st.html(ui.section("Execution settings", "Applied to every risk check and trade."))
            dry_run = st.toggle(
                "Dry run (simulate only)",
                value=bool(cfg_exec.get("dry_run", True)) or bool(LIVE_BLOCKED_REASON),
                disabled=bool(LIVE_BLOCKED_REASON),
                help=LIVE_BLOCKED_REASON or "When on, nothing is ever sent to an exchange.",
                key="dry_run_toggle",
            )
            if LIVE_BLOCKED_REASON:
                dry_run = True
            a, b = st.columns(2)
            with a:
                max_notional = st.number_input(
                    "Max trade size", 1.0, 1_000_000.0, _num(cfg_exec.get("max_notional"), 1, 1_000_000, 100.0), step=10.0,
                    help="Upper limit on amount × buy price (quote currency). Always enforced.",
                )
                min_net_bps = st.number_input(
                    "Min edge (bps)", 0.0, 10_000.0, _num(cfg_exec.get("min_net_bps"), 0, 10_000, 5.0), step=1.0,
                    help="Skip anything below this estimated profit after fees. 100 bps = 1%.",
                )
                price_offset_bps = st.number_input(
                    "Price offset (bps)", 0.0, 500.0, _num(cfg_exec.get("price_offset_bps"), 0, 500, 0.0), step=1.0,
                    help="Buy slightly higher / sell slightly lower to improve fill chance (reduces edge).",
                )
                timeout_s = st.number_input(
                    "Fill timeout (s)", 1.0, 300.0, _num(cfg_exec.get("timeout_seconds"), 1, 300, 10.0), step=1.0,
                    help="After this, any unfilled leg is cancelled.",
                )
            with b:
                fixed_amount = st.number_input(
                    "Fixed amount", 0.0, 1e12, _num(cfg_exec.get("amount"), 0, 1e12, 0.0), format="%.6f",
                    help="In units of the traded coin; 0 = size automatically. Still capped by balances, "
                    "order-book depth and max trade size.",
                )
                max_net_bps = st.number_input(
                    "Max edge (bps)", 0.0, 100_000.0, _num(cfg_exec.get("max_net_bps"), 0, 100_000, 300.0), step=50.0,
                    help="Edges above this are rejected as likely bad data (different tokens, halted transfers). 0 = off.",
                )
                poll_s = st.number_input(
                    "Poll interval (s)", 0.1, 10.0, _num(cfg_exec.get("poll_interval_seconds"), 0.1, 10, 0.5), step=0.1,
                )
                st.write("")
                maker_only = st.checkbox(
                    "Maker-only", value=bool(cfg_exec.get("maker_only", False)),
                    help="Post-only orders (exchange-dependent); rejected if they would fill immediately.",
                )
            if st.button("Save settings", width="stretch"):
                new_cfg = copy.deepcopy(st.session_state.cfg)
                new_cfg.setdefault("execute", {}).update(
                    {
                        "dry_run": bool(dry_run),
                        "min_net_bps": float(min_net_bps),
                        "max_net_bps": float(max_net_bps),
                        "max_notional": float(max_notional),
                        "amount": float(fixed_amount) if fixed_amount > 0 else None,
                        "price_offset_bps": float(price_offset_bps),
                        "maker_only": bool(maker_only),
                        "timeout_seconds": float(timeout_s),
                        "poll_interval_seconds": float(poll_s),
                    }
                )
                st.session_state.cfg_path = save_config(new_cfg)
                st.session_state.cfg = new_cfg
                st.toast(f"Saved to {st.session_state.cfg_path.name}")

    risk_config = RiskConfig(
        min_net_bps=float(min_net_bps),
        max_net_bps=float(max_net_bps),
        max_notional=float(max_notional),
        price_offset_bps=float(price_offset_bps),
        maker_only=bool(maker_only),
    )
    amount_override = float(fixed_amount) if fixed_amount > 0 else None

    # ---- workflow
    with right:
        if dry_run:
            st.html(ui.banner("<b>Dry run.</b> Plans are simulated and logged; no orders are sent.", "warn"))
        else:
            st.html(ui.banner("<b>Live trading.</b> Place orders sends real orders with real money.", "neg"))

        st.html(ui.section("1 · Choose spreads", "From the latest scan. Suspicious spreads are not pre-selected."))
        rows = st.session_state.results
        if not rows:
            st.html(ui.empty("Nothing to check yet", "Run a scan in the Scanner tab first.", "shield"))
        else:
            labels = [
                f"{r.symbol}  ·  {ui.ex_name(r.buy_exchange)} → {ui.ex_name(r.sell_exchange)}  ·  "
                f"{'+' if r.est_net_bps > 0 else ''}{r.est_net_bps:.1f} bps{'  · suspicious' if r.est_net_bps > suspicious_bps else ''}"
                for r in rows
            ]
            default = [i for i, r in enumerate(rows) if r.est_net_bps <= suspicious_bps][:3]
            s1, s2 = st.columns([3, 1.1], vertical_alignment="bottom")
            with s1:
                chosen = st.multiselect("Spreads", options=list(range(len(rows))), default=default,
                                        format_func=lambda i: labels[i], label_visibility="collapsed")
            with s2:
                check = st.button("Check risk", type="primary", disabled=not chosen, width="stretch")
            if check:
                plans = []
                with st.spinner("Checking live order books and balances…"):
                    for i in chosen:
                        q = rows[i]
                        try:
                            plan = assess(q, risk_config, amount_override)
                            plans.append({"quote": q, "plan": plan, "error": None, "assessed_at": time.time()})
                        except Exception as e:
                            plans.append({"quote": q, "plan": None, "error": redact(f"{type(e).__name__}: {e}"),
                                          "assessed_at": time.time()})
                st.session_state.plans = plans
                st.session_state.outcomes = {}

        plans = st.session_state.plans
        if plans:
            st.html(ui.section("2 · Review plans", f"Plans expire after {PLAN_MAX_AGE_SECONDS}s; live orders re-check prices first."))
            confirm_live = False
            if not dry_run:
                confirm_live = st.checkbox(
                    "I understand Place orders sends real buy and sell orders, that both legs may not fill, "
                    "and that I can lose money.",
                    key="confirm_live",
                )

            for idx, item in enumerate(plans):
                q, plan, err = item["quote"], item["plan"], item["error"]
                age = time.time() - item["assessed_at"]
                with st.container(key=f"q_card_plan_{idx}"):
                    st.html(ui.plan_card(q, plan, err, age))
                    if err:
                        st.error(f"Risk check failed: {err}")
                        if any(k in err.lower() for k in ("apikey", "credential", "auth", "api key")):
                            st.caption("Automatic sizing needs API keys (see Accounts), or set a fixed amount.")
                        continue
                    if not plan.ok:
                        st.caption(plan.reason)
                        continue
                    for w in plan.warnings:
                        st.warning(w)

                    stale = age > PLAN_MAX_AGE_SECONDS
                    outcome = st.session_state.outcomes.get(idx)

                    if dry_run:
                        if st.button("Simulate", key=f"sim_{idx}"):
                            simulate_plan(plan)
                            st.session_state.outcomes[idx] = {"dry_run": True}
                            outcome = st.session_state.outcomes[idx]
                    else:
                        if stale:
                            st.warning(f"Prices are over {PLAN_MAX_AGE_SECONDS}s old. Run Check risk again before trading.")
                        already_traded = outcome is not None and not outcome.get("dry_run")
                        disabled = stale or not confirm_live or already_traded
                        if st.button("Place orders (live)", key=f"live_{idx}", type="primary", disabled=disabled):
                            with st.spinner("Re-checking live prices, then placing both orders…"):
                                try:
                                    if LIVE_BLOCKED_REASON:
                                        raise RuntimeError(LIVE_BLOCKED_REASON)
                                    if time.time() - item["assessed_at"] > PLAN_MAX_AGE_SECONDS:
                                        raise RuntimeError("Plan expired. Run Check risk again.")
                                    # Prices move: validate again with current settings immediately before sending.
                                    fresh = assess(q, risk_config, amount_override)
                                    if not fresh.ok:
                                        raise RuntimeError(f"No longer passes risk checks: {fresh.reason}")
                                    res = execute_plan(fresh, timeout_seconds=float(timeout_s), poll_interval_seconds=float(poll_s))
                                    st.session_state.outcomes[idx] = {"outcome": res, "plan": fresh}
                                except Exception as e:
                                    st.session_state.outcomes[idx] = {"error": redact(f"{type(e).__name__}: {e}")}
                            outcome = st.session_state.outcomes[idx]

                    if outcome:
                        if outcome.get("dry_run"):
                            st.success("Simulated and logged. No orders were sent.")
                        elif outcome.get("error"):
                            st.error(f"Execution error: {outcome['error']}")
                        else:
                            res, p = outcome["outcome"], outcome["plan"]
                            hedged = min(res.buy_filled or 0, res.sell_filled or 0)
                            fees = hedged * p.buy_price * (p.buy_fee_bps + p.sell_fee_bps) / 10_000
                            pnl = hedged * (p.sell_price - p.buy_price) - fees
                            quote_ccy = p.symbol.split("/")[-1]
                            tone = "pos" if pnl > 0 else ("neg" if pnl < 0 else None)
                            st.html(ui.kpis([
                                {"label": "Est. realised P&L", "value": f"{'+' if pnl > 0 else ''}{pnl:,.4f} {quote_ccy}", "tone": tone},
                                {"label": "Bought", "value": f"{res.buy_filled or 0:.8g}", "sub": f"{res.buy_status} · {ui.ex_name(p.buy_exchange)}"},
                                {"label": "Sold", "value": f"{res.sell_filled or 0:.8g}", "sub": f"{res.sell_status} · {ui.ex_name(p.sell_exchange)}"},
                            ]))
                            if res.needs_attention:
                                st.error("NEEDS ATTENTION: " + res.reason)
                            elif res.ok:
                                st.success(res.reason)
                            else:
                                st.warning(res.reason)
                            if not res.ok:
                                st.caption("Check the Accounts tab for leftover balances or open orders.")
                            if res.events:
                                with st.expander("Execution timeline"):
                                    st.code("\n".join(res.events), language="log")

    # ---- trade log (full width)
    st.html(ui.section("Trade history", "Dry runs and live trades, newest first. Saved to logs/trades.jsonl."))
    log = read_trade_log()
    if not log:
        st.html(ui.empty("No trades yet", "Simulated and live trades will appear here.", "list"))
    else:
        cols = ["ts", "event", "symbol", "buy_exchange", "sell_exchange", "amount", "buy_price", "sell_price",
                "est_net_bps", "reason", "buy_status", "sell_status", "buy_filled", "sell_filled", "imbalance",
                "needs_attention", "error"]
        log_df = pd.DataFrame(log)
        log_df = log_df[[c for c in cols if c in log_df.columns]]
        styled = log_df.style.map(_tone_style, subset=[c for c in ("est_net_bps",) if c in log_df.columns])
        st.dataframe(styled, width="stretch", hide_index=True, height=min(400, 38 + 35 * len(log_df)))


# ================================================================ ACCOUNTS
with tab_account:
    configured = [
        n for n, s in statuses.items() if s["has_key"] and (s["has_passphrase"] or not s["needs_passphrase"])
    ]
    st.html(ui.section("Exchange connections",
                       "Keys are stored in the .env file in the project folder. They are never displayed or logged."))
    if KEYS_BLOCKED_REASON:
        st.html(ui.banner(ui.esc(KEYS_BLOCKED_REASON), "neutral"))
    key_msgs = st.session_state.setdefault("key_msgs", {})
    cols = st.columns(len(ALL_EXCHANGES))
    for col, name in zip(cols, ALL_EXCHANGES):
        s = statuses[name]
        with col, st.container(key=f"q_card_acct_{name}"):
            st.html(ui.exchange_card(s, exchange_on.get(name, False)))
            k1, k2 = st.columns(2)
            with k1:
                if st.button("Update keys" if s["has_key"] else "Connect", key=f"keys_btn_{name}",
                             type="secondary" if s["has_key"] else "primary", width="stretch",
                             disabled=bool(KEYS_BLOCKED_REASON), help=KEYS_BLOCKED_REASON or None):
                    _keys_dialog(name)
            with k2:
                if st.button("Test", key=f"test_btn_{name}", width="stretch",
                             disabled=not s["has_key"] or READ_ONLY,
                             help="Read-only balance request to prove the keys work."):
                    with st.spinner("Testing…"):
                        key_msgs[name] = verify_exchange_keys(name)
            if name in key_msgs:
                ok, msg = key_msgs[name]
                tone = "neutral" if ok is None else ("warn" if ok and "WARNING" in msg else ("pos" if ok else "neg"))
                st.html(ui.banner(ui.esc(msg), tone))

    b1, b2, _ = st.columns([1, 1, 3])
    with b1:
        load = st.button("Load balances", type="primary", disabled=not configured or READ_ONLY, width="stretch")
    with b2:
        if st.button("Reload .env keys", width="stretch", help="Use after editing your .env file."):
            reload_credentials()
            st.session_state.accounts = {}
            st.rerun()

    if load:
        accounts = {}
        with st.spinner("Fetching balances and open orders…"):
            for name in configured:
                try:
                    accounts[name] = fetch_account(name)
                except Exception as e:
                    accounts[name] = {"error": redact(f"{type(e).__name__}: {e}")}
        st.session_state.accounts = accounts
        st.session_state.accounts_at = datetime.now()

    accounts = st.session_state.accounts
    if not configured:
        st.html(ui.empty("No exchange connected",
                         "Press Connect on an exchange above to add its API keys.", "key"))
    elif not accounts:
        st.html(ui.empty("Balances not loaded", "Press Load balances to fetch balances and open orders.", "wallet"))
    else:
        ok_accounts = {n: a for n, a in accounts.items() if "error" not in a}
        if ok_accounts:
            st.html(ui.kpis(
                [{"label": "Total value", "value": f"{sum(a['total_value'] for a in ok_accounts.values()):,.2f} USDT",
                  "sub": f"loaded {st.session_state.accounts_at:%H:%M:%S}"}]
                + [{"label": ui.ex_name(n), "value": f"{a['total_value']:,.2f} USDT",
                    "sub": f"{len(a['balances'])} assets · {len(a['open_orders'])} open orders"} for n, a in ok_accounts.items()]
            ))
        for name, acc in accounts.items():
            st.html(ui.section(ui.ex_name(name)))
            if "error" in acc:
                st.error(f"Could not load account: {acc['error']}")
                continue
            if acc["balances"]:
                bdf = pd.DataFrame(acc["balances"]).rename(
                    columns={"asset": "Asset", "free": "Free", "in_orders": "In orders", "total": "Total",
                             f"value_{acc['value_in']}": f"Value ({acc['value_in']})"}
                )
                st.dataframe(bdf, width="stretch", hide_index=True)
                if acc["unpriced_assets"]:
                    st.caption(f"No {acc['value_in']} price for: {', '.join(acc['unpriced_assets'])}")
            else:
                st.caption("No balances.")
            if acc["orders_error"]:
                st.warning(f"Open orders unavailable: {acc['orders_error']}")
            elif acc["open_orders"]:
                st.caption("Open orders")
                st.dataframe(pd.DataFrame(acc["open_orders"]), width="stretch", hide_index=True)
            if acc.get("taker_fee_bps") is not None:
                st.caption(f"Taker fee used for estimates: {acc['taker_fee_bps']:.1f} bps")

    with st.expander("How to add API keys"):
        st.markdown(
            """
**From this page (easiest):** press **Connect** on an exchange card, paste the key and secret
(and passphrase for Bitget), then **Save & test connection**. This only works on this PC (localhost).

**Or by hand:**
1. In the project folder, copy `.env.example` to `.env`.
2. Fill in the keys for each exchange you use:
   `BINANCE_API_KEY` / `BINANCE_API_SECRET`, `BYBIT_API_KEY` / `BYBIT_API_SECRET`,
   `BITGET_API_KEY` / `BITGET_API_SECRET` / `BITGET_API_PASSPHRASE`.
3. Press **Reload .env keys** above.

Safety tips:
- Create keys with **read + spot trading** permission only. **Never enable withdrawals.**
- Restrict keys to your IP address if the exchange allows it.
- Set `*_SANDBOX=true` to use an exchange's testnet where supported.
- `.env` is in `.gitignore`, so it won't be committed. Never share it.
"""
        )


# ================================================================ ACTIVITY LOG
with tab_logs:
    entries = read_jsonl_tail(ACTIONS_JSONL, max_lines=1000)
    h1, h2 = st.columns([5, 1], vertical_alignment="bottom")
    with h1:
        st.html(ui.section("Activity", "One row per action. Pick a request ID to see every exchange API call it made."))
    with h2:
        if st.button("Refresh", width="stretch"):
            st.rerun()

    if not entries:
        st.html(ui.empty("No activity yet", "Run a scan to create the first entry.", "list"))
    else:
        adf = pd.DataFrame(entries)
        f1, f2, f3 = st.columns([3, 1, 1], vertical_alignment="bottom")
        with f1:
            kinds = sorted(adf["action"].dropna().unique())
            pick_kinds = st.multiselect("Actions", kinds, default=kinds)
        with f2:
            limit = st.selectbox("Show last", [50, 200, 1000], index=0)
        with f3:
            only_errors = st.checkbox("Errors only")

        view = adf[adf["action"].isin(pick_kinds)]
        if only_errors:
            view = view[(view["status"] != "ok") | (view["http_errors"] > 0)]
        view = view.head(limit)

        failed = int((view["status"] == "error").sum())
        api_err = int(view["http_errors"].sum())
        st.html(ui.kpis([
            {"label": "Actions", "value": f"{len(view)}"},
            {"label": "Failed", "value": f"{failed}", "tone": "neg" if failed else "pos"},
            {"label": "Exchange API calls", "value": f"{int(view['http_calls'].sum()):,}"},
            {"label": "API call errors", "value": f"{api_err}", "tone": "neg" if api_err else "pos"},
        ]))

        table = pd.DataFrame(
            {
                "Time (UTC)": pd.to_datetime(view["ts"]).dt.strftime("%Y-%m-%d %H:%M:%S"),
                "Request ID": view["request_id"],
                "Source": view["source"],
                "Action": view["action"],
                "Status": view["status"],
                "Duration (s)": view["duration_s"].map(lambda x: f"{x:.2f}"),
                "API calls": view["http_calls"],
                "API errors": view["http_errors"],
                "Result / error": [(e or r) for r, e in zip(view["result"].fillna(""), view["error"].fillna(""))],
            }
        )

        def _status_style(v: str) -> str:
            return f"color: {POS}" if v == "ok" else (f"color: {NEG}; font-weight: 600" if v == "error" else f"color: {WARN}")

        st.dataframe(table.style.map(_status_style, subset=["Status"]), width="stretch", hide_index=True)

        st.html(ui.section("Request details"))
        ids = list(view["request_id"])
        if ids:
            labels = {
                rid: f"{rid} · {a} · {s} · {t}"
                for rid, a, s, t in zip(view["request_id"], view["action"], view["status"], table["Time (UTC)"])
            }
            rid = st.selectbox("Request ID", ids, format_func=lambda r: labels[r])
            row = view[view["request_id"] == rid].iloc[0]
            c1, c2 = st.columns(2)
            with c1:
                st.caption("Parameters")
                st.json(row["params"] if isinstance(row["params"], dict) else {}, expanded=True)
            with c2:
                st.caption("Outcome")
                st.json(
                    {
                        "status": row["status"],
                        "duration_s": row["duration_s"],
                        "result": row["result"],
                        "error": row["error"],
                        "parent_id": None if pd.isna(row.get("parent_id")) else row.get("parent_id"),
                    },
                    expanded=True,
                )

            # Include calls made by child actions (e.g. a CLI command's inner scan).
            child_ids = list(adf.loc[adf.get("parent_id", pd.Series(dtype=str)) == rid, "request_id"])
            calls = read_requests_for([rid, *child_ids])
            if calls:
                cdf = pd.DataFrame(calls)
                st.caption(
                    f"Exchange API calls: {len(cdf)} · {int((~cdf['ok']).sum())} failed · avg {cdf['ms'].mean():.0f} ms"
                )
                if st.checkbox("Failed calls only", key="calls_failed_only"):
                    cdf = cdf[~cdf["ok"]]
                st.dataframe(cdf[["ts", "exchange", "method", "url", "ms", "ok", "error"]], width="stretch", hide_index=True)
            else:
                st.caption("No exchange API calls recorded for this action.")

    with st.expander("Log files"):
        st.markdown(
            f"""
| File | Contents |
|---|---|
| `{APP_LOG}` | Readable text, one START and one result line per action (rotates at 5 MB, keeps 5) |
| `{ACTIONS_JSONL}` | The actions above, as JSON lines |
| `{REQUESTS_JSONL}` | Every exchange API call, tagged with its request ID |
| `{APP_LOG.parent / "trades.jsonl"}` | Dry runs and real trades |
"""
        )
        if APP_LOG.exists():
            text = APP_LOG.read_text(encoding="utf-8", errors="replace")
            st.code("\n".join(text.splitlines()[-200:]) or "(empty)", language="log")
            st.download_button("Download app.log", text.encode("utf-8"), file_name="app.log", mime="text/plain")
