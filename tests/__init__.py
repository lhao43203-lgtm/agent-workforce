from __future__ import annotations

import sys
from pathlib import Path


SCRIPTS_ROOT = str(Path(__file__).resolve().parents[1] / "scripts")
if SCRIPTS_ROOT not in sys.path:
    sys.path.insert(0, SCRIPTS_ROOT)
