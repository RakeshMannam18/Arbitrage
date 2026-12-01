import sys
from pathlib import Path

# Make `arbitrage` and `tests.fakes` importable when running `pytest` from the project folder.
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
