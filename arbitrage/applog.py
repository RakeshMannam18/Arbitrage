"""
Application logging: one clean line per action, plus a detailed record of every exchange API call.

Files (all in <project>/logs/):
- app.log         Human-readable. One START and one OK/ERROR line per action, e.g.
                  2026-12-01 12:05:52 | INFO  | 3f9a1c2e | scan     | OK 20.81s http=42 errors=0 | 1 spreads, best 116.2 bps
- actions.jsonl   Same actions as structured JSON (used by the Logs tab in the UI).
- requests.jsonl  Every HTTP request sent to an exchange, tagged with the action's request id.

Secrets are never written: query parameters such as signature/apiKey are replaced with ***,
request headers and bodies (where keys and signatures travel) are not logged at all.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import parse_qsl, urlencode, urlsplit

LOG_DIR = Path(__file__).resolve().parent.parent / "logs"
APP_LOG = LOG_DIR / "app.log"
ACTIONS_JSONL = LOG_DIR / "actions.jsonl"
REQUESTS_JSONL = LOG_DIR / "requests.jsonl"

_JSONL_MAX_BYTES = 20 * 1024 * 1024  # rotate jsonl files at 20 MB (one backup kept: *.1)

_SENSITIVE = {"signature", "sign", "apikey", "api_key", "secret", "passphrase", "password", "access_key", "x-mbx-apikey"}
_SENSITIVE_RE = re.compile(
    r"(?i)\b(" + "|".join(re.escape(k) for k in sorted(_SENSITIVE, key=len, reverse=True)) + r")=([^&\s\"']+)"
)

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar("quantara_action", default=None)
_lock = threading.Lock()


# ---------------------------------------------------------------- helpers


def redact(text: str) -> str:
    """Mask secrets like signature=abc123 inside free text (e.g. exception messages that contain URLs)."""
    return _SENSITIVE_RE.sub(lambda m: f"{m.group(1)}=***", text)


def _redact_url(url: str) -> str:
    parts = urlsplit(url)
    query = [(k, "***" if k.lower() in _SENSITIVE else v) for k, v in parse_qsl(parts.query, keep_blank_values=True)]
    return f"{parts.netloc}{parts.path}" + (f"?{urlencode(query, safe='*')}" if query else "")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _fmt_params(params: dict) -> str:
    shown = {k: v for k, v in params.items() if v not in (None, "", [], {})}
    out = []
    for k, v in shown.items():
        if isinstance(v, (list, tuple)):
            v = ",".join(map(str, v))
        out.append(f"{k}={v}")
    return " ".join(out)


def _append_jsonl(path: Path, entry: dict) -> None:
    line = json.dumps(entry, default=str) + "\n"
    with _lock:
        LOG_DIR.mkdir(exist_ok=True)
        try:
            if path.exists() and path.stat().st_size > _JSONL_MAX_BYTES:
                path.replace(path.with_suffix(path.suffix + ".1"))
        except OSError:
            pass
        with path.open("a", encoding="utf-8") as fh:
            fh.write(line)


def _logger() -> logging.Logger:
    lg = logging.getLogger("quantara.app")
    if not lg.handlers:
        LOG_DIR.mkdir(exist_ok=True)
        handler = RotatingFileHandler(APP_LOG, maxBytes=5 * 1024 * 1024, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s | %(levelname)-5s | %(message)s", "%Y-%m-%d %H:%M:%S"))
        lg.addHandler(handler)
        lg.setLevel(logging.INFO)
        lg.propagate = False
    return lg


# ---------------------------------------------------------------- actions


@contextmanager
def action(name: str, source: str = "", **params: Any) -> Iterator[dict]:
    """
    Log one user-level action (scan, risk check, execute, ...).

        with action("scan", exchanges=["binance", "bitget"]) as a:
            ...
            a["result"] = "3 spreads"

    Every exchange HTTP request made inside the block is tagged with this action's id.
    """
    parent = _current.get()
    state = {
        "id": uuid.uuid4().hex[:8],
        "action": name,
        "source": source or (parent["source"] if parent else "ui"),
        "parent_id": parent["id"] if parent else None,
        "http": 0,
        "http_errors": 0,
        "http_ms": 0.0,
        "result": "",
    }
    token = _current.set(state)
    lg = _logger()
    lg.info("%s | %-9s | START %s", state["id"], name, _fmt_params(params))
    started = time.perf_counter()
    status, error = "ok", ""
    try:
        yield state
    except BaseException as e:  # includes Ctrl+C (KeyboardInterrupt)
        status = "interrupted" if isinstance(e, KeyboardInterrupt) else "error"
        error = redact(f"{type(e).__name__}: {e}")[:1000]
        raise
    finally:
        duration = time.perf_counter() - started
        _current.reset(token)
        if parent is not None:  # roll API call counts up to the enclosing action (e.g. cli:scan -> scan)
            parent["http"] += state["http"]
            parent["http_errors"] += state["http_errors"]
            parent["http_ms"] += state["http_ms"]
        msg = f"{status.upper()} {duration:.2f}s http={state['http']} errors={state['http_errors']}"
        if state["result"]:
            msg += f" | {state['result']}"
        if error:
            msg += f" | {error}"
        (lg.error if status == "error" else lg.info)("%s | %-9s | %s", state["id"], name, msg)
        _append_jsonl(
            ACTIONS_JSONL,
            {
                "ts": _now(),
                "request_id": state["id"],
                "parent_id": state["parent_id"],
                "source": state["source"],
                "action": name,
                "status": status,
                "duration_s": round(duration, 3),
                "http_calls": state["http"],
                "http_errors": state["http_errors"],
                "http_ms": round(state["http_ms"], 1),
                "params": {k: v for k, v in params.items() if v not in (None, "", [], {})},
                "result": state["result"],
                "error": error,
            },
        )


# ---------------------------------------------------------------- exchange HTTP calls


def instrument_exchange(ex: Any, exchange_name: str) -> Any:
    """Wrap a ccxt (sync) exchange so each HTTP request is timed and written to requests.jsonl."""
    if getattr(ex, "_quantara_instrumented", False):
        return ex
    original_fetch = ex.fetch

    def fetch(url, method="GET", headers=None, body=None):
        state = _current.get()
        started = time.perf_counter()
        error = ""
        try:
            return original_fetch(url, method, headers, body)
        except Exception as e:
            error = redact(f"{type(e).__name__}: {e}")[:500]
            raise
        finally:
            ms = (time.perf_counter() - started) * 1000
            if state is not None:
                state["http"] += 1
                state["http_ms"] += ms
                if error:
                    state["http_errors"] += 1
            _append_jsonl(
                REQUESTS_JSONL,
                {
                    "ts": _now(),
                    "request_id": state["id"] if state else None,
                    "action": state["action"] if state else None,
                    "exchange": exchange_name,
                    "method": method,
                    "url": _redact_url(url),
                    "ms": round(ms, 1),
                    "ok": not error,
                    "error": error,
                },
            )

    ex.fetch = fetch
    ex._quantara_instrumented = True
    return ex


# ---------------------------------------------------------------- reading (for the UI)


def read_jsonl_tail(path: Path, max_lines: int = 500, max_bytes: int = 5 * 1024 * 1024) -> list[dict]:
    """Newest-first entries from the end of a JSONL file."""
    if not path.exists():
        return []
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        data = fh.read().decode("utf-8", errors="replace")
    lines = data.splitlines()
    if size > max_bytes and lines:
        lines = lines[1:]  # first line may be cut in half
    out = []
    for line in reversed(lines[-max_lines:]):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def read_requests_for(request_ids: str | list[str], max_bytes: int = 20 * 1024 * 1024) -> list[dict]:
    """All logged HTTP calls for one or more action ids (oldest first)."""
    wanted = {request_ids} if isinstance(request_ids, str) else set(request_ids)
    rows = read_jsonl_tail(REQUESTS_JSONL, max_lines=10**9, max_bytes=max_bytes)
    return [r for r in reversed(rows) if r.get("request_id") in wanted]
