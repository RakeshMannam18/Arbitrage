from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path


def load_json_config(path: str) -> dict:
    """Read a JSON config file. Raises FileNotFoundError / ValueError with a readable message."""
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    try:
        data = json.loads(p.read_text(encoding="utf-8-sig"))  # -sig tolerates a BOM from Notepad
    except json.JSONDecodeError as e:
        raise ValueError(f"{p.name} is not valid JSON (line {e.lineno}, column {e.colno}): {e.msg}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{p.name}: the top level must be a JSON object {{ ... }}")
    return data


def save_json_config(cfg: dict, path: str | Path) -> Path:
    """Write JSON atomically (temp file + rename) so a crash can never leave a half-written file."""
    p = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, indent=2)
            fh.write("\n")
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return p
