"""CLI entry point: `ho-python -m homeoffice.tui_modern`."""

from __future__ import annotations

import argparse
import os
import sys

from .app import run_modern_tui


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="homeoffice.tui_modern",
        description="HomeOffice TUIOS-style Textual cockpit",
    )
    parser.add_argument(
        "--api-url",
        default=os.environ.get("HOMEOFFICE_API_URL", "http://127.0.0.1:4003"),
        help="Base URL of the Pi :4003 HomeOffice server",
    )
    parser.add_argument("--tab", default="", help="Initial workspace tab key")
    parser.add_argument("--scope", default="", help="Initial project scope (bteb|aperto)")
    args = parser.parse_args(argv)
    return run_modern_tui(api_url=args.api_url, initial_tab=args.tab, initial_scope=args.scope)


if __name__ == "__main__":
    sys.exit(main())
