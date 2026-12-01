# Arbitrage (Binance / Bybit / Bitget) — Spot

This project scans for *cross-exchange* spot spread opportunities and can optionally place coordinated limit orders after conservative risk checks.

It is currently designed to be **config-first**: most behavior can be controlled via a JSON config file, and CLI flags are optional overrides.

## Setup

1. Create a Python environment and install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

2. (Optional for scanning) Create your API keys in `.env`:

   - Copy `.env.example` to `.env`
   - Fill in:
     - `BINANCE_API_KEY` / `BINANCE_API_SECRET`
     - `BYBIT_API_KEY` / `BYBIT_API_SECRET`
     - `BITGET_API_KEY` / `BITGET_API_SECRET`

3. Configure runtime options:

   - Copy `config.example.json` to `config.json` (recommended)
   - Edit only the fields you want (no secrets are required in `config.json`)

## How configuration is loaded

If you do not pass `--config`, the app will try:
1. `config.json`
2. `config.example.json`

CLI flags override config values when provided.

## Commands

### Web UI (scan dashboard)
```bash
streamlit run ui.py
```

Opens a dashboard at http://localhost:8501 with three tabs:

- **Scan**: pick exchanges and filters, run a scan, see flagged (suspicious) spreads, download CSV.
- **Execute**: choose spreads from the last scan, re-check them against live order books and balances
  (same risk checks as `python main.py execute`), then simulate (dry run) or place real limit orders.
  Live orders need dry run turned off, a confirmation tick, and a plan less than 60 seconds old.
  Every dry run and trade is appended to `logs/trades.jsonl` and shown in the tab.
- **Trading account**: shows which API keys are set (never the keys themselves), balances with an
  approximate USDT value, and open orders for each exchange.

- **Logs**: one row per action with its request ID, duration, result or error, and a drill-down into
  every exchange API call that action made.

Settings from the sidebar and the Execute tab can be saved back to `config.json`.

## Logs

All logs live in the `logs/` folder (ignored by git). The UI and the CLI write to the same files:

| File | Contents |
|---|---|
| `logs/app.log` | Readable: one `START` and one `OK`/`ERROR` line per action (scan, risk, dry_run, execute, account, cli:*), with request ID, duration, number of exchange API calls and result. Rotates at 5 MB, keeps 5 files. |
| `logs/actions.jsonl` | The same actions as JSON lines (used by the Logs tab). |
| `logs/requests.jsonl` | Every HTTP request sent to an exchange: request ID, exchange, method, URL, time in ms, success or error. |
| `logs/trades.jsonl` | Dry runs and real trades. |

Secrets are never logged: `signature`, `apiKey`, `passphrase` and similar values are replaced with `***`,
and request headers and bodies are not recorded.
API keys are only read from `.env`. Bitget also needs `BITGET_API_PASSPHRASE`.

### Scan (REST, public market data)
```bash
python main.py scan
```

### Watch (WebSocket order book stream)
```bash
python main.py watch
```

Notes:
- This requires `ccxt.pro` (`pip install ccxt[pro]`).
- `watch` needs a filter from either `config` or CLI (`--symbols` or `--coins`).

### Execute (spot-only)
This performs:
1. Scan for top opportunities
2. Risk assessment + balance-based sizing
3. Place coordinated limit orders

By default, `config.example.json` sets `execute.dry_run = true`, so `execute` will print plans but **not** place orders.

```bash
python main.py execute
```

If `execute.mode` is set to `"auto"`, the program will require `execute.yes = true` (unless `dry_run` is enabled).

## Key config structure

`config.example.json` includes three sections:

- `exchanges`
- `scan`
- `watch`
- `execute`

Enable/disable venues with `exchanges`:

```json
{
  "exchanges": { "binance": true, "bybit": true, "bitget": false }
}
```

The most relevant `execute` fields:
- `execute.mode`: `"semi"` or `"auto"`
- `execute.dry_run`: if `true`, never places orders
- `execute.yes`: required for `mode="auto"` (unless `dry_run=true`)
- `execute.min_net_bps`: minimum estimated edge (bps) to consider
- `execute.max_notional`: cap sizing in quote currency
- `execute.maker_only`: try to place post-only limit orders (exchange-dependent)

Symbol focus fields:
- `symbols` / `pairs`: explicit ccxt symbols like `BTC/USDT`
- `coins` + `quote` / `quotes`: base coin filter (e.g. `coins=["BTC","ETH"]`, `quotes=["USDT","USDC"]`)

## Safety controls

Every trade (CLI and dashboard) goes through the same checks in `arbitrage/risk.py` and `arbitrage/execution.py`.

**Before any order is sent**
- Prices, balances and order books are re-read live. In the dashboard this happens again at the moment you click
  *Place orders*, and plans older than 60 s are refused.
- The amount is capped by: max trade size, free balance (with fee headroom), and the liquidity actually available
  at the planned prices on both order books. A fixed amount is capped the same way.
- The amount is rounded to a step size **both** exchanges accept, so the buy and sell legs are always identical.
- Exchange minimum/maximum order size and minimum order value are checked on both exchanges.
- Edges above `max_net_bps` (default 300 bps = 3%) are rejected: they almost always mean two exchanges list
  different tokens under the same ticker, or deposits/withdrawals are suspended.
- Only one live execution can run at a time (across all dashboard tabs/users).
- `TRADING_DISABLED=true` in `.env` blocks all live orders.

**While orders are live**
- Both legs are sent at the same time, each with a unique client order id.
- If one leg is rejected, the other is cancelled immediately.
- Rejected / cancelled / expired orders (e.g. post-only that would match) stop the trade at once.
- If placement times out, the order is looked up by its client id instead of being re-sent
  (order placement is never retried automatically, which could double-place).
- On timeout, open legs are cancelled and final fills re-read.
- If bought and sold quantities differ, the result is flagged **NEEDS ATTENTION / UNHEDGED** with the exact
  quantity and exchange, in the UI, the CLI output, `logs/app.log` and `logs/trades.jsonl`.

**Dashboard access**
- Set `DASHBOARD_PASSWORD` in `.env` to require a password.
- Without a password, anyone opening the dashboard from another device (network URL) gets a read-only view:
  no live trading and no account balances. On this PC (localhost) everything works as before.

**Still your responsibility**
- “Estimated net bps” uses fee metadata and current order books; real results also depend on latency, slippage
  and transfer/withdrawal costs. Arbitrage here is inventory-based: you need the quote currency on the buy
  exchange and the coin on the sell exchange; rebalancing between exchanges is not automated.
- `execute.amount` (fixed amount) is in units of whichever coin is traded: 0.06 means 0.06 ETH *or* 0.06 BTC.
  Prefer leaving it empty and using `max_notional`.
- API keys should have read + spot trading permission only. Never enable withdrawals.

## Tests

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

The tests use an in-memory fake exchange (`tests/fakes.py`) to cover failure scenarios without network access
or real money: rejected legs, partial fills, timeouts, post-only rejections, lost network responses, Bybit order
lookups, step-size mismatches, minimum order values, thin order books, missing API keys, and invalid config files.

"# Arbitrage" 
