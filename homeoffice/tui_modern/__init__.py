"""TUIOS-style Textual cockpit client for HomeOffice Assistant (`ho tui` / `ho desk`).

Never imported on the Pi runtime path (`cli.py` / `web.py` / `db.py` stay 100% stdlib).
"""

from __future__ import annotations

from .app import HomeOfficeModernApp, run_modern_tui

__all__ = ["HomeOfficeModernApp", "run_modern_tui"]
