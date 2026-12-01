"""
Minimal, safe editor for the project's .env file.

- Updates only the keys you pass; every other line (comments, other settings) is kept as-is.
- Writes atomically (temp file + rename), so a crash can't leave a half-written .env.
- Rejects values containing line breaks (they could inject extra settings).
"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

_KEY_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")
_NEEDS_QUOTES = re.compile(r"[\s#'\"=\\]")


def _format_value(value: str) -> str:
    if any(c in value for c in "\r\n\x00"):
        raise ValueError("Values cannot contain line breaks.")
    if value == "" or not _NEEDS_QUOTES.search(value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def update_env(path: str | Path, updates: dict[str, str | None]) -> Path:
    """
    Set (str) or remove (None) keys in a .env file, creating it if needed.
    Returns the path written.
    """
    p = Path(path)
    for key in updates:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
            raise ValueError(f"Invalid setting name: {key!r}")

    lines = p.read_text(encoding="utf-8-sig").splitlines() if p.exists() else []
    remaining = dict(updates)
    out: list[str] = []
    for line in lines:
        m = _KEY_RE.match(line)
        if m and m.group(1) in updates:
            key = m.group(1)
            if key in remaining:  # first occurrence: replace (or drop if None)
                value = remaining.pop(key)
                if value is not None:
                    out.append(f"{key}={_format_value(value)}")
            # later duplicates of an updated key are dropped
            continue
        out.append(line)

    additions = [(k, v) for k, v in remaining.items() if v is not None]
    if additions:
        if out and out[-1].strip():
            out.append("")
        out.extend(f"{k}={_format_value(v)}" for k, v in additions)

    text = "\n".join(out).rstrip("\n") + "\n"
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".env.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p
