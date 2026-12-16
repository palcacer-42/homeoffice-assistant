#!/usr/bin/env python3
"""CLI runner for staging and syncing the Google Contacts Agenda."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from homeoffice.config import load_config  # noqa: E402
from homeoffice.gcontacts import (  # noqa: E402
    get_agenda_status,
    rollback_created,
    stage_all_sources,
    sync_to_google,
)


def _print_stage_summary(res: dict) -> None:
    st = res["stats"]
    print("━━━ GOOGLE CONTACTS AGENDA — STAGING SUMMARY ━━━")
    print(f"  Raw observations:     {st['raw_observations']}")
    print(f"  Unified staged total: {st['staged_total']}")
    print(f"    · main (Aperto/15y): {st['by_domain'].get('main', 0)}")
    print(f"    · bteb (isolated):   {st['by_domain'].get('bteb', 0)}")
    print(f"  Multi-source merges:  {st['multi_source_merges']}")
    print(f"  Venues without email: {st['without_email']}")
    print(f"  Firewall overlaps:    {st['firewall_overlap_count']}")
    print("  By label:")
    for lb, cnt in st["by_label"].items():
        print(f"    · {lb}: {cnt}")
    print(f"  Staging DB (0600):    {res['agenda_db']}")
    print(f"  Dry-run report (0600): {res['report_path']}")


def _print_status_summary(st: dict) -> None:
    if not st.get("staged"):
        print(f"No staging DB found at {st['agenda_db']}. Run --stage first.")
        return
    print("━━━ GOOGLE CONTACTS AGENDA — STATUS ━━━")
    print(f"  Staged total:         {st['staged_total']} (main={st['by_domain'].get('main', 0)}, bteb={st['by_domain'].get('bteb', 0)})")
    print(f"  Synced to Google:     {st['synced_total']} (created_by_sync={st['created_by_sync']})")
    print(f"  Cached groups:        {st['groups_cached']}")
    print(f"  Last run:             {st['last_run_at']} ({st['last_run_mode']})")
    if st.get("by_label"):
        print("  By label:")
        for lb, cnt in st["by_label"].items():
            print(f"    · {lb}: {cnt}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Stage and sync HomeOffice Google Contacts Agenda")
    parser.add_argument("--config", default=None, help="Optional config.json path")
    parser.add_argument("--db", default=None, help="Override google_contacts_agenda.sqlite path")
    parser.add_argument("--stage", action="store_true", help="Build/refresh local SQLite staging DB & dry-run report")
    parser.add_argument("--status", action="store_true", help="Print zero-PII staging & sync status")
    parser.add_argument("--sync", action="store_true", help="Run Google Contacts sync (dry-run unless --apply)")
    parser.add_argument("--rollback-created", action="store_true", help="Delete contacts created by sync (dry-run unless --apply)")
    parser.add_argument("--apply", action="store_true", help="Execute live mutations against Google People API")
    parser.add_argument("--dry-run", action="store_true", help="Preview without mutating Google Contacts (default)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of staged contacts for canary sync")
    parser.add_argument("--domain", default="all", choices=["all", "main", "bteb"], help="Filter domain for sync")
    parser.add_argument("--json", action="store_true", help="Output machine-readable JSON")

    args = parser.parse_args(argv)
    cfg = load_config(args.config)
    db_override = Path(args.db).expanduser() if args.db else None

    if args.stage:
        res = stage_all_sources(cfg, agenda_db=db_override)
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            _print_stage_summary(res)
        return 0

    if args.sync:
        dry = not args.apply or args.dry_run
        try:
            res = sync_to_google(
                agenda_db=db_override,
                dry_run=dry,
                limit=args.limit,
                domain_filter=args.domain,
            )
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.rollback_created:
        dry = not args.apply or args.dry_run
        try:
            res = rollback_created(agenda_db=db_override, dry_run=dry)
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    st = get_agenda_status(agenda_db=db_override)
    if args.json:
        print(json.dumps(st, indent=2, ensure_ascii=False))
    else:
        _print_status_summary(st)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
