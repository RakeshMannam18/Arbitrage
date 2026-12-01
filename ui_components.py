"""
Presentation-only HTML building blocks for the dashboard (ui.py).

Every value that can come from an exchange or a file is passed through `esc()` before it is
inserted into HTML. Styling lives in assets/theme.css (classes prefixed `q-`).
"""

from __future__ import annotations

import base64
from html import escape
from typing import Iterable

EX_NAMES = {"binance": "Binance", "bybit": "Bybit", "bitget": "Bitget"}


def esc(v) -> str:
    return escape("" if v is None else str(v), quote=True)


def ex_name(name: str) -> str:
    return EX_NAMES.get(name, str(name).capitalize())


# ---------------------------------------------------------------- icons (inline SVG, stroke = currentColor)
_ICONS = {
    "logo": '<path d="M6 8h11l-3-3"/><path d="M18 16H7l3 3"/>',
    "search": '<circle cx="11" cy="11" r="6.5"/><path d="m20 20-3.6-3.6"/>',
    "shield": '<path d="M12 3 5 6v5c0 4.4 3 8.3 7 9.5 4-1.2 7-5.1 7-9.5V6z"/><path d="m9 12 2 2 4-4"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9"/><path d="m17 6 3 3"/>',
    "list": '<path d="M8 6h12M8 12h12M8 18h12"/><path d="M4 6h.01M4 12h.01M4 18h.01"/>',
    "wallet": '<rect x="3" y="6" width="18" height="13" rx="2"/><path d="M16 12h2"/><path d="M3 9h18"/>',
}


def icon(name: str, size: int = 18, color: str | None = None) -> str:
    """
    Icon as a CSS-masked <span> (st.html sanitises raw <svg>/<img data:> markup).
    The shape comes from icon_css(); the colour is the surrounding text colour unless `color` is given.
    """
    style = f"width:{size}px;height:{size}px" + (f";background-color:{color}" if color else "")
    return f'<span class="q-icon q-i-{esc(name)}" style="{style}"></span>'


def icon_css() -> str:
    """CSS rules that give each .q-i-<name> its SVG shape via mask-image."""
    rules = [
        ".q-icon{display:inline-block;background-color:currentColor;"
        "-webkit-mask-repeat:no-repeat;mask-repeat:no-repeat;-webkit-mask-size:contain;mask-size:contain;"
        "-webkit-mask-position:center;mask-position:center;flex:none}"
    ]
    for name, paths in _ICONS.items():
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="black" '
            f'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">{paths}</svg>'
        )
        url = "data:image/svg+xml;base64," + base64.b64encode(svg.encode("utf-8")).decode("ascii")
        rules.append(f'.q-i-{name}{{-webkit-mask-image:url("{url}");mask-image:url("{url}")}}')
    return "\n".join(rules)


# ---------------------------------------------------------------- small pieces
def ex_chip(name: str) -> str:
    return f'<span class="q-ex q-ex-{esc(name)}"><i></i>{esc(ex_name(name))}</span>'


def pill(text: str, tone: str = "neutral") -> str:
    return f'<span class="q-pill q-pill-{esc(tone)}"><i></i>{esc(text)}</span>'


def pair(symbol: str) -> str:
    base, _, quote = str(symbol).partition("/")
    return f'<span class="q-pair"><b>{esc(base)}</b><span>/{esc(quote)}</span></span>'


def fmt_price(v: float) -> str:
    return f"{v:,.8g}" if v >= 1000 else f"{v:.8g}"


# ---------------------------------------------------------------- page sections
def header(*, exchanges: dict[str, dict], mode: str, access: str) -> str:
    """
    exchanges: {name: {"enabled": bool, "keys": bool}}
    mode: "dry" | "live" | "off";  access: "local" | "readonly" | "password"
    """
    chips = []
    for name, st in exchanges.items():
        state = "on" if st.get("enabled") else "off"
        title = ("enabled" if st.get("enabled") else "disabled") + (", API keys set" if st.get("keys") else ", no API keys")
        chips.append(f'<span class="q-chip q-chip-{state}" title="{esc(title)}">{ex_chip(name)}</span>')
    mode_html = {
        "dry": pill("Dry run", "warn"),
        "live": pill("Live trading", "neg"),
        "off": pill("Trading off", "neutral"),
    }[mode]
    access_html = {
        "local": pill("Local", "neutral"),
        "readonly": pill("Read-only", "warn"),
        "password": pill("Signed in", "pos"),
    }[access]
    return f"""
<div class="q-header">
  <div class="q-brand">
    <div class="q-logo">{icon("logo", 20)}</div>
    <div>
      <div class="q-brand-name">Quantara</div>
      <div class="q-brand-sub">Cross-exchange spot arbitrage</div>
    </div>
  </div>
  <div class="q-header-right">
    <div class="q-chips">{''.join(chips)}</div>
    <span class="q-sep"></span>
    {mode_html}{access_html}
  </div>
</div>"""


def section(title: str, subtitle: str = "", right: str = "") -> str:
    sub = f'<div class="q-section-sub">{esc(subtitle)}</div>' if subtitle else ""
    return f'<div class="q-section"><div><div class="q-section-title">{esc(title)}</div>{sub}</div>{right}</div>'


def kpis(items: Iterable[dict]) -> str:
    """items: {label, value, sub?, tone?: pos|neg|warn|accent}"""
    cards = []
    for it in items:
        tone = f" q-tone-{esc(it['tone'])}" if it.get("tone") else ""
        sub = f'<div class="q-kpi-sub">{esc(it["sub"])}</div>' if it.get("sub") else ""
        cards.append(
            f'<div class="q-kpi"><div class="q-kpi-label">{esc(it["label"])}</div>'
            f'<div class="q-kpi-value{tone}">{esc(it["value"])}</div>{sub}</div>'
        )
    return f'<div class="q-kpis">{"".join(cards)}</div>'


def empty(title: str, text: str, icon_name: str = "search") -> str:
    return (
        f'<div class="q-empty"><div class="q-empty-icon">{icon(icon_name, 22)}</div>'
        f'<div class="q-empty-title">{esc(title)}</div><div class="q-empty-text">{esc(text)}</div></div>'
    )


def banner(text_html: str, tone: str) -> str:
    """text_html must already be safe (static strings only)."""
    return f'<div class="q-banner q-banner-{esc(tone)}"><i></i><div>{text_html}</div></div>'


# ---------------------------------------------------------------- scan results table
def spreads_table(rows: list, suspicious_bps: float) -> str:
    liq_max = max((r.top_liquidity_quote for r in rows if r.est_net_bps <= suspicious_bps), default=0.0) or max(
        (r.top_liquidity_quote for r in rows), default=1.0
    ) or 1.0
    body = []
    for r in rows:
        suspicious = r.est_net_bps > suspicious_bps
        quote = r.symbol.split("/")[-1]
        liq_pct = max(2.0, min(100.0, r.top_liquidity_quote / liq_max * 100.0))
        net_tone = "warn" if suspicious else ("pos" if r.est_net_bps > 0 else "neg")
        status = pill("Suspicious", "warn") if suspicious else pill("Plausible", "pos")
        body.append(
            f'<tr class="{"q-row-warn" if suspicious else ""}">'
            f"<td>{pair(r.symbol)}</td>"
            f'<td><span class="q-route">{ex_chip(r.buy_exchange)}<span class="q-arrow">→</span>{ex_chip(r.sell_exchange)}</span></td>'
            f'<td class="q-num">{esc(fmt_price(r.buy_price))}</td>'
            f'<td class="q-num">{esc(fmt_price(r.sell_price))}</td>'
            f'<td class="q-num q-dim">{r.gross_bps:,.1f}</td>'
            f'<td class="q-num"><span class="q-net q-net-{net_tone}">{"+" if r.est_net_bps > 0 else ""}{r.est_net_bps:,.1f} bps</span>'
            f'<div class="q-netpct q-tone-{net_tone}">{"+" if r.est_net_bps > 0 else ""}{r.est_net_bps / 100:,.2f}%</div></td>'
            f'<td class="q-num"><div>{r.top_liquidity_quote:,.2f} <span class="q-dim">{esc(quote)}</span></div>'
            f'<div class="q-bar"><span style="width:{liq_pct:.0f}%"></span></div></td>'
            f"<td>{status}</td></tr>"
        )
    return f"""
<div class="q-table-wrap"><table class="q-table">
<thead><tr><th>Pair</th><th>Route (buy → sell)</th><th class="q-num">Buy price</th><th class="q-num">Sell price</th>
<th class="q-num">Gross bps</th><th class="q-num">Net edge</th><th class="q-num">Top-of-book liquidity</th><th>Check</th></tr></thead>
<tbody>{''.join(body)}</tbody></table></div>"""


# ---------------------------------------------------------------- execute: plan card
def plan_card(q, plan, err: str | None, age_s: float) -> str:
    route = f'<span class="q-route">{ex_chip(q.buy_exchange)}<span class="q-arrow">→</span>{ex_chip(q.sell_exchange)}</span>'
    if err:
        status = pill("Check failed", "neg")
    elif not plan.ok:
        status = pill("Skipped", "neutral")
    else:
        status = pill("Passes risk checks", "pos")
    head = (
        f'<div class="q-plan-head"><div class="q-plan-title">{pair(q.symbol)}{route}</div>'
        f'<div>{status}<span class="q-age">checked {age_s:.0f}s ago</span></div></div>'
    )
    if err or not plan.ok:
        return f'<div class="q-plan">{head}</div>'

    base, _, quote = q.symbol.partition("/")
    est_profit = plan.amount * (plan.sell_price - plan.buy_price) - plan.notional * ((plan.gross_bps - plan.est_net_bps) / 10_000)
    profit_tone = "pos" if est_profit > 0 else "neg"
    edge_tone = "pos" if plan.est_net_bps > 0 else "neg"
    sign = "+" if est_profit > 0 else ""
    cells = [
        ("Amount", f"{plan.amount:.8g} {base}", ""),
        ("Trade size", f"{plan.notional:,.2f} {quote}", ""),
        ("Est. net edge", f"{'+' if plan.est_net_bps > 0 else ''}{plan.est_net_bps:.1f} bps", edge_tone),
        ("Est. profit", f"{sign}{est_profit:,.4f} {quote}", profit_tone),
        (f"Buy limit · {ex_name(plan.buy_exchange)}", fmt_price(plan.buy_price), ""),
        (f"Sell limit · {ex_name(plan.sell_exchange)}", fmt_price(plan.sell_price), ""),
        ("Liquidity at price", f"{plan.depth_amount:.8g} {base}", ""),
        ("Fees (buy + sell)", f"{plan.buy_fee_bps:.1f} + {plan.sell_fee_bps:.1f} bps", ""),
    ]
    grid = "".join(
        f'<div><div class="q-cell-label">{esc(k)}</div><div class="q-cell-value{" q-tone-" + t if t else ""}">{esc(v)}</div></div>'
        for k, v, t in cells
    )
    bal = pill("Balances verified", "pos") if plan.balances_checked else pill("Balances not verified", "warn")
    return (
        f'<div class="q-plan">{head}<div class="q-plan-grid">{grid}</div>'
        f'<div class="q-plan-foot">{bal}<span class="q-dim">Estimates exclude slippage and transfer costs.</span></div></div>'
    )


# ---------------------------------------------------------------- account: exchange card
def exchange_card(s: dict, enabled: bool) -> str:
    def row(ok: bool | None, text: str) -> str:
        tone = "pos" if ok else ("neutral" if ok is None else "neg")
        return f'<div class="q-acct-row"><span class="q-dot q-dot-{tone}"></span>{esc(text)}</div>'

    ready = s["has_key"] and (s["has_passphrase"] or not s["needs_passphrase"])
    rows = [row(s["has_key"], f"API key {s['key_hint']}".strip() if s["has_key"] else "No API key")]
    if s["needs_passphrase"]:
        rows.append(row(s["has_passphrase"], "Passphrase set" if s["has_passphrase"] else "No passphrase"))
    rows.append(row(None, "Sandbox / testnet" if s["sandbox"] else "Live account"))
    rows.append(row(enabled or None, "Enabled for scanning" if enabled else "Not enabled for scanning"))
    state = pill("Keys saved", "accent") if ready else pill("Not configured", "neutral")
    return (
        f'<div class="q-acct"><div class="q-acct-head">{ex_chip(s["exchange"])}{state}</div>'
        f'{"".join(rows)}</div>'
    )
