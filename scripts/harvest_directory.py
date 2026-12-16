#!/usr/bin/env python3
"""CLI runner to probe or harvest public contact directory URLs."""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from homeoffice.directory_harvest import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
