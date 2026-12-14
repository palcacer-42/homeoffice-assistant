"""`ho doctor` — fast, offline-safe self-audit for HomeOffice Assistant."""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import subprocess
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from . import office_db as odb
from .db import Database
from .spine import mirror_errors
from .term import BOLD, CYAN, DIM, GREEN, RED, YELLOW, _c


def _parse_iso_utc(ts: str) -> datetime | None:
    if not ts:
        return None
    try:
        if ts.endswith("Z"):
            return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _resolve_office_db(cfg: dict[str, Any], db: Database) -> Path:
    explicit = (cfg.get("office") or {}).get("db_path")
    if explicit:
        return Path(str(explicit)).expanduser()
    return Path(db.office_db_path)


def _check_sqlite_quick(path: Path) -> tuple[bool, str]:
    if not path.is_file():
        return True, "not created yet"
    try:
        conn = sqlite3.connect(str(path), timeout=5)
        try:
            res = [r[0] for r in conn.execute("PRAGMA quick_check").fetchall()]
        finally:
            conn.close()
        ok = res == ["ok"]
        return ok, ("ok" if ok else "; ".join(str(x) for x in res[:3]))
    except sqlite3.Error as exc:
        return False, f"sqlite error: {exc}"


def _scan_overdue_handoffs(shared_dir: str, today_iso: str) -> list[str]:
    if not shared_dir:
        return []
    inbox = Path(shared_dir) / "INBOX"
    if not inbox.is_dir():
        return []
    overdue: list[str] = []
    for f in sorted(inbox.glob("*.md")):
        if f.name.endswith("-reply.md"):
            continue
        try:
            head = f.read_text(encoding="utf-8", errors="ignore")[:1200]
        except OSError:
            continue
        m_status = re.search(r"(?m)^status:\s*([a-zA-Z_-]+)\s*$", head)
        if not m_status or m_status.group(1).lower() != "open":
            continue
        m_due = re.search(r"(?m)^due:\s*(\d{4}-\d{2}-\d{2})\s*$", head)
        due = m_due.group(1) if m_due else (f.name[:10] if re.match(r"^\d{4}-\d{2}-\d{2}", f.name) else "")
        if due and due < today_iso:
            overdue.append(f"{f.name} (due {due})")
    return overdue


def run_doctor(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    """Run all offline health checks (<1s) and return a structured report."""
    today_iso = date.today().isoformat()
    checks: list[dict[str, Any]] = []

    def add_check(name: str, status: str, summary: str, details: Any = None, fix: str = "") -> None:
        entry: dict[str, Any] = {"name": name, "status": status, "summary": summary}
        if details is not None:
            entry["details"] = details
        if fix:
            entry["fix"] = fix
        checks.append(entry)

    # 1. SQLite integrity (homeoffice.db + office.db)
    ho_ok, ho_msg = _check_sqlite_quick(db.path)
    office_path = _resolve_office_db(cfg, db)
    off_ok, off_msg = _check_sqlite_quick(office_path)
    if ho_ok and off_ok:
        add_check(
            "sqlite_integrity",
            "ok",
            f"homeoffice.db ({ho_msg}) · office.db ({off_msg})",
            {"homeoffice_db": str(db.path), "office_db": str(office_path)},
        )
    else:
        add_check(
            "sqlite_integrity",
            "error",
            f"SQLite quick_check failed: homeoffice.db={ho_msg}, office.db={off_msg}",
            fix="Stop writers and inspect DB backup before writing further.",
        )

    # 2. Spine write-through & parity
    m_errs, m_last = mirror_errors(db.mirror_log_path)
    parity_issues: list[str] = []
    if office_path.is_file() and off_ok:
        conn = odb.connect(str(office_path))
        try:
            total_entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            if total_entities > 0:
                ho_tasks = db.conn.execute("SELECT COUNT(*) FROM office_tasks").fetchone()[0]
                sp_tasks = conn.execute("SELECT COUNT(*) FROM entities WHERE kind = 'task'").fetchone()[0]
                ho_items = db.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                sp_leads = conn.execute("SELECT COUNT(*) FROM entities WHERE kind = 'lead'").fetchone()[0]
                if ho_tasks != sp_tasks:
                    parity_issues.append(f"tasks: homeoffice.db={ho_tasks} vs office.db={sp_tasks}")
                if ho_items != sp_leads:
                    parity_issues.append(f"leads: homeoffice.db={ho_items} vs office.db={sp_leads}")
        finally:
            conn.close()

    if m_errs or parity_issues:
        parts = []
        if m_errs:
            parts.append(f"{m_errs} mirror error(s) (last: {m_last[:90]})")
        if parity_issues:
            parts.append("drift: " + ", ".join(parity_issues))
        add_check(
            "spine_parity",
            "warn",
            " · ".join(parts),
            fix="Run `ho office migrate all` (or `migrate leads`) to converge spine and inspect mirror-errors.log.",
        )
    else:
        spine_note = "converged, 0 mirror errors" if office_path.is_file() else "office.db not initialized yet (0 mirror errors)"
        add_check("spine_parity", "ok", spine_note)

    # 3. Collector freshness & silent/failing sources
    last_collect = db.conn.execute(
        "SELECT finished_at, stats_json FROM runs WHERE command = 'collect' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    seen_sources = {r[0] for r in db.conn.execute("SELECT DISTINCT source FROM items").fetchall()}
    seen_snaps = {r[0] for r in db.conn.execute("SELECT DISTINCT source_name FROM page_snapshots").fetchall()}
    known = seen_sources | seen_snaps

    silent_sources: list[str] = []
    sources_cfg = cfg.get("sources") or {}
    for feed in sources_cfg.get("rss_feeds") or []:
        if feed.get("enabled") and feed.get("name") and feed["name"] not in known:
            silent_sources.append(f"rss:{feed['name']}")
    for watcher in sources_cfg.get("html_watchers") or []:
        if watcher.get("enabled") and watcher.get("name") and watcher["name"] not in known:
            silent_sources.append(f"html:{watcher['name']}")

    collect_errors: list[str] = []
    stale_hours: float | None = None
    if last_collect:
        dt = _parse_iso_utc(last_collect["finished_at"])
        if dt:
            stale_hours = round((datetime.now(timezone.utc) - dt).total_seconds() / 3600.0, 1)
        try:
            st = json.loads(last_collect["stats_json"] or "{}")
            for desk_key in ("academic", "agency"):
                for err in (st.get(desk_key) or {}).get("errors") or []:
                    collect_errors.append(f"{desk_key}: {str(err)[:90]}")
        except json.JSONDecodeError:
            pass

    total_items = db.conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    if last_collect is None and total_items == 0:
        add_check("collector_health", "warn", "No collect runs recorded yet", fix="Run `ho collect` or check `systemctl list-timers 'homeoffice*'`.")
    elif collect_errors or (stale_hours is not None and stale_hours > 14.0) or (total_items > 0 and silent_sources):
        warns = []
        if stale_hours is not None and stale_hours > 14.0:
            warns.append(f"last collect {stale_hours}h ago (>14h)")
        if collect_errors:
            warns.append(f"{len(collect_errors)} fetch error(s) in last run")
        if total_items > 0 and silent_sources:
            warns.append(f"0 items/snapshots ever from: {', '.join(silent_sources)}")
        add_check(
            "collector_health",
            "warn",
            " · ".join(warns),
            details={"errors": collect_errors, "silent_sources": silent_sources},
            fix="Verify failing URLs or run `ho collect` manually to inspect error output.",
        )
    else:
        age_txt = f"{stale_hours}h ago" if stale_hours is not None else "ok"
        add_check("collector_health", "ok", f"last collect {age_txt} · 0 source errors")

    # 4. AI queue dead-letters (exhausted 3 attempts)
    dead_ai = db.conn.execute(
        "SELECT COUNT(*) FROM items WHERE ai_status = 'error' AND ai_attempts >= 3 AND user_state != 'dismissed'"
    ).fetchone()[0]
    if dead_ai:
        add_check(
            "ai_dead_letter",
            "warn",
            f"{dead_ai} item(s) stuck in ai_status='error' (attempts>=3)",
            fix="Inspect `ai_error` in items or dismiss noisy items in `ho tui`.",
        )
    else:
        pending_ai = db.summary_counts()["pending_ai"]
        add_check("ai_dead_letter", "ok", f"0 dead-letter items ({pending_ai} queued for local AI muscle)")

    # 5. Office agent shift log health
    out_dir = Path(cfg.get("output_dir") or "")
    shift_log = out_dir / "office" / "SHIFT-LOG.md"
    if shift_log.is_file():
        lines = [
            ln.strip()
            for ln in shift_log.read_text(encoding="utf-8", errors="ignore").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        ]
        recent = lines[-10:]
        fallbacks = sum(1 for ln in recent if "fallback" in ln.lower())
        no_summary = sum(1 for ln in recent if "(no SUMMARY block)" in ln)
        failures = sum(1 for ln in recent if any(tok in ln.lower() for tok in ("\tfail", " error", "status=fail", "exit=")) and "exit=0" not in ln.lower())
        if failures or fallbacks >= 3 or no_summary >= 4:
            add_check(
                "office_shifts",
                "warn",
                f"last {len(recent)} shifts: {failures} failure(s), {fallbacks} model fallback(s), {no_summary} no-summary run(s)",
                details={"last_line": recent[-1] if recent else ""},
                fix="Check `HOMEOFFICE/office/SHIFT-LOG.md` and `journalctl -u homeoffice-agent-shift`.",
            )
        else:
            last_ln = recent[-1][:85] if recent else "empty"
            add_check("office_shifts", "ok", f"last {len(recent)} shifts clean ({fallbacks} fallbacks, {no_summary} no-summary) · latest: {last_ln}")
    else:
        add_check("office_shifts", "ok", "SHIFT-LOG.md not present on this machine/env")

    # 6. Waiting-For follow-ups due & overdue INBOX handoffs
    due_waiting = db.list_waiting_tasks(due_on_or_before=today_iso)
    all_waiting = db.list_waiting_tasks()
    overdue_handoffs = _scan_overdue_handoffs(cfg.get("brain_shared_dir", ""), today_iso)
    if due_waiting or overdue_handoffs:
        bits = []
        if due_waiting:
            bits.append(f"{len(due_waiting)} Waiting-For follow-up(s) due")
        if overdue_handoffs:
            bits.append(f"{len(overdue_handoffs)} overdue open INBOX handoff(s)")
        add_check(
            "waiting_and_inbox",
            "warn",
            " · ".join(bits),
            details={
                "due_waiting": [f"T#{t['id']} [{t['project']}] {t['title']} (on {t.get('waiting_on') or '?'}, due {t['due_date']})" for t in due_waiting],
                "overdue_handoffs": overdue_handoffs,
            },
            fix="Review `ho task list --waiting` and `SHARED/INBOX/`.",
        )
    else:
        add_check(
            "waiting_and_inbox",
            "ok",
            f"0 overdue handoffs · {len(all_waiting)} active Waiting-For item(s) (0 due today)",
        )

    # 7. Timers actually armed. A timer with a malformed OnCalendar is *enabled*
    #    and *loaded* yet never elapses (`NEXT = -`) and reports no failure at all —
    #    that silently killed the morning shift and the mail import on 2026-12-12.
    #    This check is the tripwire: every enabled unit must be active AND have a
    #    next elapse.
    if shutil.which("systemctl"):
        try:
            files = subprocess.run(
                ["systemctl", "list-unit-files", "homeoffice*.timer",
                 "--state=enabled", "--no-legend"],
                capture_output=True, text=True, timeout=8,
            ).stdout
            units = [ln.split()[0] for ln in files.splitlines() if ln.strip()]
            broken: list[str] = []
            armed: list[str] = []
            for unit in units:
                nxt = subprocess.run(
                    ["systemctl", "show", unit, "-p", "NextElapseUSecRealtime", "--value"],
                    capture_output=True, text=True, timeout=8,
                ).stdout.strip()
                act = subprocess.run(
                    ["systemctl", "is-active", unit],
                    capture_output=True, text=True, timeout=8,
                ).stdout.strip()
                if act == "active" and nxt:
                    armed.append(f"{unit} → {nxt}")
                elif _service_running_for(unit):
                    # Un timer cuyo servicio está EN MARCHA no tiene NEXT todavía:
                    # systemd re-arma al terminar. No es un OnCalendar roto (falso
                    # positivo que abortaba `deploy-pi.sh` cada noche a las 22:30,
                    # justo cuando corre el turno de research de 45 min).
                    armed.append(f"{unit} → servicio en marcha, re-arma al terminar")
                else:
                    broken.append(f"{unit} (active={act or '?'}, next={nxt or 'none'})")
            if broken:
                add_check(
                    "timers_armed", "error",
                    f"{len(broken)} enabled timer(s) will never fire: {', '.join(b.split(' ')[0] for b in broken)}",
                    details=broken,
                    fix="A timer that is enabled but has no NEXT usually has a malformed "
                        "OnCalendar (mixed comma lists, missing seconds). Check "
                        "`systemctl status <unit>` and the OnCalendar in "
                        "configs/nix/nixos-pi/*.nix, then rebuild.",
                )
            elif armed:
                add_check("timers_armed", "ok", f"{len(armed)} timer(s) armed with a next elapse")
            else:
                add_check("timers_armed", "ok", "no homeoffice timers on this machine (not the Pi)")
        except (subprocess.SubprocessError, OSError):
            add_check("timers_armed", "ok", "systemctl unavailable — skipped (not the Pi)")

    warnings = sum(1 for c in checks if c["status"] == "warn")
    errors = sum(1 for c in checks if c["status"] == "error")
    return {
        "ok": errors == 0,
        "warnings": warnings,
        "errors": errors,
        "checked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "checks": checks,
    }


def _service_running_for(timer_unit: str) -> bool:
    """¿El .service que dispara este timer está activo ahora mismo?"""
    service = timer_unit[:-len(".timer")] + ".service" if timer_unit.endswith(".timer") else ""
    if not service:
        return False
    try:
        state = subprocess.run(
            ["systemctl", "show", service, "-p", "ActiveState", "--value"],
            capture_output=True, text=True, timeout=8,
        ).stdout.strip()
    except (subprocess.SubprocessError, OSError):
        return False
    return state in ("active", "activating", "reloading")


def render_doctor_report(report: dict[str, Any]) -> str:
    badge = (
        _c(RED, "ERRORS FOUND")
        if report["errors"]
        else (_c(YELLOW, f"OK ({report['warnings']} warning(s))") if report["warnings"] else _c(GREEN, "ALL GREEN"))
    )
    lines = [
        _c(BOLD, f"━━━ HOMEOFFICE DOCTOR · {badge} ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
    ]
    icons = {
        "ok": _c(GREEN, "✓"),
        "warn": _c(YELLOW, "⚠"),
        "error": _c(RED, "✗"),
    }
    for chk in report["checks"]:
        icon = icons.get(chk["status"], "·")
        label = _c(CYAN, f"{chk['name']:18s}")
        lines.append(f"  {icon} {label} {chk['summary']}")
        if chk.get("fix"):
            lines.append(_c(DIM, f"                       → {chk['fix']}"))
    return "\n".join(lines)
