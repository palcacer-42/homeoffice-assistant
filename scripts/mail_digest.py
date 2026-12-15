#!/usr/bin/env python3
"""
mail_digest.py — thin CLI shim over `homeoffice.mail` (kept for launchd/cron).

One classifier, one digest: this script does NOT carry rules of its own. It runs
the same read-only Gmail triage as `ho mail`, writes the digest markdown (and the
metadata-only sidecar next to it) and never touches the SQLite database — on the
Mac the canonical DB lives on the Pi, so importing happens there:

    ho mail --import-latest        # on the Pi, from the Brain mail dir

Usage:
  python3 scripts/mail_digest.py --days 14 --out ~/.local/state/ho-mail/digest/MAIL-$(date +%F).md
  python3 scripts/mail_digest.py --days 90 --stats
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from homeoffice import mail as mailmod  # noqa: E402
from homeoffice.config import load_config  # noqa: E402


class _NullDB:
    """collect(store=False) never writes; this stub keeps the signature honest."""

    path = Path("/dev/null")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only Gmail digest (shim over homeoffice.mail)")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--cap", type=int, default=600)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--out", type=Path, help="digest markdown path")
    ap.add_argument("--sidecar", type=Path, help="sidecar JSON path (default: --out with .json)")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)

    state = Path(__import__("os").environ.get("HO_MAIL_STATE_DIR",
                                              str(Path.home() / ".local" / "state" / "ho-mail")))
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    cfg.setdefault("mail", {})["state_dir"] = str(state)
    stats = mailmod.collect(
        cfg, _NullDB(),  # type: ignore[arg-type]
        days=args.days, cap=args.cap, refresh=args.refresh, store=False,
        out_md=args.out, sidecar=args.sidecar,
        log=lambda m: print(m, file=sys.stderr),
    )
    if args.json:
        print(json.dumps(stats, indent=2, ensure_ascii=False))
    else:
        print(mailmod.render_stats(stats))
        if args.out:
            print(f"[ok] digest + sidecar for {date.today().isoformat()} written", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
