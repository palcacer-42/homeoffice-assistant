"""Command-line entry point for HomeOffice Assistant (terminal-first, local-first)."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

from .ai import check_muscle, triage_item
from .chat import ask as chat_ask, history as chat_history
from .dev import collect_dev_status, render_dev_report, write_repo_snapshot
from .doctor import render_doctor_report, run_doctor
from .office import (
    cmd_inbox as office_inbox,
    cmd_migrate as office_migrate,
    cmd_op as office_op,
    cmd_projects as office_projects,
    cmd_status as office_status,
)
from .config import load_config
from .db import Database, utc_now
from .desks.academic import collect_academic_desk
from .desks.agency import collect_agency_desk
from .desks.briefing import generate_briefing
from .notify import send_telegram
from .newsletter import build_newsletter
from .doc import cmd_find as doc_find, cmd_open as doc_open, cmd_show as doc_show, cmd_sync as doc_sync
from .afam import cmd_status as afam_status, cmd_rows as afam_rows, cmd_report as afam_report
from .contacts import cmd_contacts
from .term import render_item_detail, render_item_list, render_terminal_brief
from .tui import launch_tui
from .web import serve_dashboard


def render_notes(notes: list[dict[str, Any]]) -> str:
    """Texto plano de un hilo de anotaciones (CLI, `--watch` y tests comparten esto)."""
    out: list[str] = []
    for n in notes:
        head = f"T#{n['task_id']}"
        if n.get("task_title"):
            head += f" [{n.get('task_project') or ''}] {str(n['task_title'])[:60]}"
        out.append(f"{head}  ·  {n['created_at']}  ·  {n.get('author') or '—'}")
        for line in str(n.get("body") or "").splitlines():
            out.append(f"    {line}")
    return "\n".join(out)


def render_stale(rows: list[dict[str, Any]], *, days: int = 30, today: date | None = None) -> str:
    """Propuesta semanal: qué tareas abiertas llevan días sin que nadie las mire."""
    if not rows:
        unit = "día" if int(days) == 1 else "días"
        return f"Nada que cerrar: ninguna tarea abierta tiene una anotación de más de {days} {unit}."
    day = today or date.today()
    unit = "día" if int(days) == 1 else "días"
    out = [f"Propuesta: {len(rows)} tarea(s) abiertas con la última nota de más de {days} {unit}."]
    for r in rows:
        stamp = str(r.get("last_note_at") or "")[:10]
        try:
            age = (day - date.fromisoformat(stamp)).days
        except ValueError:
            age = None
        age_lbl = f"hace {age} d" if age is not None else "?"
        out.append(
            f"  T#{r['id']} [{r.get('project') or 'General'}] {str(r.get('title') or '')[:70]}"
            f"  ·  última nota {stamp} ({age_lbl})"
        )
        out.append(f"       → {str(r.get('last_note_body') or '')[:120]}")
    out.append("")
    out.append("Para cada una, una línea basta: ciérrala (x) o anota por qué sigue (`ho task note <id> \"...\"`).")
    return "\n".join(out)


def _watch_notes(db: Database, task_id: int | None, recent: int, interval: int) -> int:
    """`ho task notes --watch`: repinta sólo cuando cambia el hilo. Ctrl-C sale limpio."""
    import time

    interval = max(1, int(interval))
    last = None
    arrow = "\x1b[2J\x1b[H"
    try:
        while True:
            notes = (
                db.list_task_notes(task_id)
                if task_id is not None
                else db.recent_task_notes(recent)
            )
            body = render_notes(notes) or "Sin anotaciones todavía."
            scope = f"T#{task_id}" if task_id is not None else f"últimas {recent}"
            screen = (
                f"HOME OFFICE · anotaciones ({scope}) · {utc_now()} · refresco {interval}s · Ctrl-C sale\n"
                + "─" * 78
                + "\n"
                + body
                + "\n"
            )
            if body != last:  # sólo repintamos si cambió el hilo, no cada segundo
                sys.stdout.write(arrow + screen)
                sys.stdout.flush()
                last = body
            time.sleep(interval)
    except KeyboardInterrupt:
        sys.stdout.write("\n")
        sys.stdout.flush()
        return 0


def _default_author() -> str:
    """Who is annotating: `user@host`, so a note always says where it came from."""
    import getpass
    import socket

    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001 - a note must not fail because of the environment
        user = "homeoffice"
    try:
        host = socket.gethostname().split(".")[0]
    except Exception:  # noqa: BLE001
        host = ""
    return f"{user}@{host}" if host else user


def cmd_collect(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    started = utc_now()
    acad = collect_academic_desk(cfg, db)
    agency = collect_agency_desk(cfg, db)
    stats = {
        "academic": acad,
        "agency": agency,
        "total_added": acad["added"] + agency["added"],
    }
    db.log_run("collect", started, "none", stats)
    return stats


def cmd_triage(cfg: dict[str, Any], db: Database, force: bool = False, limit: int | None = None) -> dict[str, Any]:
    started = utc_now()
    muscle = check_muscle(cfg)
    if not force and not muscle.get("muscle_online"):
        pending = len(db.fetch_pending_ai(limit=200))
        res = {
            "skipped": True,
            "reason": "local AI muscle offline (Mac oMLX / Ryzen asleep); items stay queued in SQLite",
            "pending": pending,
            "muscle": muscle,
        }
        db.log_run("triage", started, "offline", res)
        return res

    max_items = limit or int(cfg["ai_gateway"].get("max_items_per_run", 25))
    queue = db.fetch_pending_ai(limit=max_items)
    processed = 0
    errors = 0
    for item in queue:
        try:
            result = triage_item(cfg, item)
            db.save_ai_result(item["id"], result)
            processed += 1
        except Exception as exc:
            db.mark_ai_error(item["id"], str(exc))
            errors += 1

    muscle_label = ",".join(muscle.get("preferred_chat") or muscle.get("active_chat") or ["forced"])
    res = {"skipped": False, "processed": processed, "errors": errors, "muscle_used": muscle_label}
    if processed > 0:
        brief = generate_briefing(cfg, db, muscle)
        res["briefing_refreshed"] = brief["briefing_path"]
    db.log_run("triage", started, muscle_label, res)
    return res


def cmd_digest(cfg: dict[str, Any], db: Database, send_tg: bool = False) -> dict[str, Any]:
    started = utc_now()
    muscle = check_muscle(cfg)
    brief = generate_briefing(cfg, db, muscle)
    # Deterministic and LLM-free: the morning newsletter must exist even when the
    # local muscle is asleep. Never let a failure here break the briefing.
    try:
        news = build_newsletter(cfg, db)
    except Exception as exc:  # noqa: BLE001 — the briefing is the primary artifact
        news = {"error": f"{type(exc).__name__}: {exc}"}
    tg = (
        send_telegram(cfg, brief["telegram_text"])
        if (send_tg and cfg["telegram"].get("enabled", False) and cfg["telegram"].get("digest_alerts", False))
        else {"sent": False, "reason": "disabled (terminal-first mode)"}
    )
    # Learning loop housekeeping: refresh the markdown views from office.db so the
    # ledger/LESSONS/CALIBRATION caught up with the day's reviews. Never fatal.
    try:
        from . import learn
        from . import office_db as odb

        lconn = odb.connect(odb.db_path(cfg))
        try:
            learn.distill(lconn)
            learn_files = [
                str(learn.write_ledger(cfg, lconn)),
                str(learn.write_lessons(cfg, lconn)),
                str(learn.write_calibration(cfg, lconn, cfg.get("db_path", ""))),
            ]
        finally:
            lconn.close()
        learning = {"files": learn_files}
    except Exception as exc:  # noqa: BLE001 — the briefing is the primary artifact
        learning = {"error": f"{type(exc).__name__}: {exc}"}
    res = {
        **{k: v for k, v in brief.items() if k != "telegram_text"},
        "telegram": tg,
        "newsletter": news,
        "learning": learning,
    }
    db.log_run("digest", started, "none", res)
    return res


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ho",
        description="HomeOffice Assistant — Local-first Hybrid Pi + Mac oMLX / Ryzen Secretary",
    )
    parser.add_argument("--config", help="Path to config.json")
    parser.add_argument("--json", action="store_true", help="Machine-readable JSON output")
    sub = parser.add_subparsers(dest="command")

    # Terminal-first interactive commands
    sub.add_parser("tui", help="Launch interactive keyboard-driven terminal cockpit")
    sub.add_parser("ui", help="Alias for tui")
    sub.add_parser("desk", help="Alias for tui")
    sub.add_parser("brief", help="Print colorized terminal briefing (default when piped / no TTY)")
    p_update = sub.add_parser("update", help="Collect fresh sources, triage via Mac oMLX/Ryzen if up, write Brain briefing, and display")
    p_update.add_argument("--limit", type=int, default=12, help="Max items to AI-triage during interactive update")
    p_update.add_argument("--no-ai", action="store_true", help="Skip AI triage (fast collect + brief only)")

    p_list = sub.add_parser("list", help="List collected items")
    p_list.add_argument("--desk", choices=["academic", "agency"], default=None)
    p_list.add_argument("--all", action="store_true", help="Include dismissed items")
    p_list.add_argument("--limit", type=int, default=30)

    p_show = sub.add_parser("show", help="Show full details of an item by ID")
    p_show.add_argument("item_id", type=int)

    p_today = sub.add_parser("today", help="Today page: the office agent's TODO list + the decisions for Alex")
    p_today.add_argument("--date", help="YYYY-MM-DD (default: today, else the newest TODO page)")
    p_today.add_argument("--tick", type=int, default=None, help="Toggle checkbox row N (0-based, file order)")

    p_mail = sub.add_parser("mail", help="Read-only Gmail triage: threads -> items (desk=mail)")
    p_mail.add_argument("--days", type=int, default=14, help="Look-back window in days (default 14, use 90 for a backfill)")
    p_mail.add_argument("--cap", type=int, default=600, help="Max messages to fetch (default 600)")
    p_mail.add_argument("--refresh", action="store_true", help="Ignore the local metadata cache")
    p_mail.add_argument("--waiting-tasks", action="store_true",
                        help="Also create Waiting-For task rows for threads awaiting an answer")
    p_mail.add_argument("--dry-run", action="store_true", help="Fetch + classify, print counters, write nothing")
    p_mail.add_argument("--out", default="", help="Also write the digest markdown here (Brain path on the Mac)")
    p_mail.add_argument("--sidecar", default="", help="Sidecar JSON path (default: --out with .json)")
    p_mail.add_argument("--import", dest="import_file", default="", help="Import a sidecar JSON into the item list (Pi side)")
    p_mail.add_argument("--import-latest", action="store_true",
                        help="Import the newest MAIL-*.json from the Brain mail dir (Pi side)")

    for act in ("star", "approve", "dismiss", "applied"):
        pa = sub.add_parser(act, help=f"Mark item as {act}")
        pa.add_argument("item_id", type=int)

    # Background / timer commands
    sub.add_parser("collect", help="Run Desk 1 + Desk 2 collectors (no LLM, 24/7 safe on Pi)")
    p_triage = sub.add_parser("triage", help="Drain pending AI queue via ai-gateway when Mac oMLX/Ryzen is online")
    p_triage.add_argument("--force", action="store_true", help="Run even if preferred muscle is offline")
    p_triage.add_argument("--limit", type=int, default=None, help="Max items to triage in this run")

    p_digest = sub.add_parser("digest", help="Write Brain Markdown briefings (SHARED/HOMEOFFICE/)")
    p_digest.add_argument("--telegram", action="store_true", help="Opt-in Telegram delivery (off by default)")

    p_news = sub.add_parser("newsletter", help="Morning newsletter: today's plan + yesterday's wins (no LLM)")
    p_news.add_argument("--date", help="YYYY-MM-DD (default: today)")
    p_news.add_argument("--no-write", action="store_true", help="Print only, do not write the file")

    p_run = sub.add_parser("run", help="Headless full cycle: collect -> triage (if muscle up) -> digest")
    p_run.add_argument("--limit", type=int, default=None)

    sub.add_parser("status", help="Show SQLite counts and ai-gateway muscle health")
    sub.add_parser("doctor", help="Run fast offline self-audit (DB integrity, spine parity, silent sources, shifts)")
    p_dev = sub.add_parser("dev", help="Software development, coding repositories, and server fleet health")
    p_dev.add_argument("--snapshot", action="store_true", help="Capture local git repo metadata into HOMEOFFICE/dev-repos-snapshot.json")
    sub.add_parser("serve", help="Run optional lightweight web dashboard (:4003)")

    p_task = sub.add_parser("task", help="Manage personal office tasks and Waiting-For follow-ups")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)
    pt_add = task_sub.add_parser("add")
    pt_add.add_argument("title")
    pt_add.add_argument("--project", default="General")
    pt_add.add_argument("--due", default="")
    pt_add.add_argument("--priority", default="normal", choices=["urgent", "high", "normal", "low"])
    pt_add.add_argument(
        "--key",
        default="",
        help="Idempotency key (e.g. afam002-rovigo): reuses an existing open/waiting task instead of duplicating it",
    )
    pt_add.add_argument(
        "--notes",
        default="",
        help="Working pointer for the task: handoff path, URL, or next step (the TUI/pi read this)",
    )
    pt_add.add_argument(
        "--owner",
        default="",
        help="Quién la tiene (pi@workstation, office-agent, Alex…). Sustituye al viejo '[~] claimed by' de TASKS.md",
    )
    pt_list = task_sub.add_parser("list")
    pt_list.add_argument("--waiting", action="store_true", help="List only Waiting-For items")
    pt_list.add_argument("--all", action="store_true", help="List both open tasks and all Waiting-For items")
    pt_done = task_sub.add_parser("done")
    pt_done.add_argument("task_id", type=int)
    pt_wait = task_sub.add_parser("wait", help="Park a task in Waiting-For state until a follow-up date")
    pt_wait.add_argument("task_id", type=int)
    pt_wait.add_argument("--on", dest="waiting_on", default="", help="Person/institution you are waiting on (e.g. 'Anna')")
    pt_wait.add_argument("--until", dest="until_date", default=None, help="Follow-up date YYYY-MM-DD (sets due_date)")
    pt_owner = task_sub.add_parser("owner", help="Quién tiene la tarea (vacío = devolverla al pozo común)")
    pt_owner.add_argument("task_id", type=int)
    pt_owner.add_argument("who", nargs="?", default="")
    pt_reopen = task_sub.add_parser("reopen", help="Move a waiting or completed task back to open")
    pt_reopen.add_argument("task_id", type=int)
    pt_edit = task_sub.add_parser("edit", help="Change title/project/due/priority/notes of an open task")
    pt_edit.add_argument("task_id", type=int)
    pt_edit.add_argument("--title", default=None)
    pt_edit.add_argument("--project", default=None)
    pt_edit.add_argument("--due", default=None)
    pt_edit.add_argument("--priority", default=None, choices=["urgent", "high", "normal", "low"])
    pt_edit.add_argument("--notes", default=None)

    pt_note = task_sub.add_parser("note", help="Anotar/comentar una tarea (append-only, con autor y fecha)")
    pt_note.add_argument("task_id", type=int)
    pt_note.add_argument("text", nargs="+", help="El comentario. Se puede llamar muchas veces: no borra las anteriores")
    pt_note.add_argument("--author", default="", help="Quién anota (por defecto: usuario@máquina)")
    pt_notes = task_sub.add_parser("notes", help="Leer las anotaciones de una tarea (o las últimas de todas)")
    pt_notes.add_argument("task_id", type=int, nargs="?", default=None)
    pt_notes.add_argument("--recent", type=int, default=0, help="Sin id: las N anotaciones más recientes de cualquier tarea")
    pt_notes.add_argument(
        "--watch", nargs="?", const=5, type=int, default=0, metavar="SEGUNDOS",
        help="Refrescar en vivo cada N s (por defecto 5) hasta Ctrl-C: para dejar la columna abierta",
    )
    pt_stale = task_sub.add_parser(
        "stale", help="Propuesta semanal: tareas abiertas cuya última anotación tiene más de N días"
    )
    pt_stale.add_argument("--days", type=int, default=30)

    p_view = sub.add_parser("view", help="Page a file read-only (what a Rex viewer pane runs)")
    p_view.add_argument("path")
    p_view.add_argument("--cat", action="store_true", help="Print instead of paging")
    p_view.add_argument("--line", type=int, default=0, help="Highlight/jump to line N")

    p_pidoc = sub.add_parser(
        "pi-doc", help="Abrir pi con el documento del visor en contexto (lee $HO_DOC si no das ruta)"
    )
    p_pidoc.add_argument("path", nargs="?", default="", help="Documento (por defecto: $HO_DOC, el visor que acabas de cerrar)")
    p_pidoc.add_argument("--dry-run", action="store_true", help="Solo escribir el AGENTS.md y decir qué se lanzaría")

    # TASKS.md del brain: lo que los agentes dejaron abierto, con su edad
    p_brain = sub.add_parser(
        "brain",
        help="Tareas del brain (SHARED/TASKS.md): abiertas, antigüedad y marcado",
    )
    brain_sub = p_brain.add_subparsers(dest="brain_cmd")
    br_ls = brain_sub.add_parser("list", help="Ítems abiertos, los más viejos primero")
    br_ls.add_argument("--stale", action="store_true", help="Solo los de secciones de más de 14 días")
    br_ls.add_argument("--json", action="store_true")
    br_done = brain_sub.add_parser("done", help="Marcar [x] una línea de TASKS.md")
    br_done.add_argument("line", type=int)

    # BTEB / Aperto: propuestas de clasificación y marca manual
    p_prj = sub.add_parser(
        "project",
        help="Clasificar filas de agencia: BTEB · Aperto · ambos · sector (pendiente/propose/approve)",
    )
    prj_sub = p_prj.add_subparsers(dest="project_cmd")
    prj_ls = prj_sub.add_parser("pending", help="Filas de agencia sin proyecto + propuestas esperando")
    prj_ls.add_argument("--json", action="store_true")
    prj_set = prj_sub.add_parser("set", help="Marca el proyecto a mano (equivale a `c` en el cockpit)")
    prj_set.add_argument("item_id", type=int)
    prj_set.add_argument("project", help="bteb · aperto · both · none · auto")
    prj_prop = prj_sub.add_parser("propose", help="Proponer un proyecto SIN aplicarlo (libro de aprendizaje)")
    prj_prop.add_argument("item_id", type=int)
    prj_prop.add_argument("project", help="bteb · aperto · both · none")
    prj_prop.add_argument("--reason", default="")
    prj_prop.add_argument("--by", default="ho")
    prj_ok = prj_sub.add_parser("approve", help="Aprobar una propuesta y aplicar la clasificación")
    prj_ok.add_argument("ref")
    prj_ok.add_argument("--reason", default="")
    prj_ok.add_argument("--reviewer", default="")
    prj_no = prj_sub.add_parser("reject", help="Rechazar una propuesta")
    prj_no.add_argument("ref")
    prj_no.add_argument("--reason", default="")

    # Document corpora (live on the Ryzen; reached over Tailscale SSH)
    p_doc = sub.add_parser("doc", help="Search the document corpora that live on the Ryzen")
    doc_sub = p_doc.add_subparsers(dest="doc_cmd", required=True)
    pd_find = doc_sub.add_parser("find", help="Hybrid search (meta + summary + chunks) over the Paperless corpus")
    pd_find.add_argument("query")
    pd_find.add_argument("-n", "--top", type=int, default=5)
    pd_find.add_argument("--tag", action="append", default=None)
    pd_find.add_argument("--correspondent", action="append", default=None)
    pd_find.add_argument("--type", dest="doc_type", default=None)
    pd_find.add_argument("--year", action="append", default=None)
    pd_find.add_argument("--after", default="")
    pd_find.add_argument("--before", default="")
    pd_show = doc_sub.add_parser("show", help="One document: metadata + first page text (needs paperless_id)")
    pd_show.add_argument("ident")
    pd_show.add_argument("--page", type=int, default=0)
    pd_open = doc_sub.add_parser("open", help="Print the Paperless URL for a document")
    pd_open.add_argument("ident")
    pd_sync = doc_sub.add_parser("sync", help="Trigger the existing paperless-rag-sync timer unit")
    pd_sync.add_argument("--wait", action="store_true", help="Wait for the run and print its tail")

    # AFAM titles database (lives on the Mac where the single-writer worker runs)
    p_afam = sub.add_parser("afam", help="AFAM titles: proven vs potential score, rows, report")
    afam_sub = p_afam.add_subparsers(dest="afam_cmd")
    afam_sub.add_parser("status", help="Score summary: proven vs potential, counts, flags")
    pa_rows = afam_sub.add_parser("rows", help="Title rows with points and source class")
    pa_rows.add_argument("--cat", default="all",
                         choices=["all", "studio", "servizio", "artistico", "professionale"])
    pa_rows.add_argument("-n", "--limit", type=int, default=15)
    pa_rep = afam_sub.add_parser("report", help="Locate (or fetch) report.md from the Mac")
    pa_rep.add_argument("--fetch", default="", help="Copy destination, e.g. ~/afam-report.md")
    afam_sub.add_parser("tui", help="Full browser: titles, evidence documents, quotes, flags")

    # The office spine: every domain in one database
    p_off = sub.add_parser("office", help="Single-spine office: projects, migrate, inbox")
    off_sub = p_off.add_subparsers(dest="office_cmd")
    off_sub.add_parser("status", help="Entities per project/kind/status")
    off_sub.add_parser("projects", help="Registered projects and their policies")
    po_inbox = off_sub.add_parser("inbox", help="One queue across all domains")
    po_inbox.add_argument("-n", "--limit", type=int, default=25)
    po_mig = off_sub.add_parser("migrate", help="Import tasks/leads/AFAM titles into the spine")
    po_mig.add_argument("which", nargs="?", default="all",
                        choices=["all", "projects", "tasks", "leads", "afam"])
    po_mig.add_argument("--homeoffice-db", default="")
    po_chat = off_sub.add_parser("chat", help="Talk to pi (cloud model) from the office")
    po_chat.add_argument("message", nargs="?", default="", help="Empty = show history")
    po_chat.add_argument("--thread", default="office")
    po_chat.add_argument("--history", type=int, default=40)
    po_op = off_sub.add_parser("op", help="Cola de operaciones (escritor único) con cortafuegos")
    op_sub = po_op.add_subparsers(dest="op_cmd")
    po_op_list = op_sub.add_parser("list", help="Listar operaciones")
    po_op_list.add_argument("--status", default="")
    po_op_add = op_sub.add_parser("add", help="Encolar una operación")
    po_op_add.add_argument("--project", required=True)
    po_op_add.add_argument("--action", required=True, choices=["set_status", "set_notes", "mark_verified", "merge_duplicate"])
    po_op_add.add_argument("--target", dest="target_uid", required=True)
    po_op_add.add_argument("--args", dest="args_json", default="{}")
    op_sub.add_parser("apply", help="Aplicar operaciones pendientes")

    # Learning loop: the secretary in training (ledger, rules, calibration, source guard)
    p_learn = sub.add_parser(
        "learn",
        help="Learning loop: ledger of proposals+edits, distilled rules, calibration, source verification",
    )
    learn_sub = p_learn.add_subparsers(dest="learn_cmd")
    learn_sub.add_parser("status", help="Ledger + rules + source-check headline")
    ln_prop = learn_sub.add_parser("propose", help="Register a proposal BEFORE the human review")
    ln_prop.add_argument("--kind", required=True, choices=["lead", "pitch", "source", "rule", "plan", "reply"])
    ln_prop.add_argument("--subject", required=True)
    ln_prop.add_argument("--from", dest="from_file", required=True, help="File with the proposal text ('-' = stdin)")
    ln_prop.add_argument("--project", default="personal")
    ln_prop.add_argument("--target", default="", help="Spine entity uid this is about")
    ln_prop.add_argument("--confidence", default="hypothesis", choices=["hypothesis", "verified", "corroborated"])
    ln_prop.add_argument("--by", default="ho", help="Who proposed it (ho, office-agent, pi, ...)")
    ln_rev = learn_sub.add_parser("review", help="Record the human's verdict (and the diff)")
    ln_rev.add_argument("ref", help="proposal id or uid")
    ln_rev.add_argument("--verdict", required=True, choices=["approved", "edited", "rejected", "expired"])
    ln_rev.add_argument("--final", default="", help="File with the human's final text ('-' = stdin)")
    ln_rev.add_argument("--reason", default="")
    ln_rev.add_argument("--reviewer", default="")
    ln_out = learn_sub.add_parser("outcome", help="What actually happened weeks later")
    ln_out.add_argument("ref")
    ln_out.add_argument("--result", required=True, choices=["replied", "silence", "declined", "booked", "corrected"])
    ln_out.add_argument("--note", default="")
    ln_ls = learn_sub.add_parser("ls", help="List ledger entries")
    ln_ls.add_argument("--verdict", default="")
    ln_ls.add_argument("--kind", default="")
    ln_ls.add_argument("--project", default="")
    ln_ls.add_argument("-n", "--limit", type=int, default=50)
    ln_show = learn_sub.add_parser("show", help="One entry with its diff")
    ln_show.add_argument("ref")
    ln_rules = learn_sub.add_parser("rules", help="Learned rules (--prompt = block for an LLM prompt)")
    ln_rules.add_argument("--project", default="")
    ln_rules.add_argument("--prompt", action="store_true")
    ln_rule = learn_sub.add_parser("rule", help="Add / confirm / contradict / retire a rule")
    rule_sub = ln_rule.add_subparsers(dest="rule_cmd")
    lr_add = rule_sub.add_parser("add")
    lr_add.add_argument("text")
    lr_add.add_argument("--scope", default="global")
    lr_add.add_argument("--rationale", default="")
    lr_add.add_argument(
        "--active",
        action="store_true",
        help="A direct human instruction: obey now, don't wait for 3 confirmations",
    )
    for _act in ("support", "against"):
        lr_adj = rule_sub.add_parser(_act)
        lr_adj.add_argument("uid")
        lr_adj.add_argument("--evidence", default="")
    lr_ret = rule_sub.add_parser("retire")
    lr_ret.add_argument("uid")
    ln_dis = learn_sub.add_parser("distill", help="Turn repeated human edits into candidate rules")
    ln_dis.add_argument("--min-support", type=int, default=2)
    learn_sub.add_parser("calibrate", help="Is the office getting better? (rates + signature edits)")
    learn_sub.add_parser("digest", help="Write LEDGER.md / LESSONS.md / CALIBRATION.md / QUESTIONS-today.md")
    ln_src = learn_sub.add_parser("source", help="Verify a source domain (nothing unverified becomes a candidate)")
    src_sub = ln_src.add_subparsers(dest="source_cmd")
    ls_check = src_sub.add_parser("check", help="DNS + HTTP check of one URL")
    ls_check.add_argument("url")
    ls_check.add_argument("--timeout", type=int, default=12)
    ls_audit = src_sub.add_parser("audit", help="Check every candidate in a SOURCES.md; --fix rewrites it")
    ls_audit.add_argument("file")
    ls_audit.add_argument("--fix", action="store_true")
    ls_audit.add_argument("--timeout", type=int, default=12)
    ln_imp = learn_sub.add_parser("import", help="Backfill the ledger from the review signals you already gave")
    ln_imp.add_argument("-n", "--limit", type=int, default=400)
    learn_sub.add_parser("stale", help="Hypotheses past their TTL — they may no longer be asserted")

    # 15-year Gmail contacts vault (strictly local PII; PII-free summary in Brain)
    p_ct = sub.add_parser("contacts", help="15-year Gmail contacts vault: status, list, plan, export-summary")
    ct_sub = p_ct.add_subparsers(dest="contacts_cmd")
    ct_sub.add_parser("status", help="Resumen por categorías (0% PII)")
    ct_sub.add_parser("plan", help="Plan de activación por prioridades")
    ct_sub.add_parser("export-summary", help="Exporta resumen sin PII al Brain e informe local 0600")
    pc_list = ct_sub.add_parser("list", help="Lista contactos filtrados de la bóveda local")
    pc_list.add_argument("--bucket", default="propose", choices=["propose", "newsletter", "bteb", "overlaps", "all"])
    pc_list.add_argument("--warmth", default="")
    pc_list.add_argument("--lang", default="")
    pc_list.add_argument("--scope", default="")
    pc_list.add_argument("--search", default="")
    pc_list.add_argument("-n", "--limit", type=int, default=25)
    pc_ag = ct_sub.add_parser("agenda", help="Google Contacts agenda staging & dry-run status")
    pc_ag.add_argument("agenda_action", nargs="?", default="status", choices=["status", "stage", "dry-run"])
    pc_ag.add_argument("--domain", default="all", choices=["all", "main", "bteb"])
    pc_ag.add_argument("-n", "--limit", type=int, default=None)
    pc_pr = ct_sub.add_parser("probe", help="Inspect a public directory URL for contact yield (read-only)")
    pc_pr.add_argument("url", help="Public directory URL to probe")
    pc_pr.add_argument("--timeout", type=int, default=20)

    args = parser.parse_args(argv)
    if args.command:
        command = args.command
    else:
        # Bare `ho`: interactive terminal opens the cockpit, piped/cron prints the brief.
        interactive = bool(getattr(sys.stdin, "isatty", lambda: False)() and getattr(sys.stdout, "isatty", lambda: False)())
        command = "tui" if interactive else "brief"
    cfg = load_config(args.config)

    if command == "learn":
        from .learn import cmd_learn

        return cmd_learn(cfg, args)

    if command == "brain":
        from . import tasks_md as brainmod

        shared = cfg.get("brain_shared_dir", "")
        if args.brain_cmd == "done":
            res = brainmod.complete(shared, args.line)
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        page = brainmod.load(shared)
        rows = brainmod.ordered(page, stale_only=bool(getattr(args, "stale", False)))
        if getattr(args, "json", False):
            print(json.dumps({"path": page.get("path"), "error": page.get("error"),
                              "stale": page.get("stale"), "items": rows}, ensure_ascii=False, indent=2))
            return 0
        if page.get("error"):
            print(f"({page['error']})")
        if not rows:
            print("TASKS.md no tiene ítems abiertos.")
            return 0
        for it in rows:
            age = it.get("section_age")
            print(f"[{age if age is not None else '?':>3}d] L{it['line']:<5d} {it.get('plain') or it['text']}")
        print(f"\n{len(rows)} abiertos · {page.get('stale', 0)} con más de 14 días · {page.get('path')}")
        return 0

    if command == "project":
        from .project_cmd import cmd_project

        return cmd_project(cfg, args)

    if command == "contacts":
        return cmd_contacts(cfg, args)

    if command == "afam":
        sub_cmd = getattr(args, "afam_cmd", None) or "status"
        if sub_cmd == "status":
            return afam_status(cfg, as_json=args.json)
        if sub_cmd == "rows":
            return afam_rows(cfg, cat=args.cat, limit=args.limit, as_json=args.json)
        if sub_cmd == "report":
            return afam_report(cfg, fetch=args.fetch)
        if sub_cmd == "tui":
            from .afam_tui import run as afam_tui
            return afam_tui(cfg)
        return 2

    if command == "office":
        sub_cmd = getattr(args, "office_cmd", None) or "status"
        if sub_cmd == "migrate":
            return office_migrate(cfg, which=args.which, homeoffice_db=args.homeoffice_db)
        if sub_cmd == "status":
            return office_status(cfg, as_json=args.json)
        if sub_cmd == "inbox":
            return office_inbox(cfg, limit=args.limit, as_json=args.json)
        if sub_cmd == "projects":
            return office_projects(cfg)
        if sub_cmd == "op":
            return office_op(cfg, args)
        if sub_cmd == "chat":
            if not args.message:
                rows = chat_history(cfg, thread=args.thread, limit=args.history)
                if not rows:
                    print("(sin mensajes) — escribe: ho office chat \"...\"")
                    return 0
                for r in rows:
                    mark = {"user": "›", "assistant": "·"}.get(r["role"], "?")
                    print(f"{mark} {r['text']}")
                return 0
            res = chat_ask(cfg, args.message, thread=args.thread)
            print(res["reply"])
            if not res["ok"]:
                print(f"\n[error · {res['model']} · {res['seconds']}s]", file=sys.stderr)
                return 1
            return 0
        return 2

    if command == "doc":
        if args.doc_cmd == "find":
            return doc_find(
                cfg,
                args.query,
                top=args.top,
                tag=args.tag,
                correspondent=args.correspondent,
                doc_type=args.doc_type,
                year=args.year,
                after=args.after,
                before=args.before,
                as_json=args.json,
            )
        if args.doc_cmd == "show":
            return doc_show(cfg, args.ident, page=args.page)
        if args.doc_cmd == "open":
            return doc_open(cfg, args.ident)
        if args.doc_cmd == "sync":
            return doc_sync(cfg, wait=args.wait)
        return 2

    if command == "view":
        from .view import open_path

        return open_path(args.path, cat=args.cat, line=args.line)

    if command == "pi-doc":
        from .pidoc import cmd_pi_doc

        return cmd_pi_doc(cfg, args.path, dry_run=args.dry_run)

    if command == "serve":
        serve_dashboard(cfg)
        return 0

    with Database(cfg["db_path"]) as db:
        if command in ("tui", "ui", "desk"):
            return launch_tui(cfg, db)

        if command == "brief":
            muscle = check_muscle(cfg)
            if args.json:
                print(json.dumps({"counts": db.summary_counts(), "muscle": muscle}, indent=2, ensure_ascii=False))
            else:
                print(render_terminal_brief(cfg, db, muscle))
            return 0

        if command == "update":
            c = cmd_collect(cfg, db)
            t = {"skipped": True, "reason": "--no-ai"} if args.no_ai else cmd_triage(cfg, db, limit=args.limit)
            d = cmd_digest(cfg, db, send_tg=False)
            muscle = check_muscle(cfg)
            if args.json:
                print(json.dumps({"collect": c, "triage": t, "digest": d}, indent=2, ensure_ascii=False))
            else:
                t_msg = (
                    f"AI triaged {t.get('processed', 0)} via {t.get('muscle_used')}"
                    if not t.get("skipped")
                    else f"AI skipped ({t.get('reason')})"
                )
                print(f"[update] +{c['total_added']} new items | {t_msg} | Brain briefing refreshed\n")
                print(render_terminal_brief(cfg, db, muscle))
            return 0

        if command == "list":
            items = db.list_items(desk=args.desk, include_dismissed=args.all, limit=args.limit)
            if args.json:
                print(json.dumps(items, indent=2, ensure_ascii=False))
            else:
                label = f"{args.desk.upper()} ITEMS" if args.desk else "ALL ITEMS"
                print(render_item_list(items, label))
            return 0

        if command == "show":
            it = db.get_item(args.item_id)
            if not it:
                print(f"Item #{args.item_id} not found.", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(it, indent=2, ensure_ascii=False))
            else:
                print(render_item_detail(it))
            return 0

        if command == "today":
            from . import today as todaymod

            page = todaymod.load(cfg.get("brain_shared_dir", ""), getattr(args, "date", None))
            if getattr(args, "tick", None) is not None:
                if not page.get("path"):
                    print("No TODO page to tick.", file=sys.stderr)
                    return 1
                res = todaymod.toggle(page["path"], int(args.tick))
                if not res.get("ok"):
                    print(f"Tick failed: {res.get('error')}", file=sys.stderr)
                    return 1
                page = todaymod.load(cfg.get("brain_shared_dir", ""), getattr(args, "date", None))
            if args.json:
                print(json.dumps(page, indent=2, ensure_ascii=False))
            else:
                print(todaymod.render_report(page))
            return 0

        if command == "mail":
            from . import mail as mailmod

            mail_dir = Path(cfg.get("output_dir") or ".") / "mail"
            if args.import_file or args.import_latest:
                if args.import_file:
                    target = Path(args.import_file).expanduser()
                    if not target.is_file():
                        print(f"No sidecar to import: {target}", file=sys.stderr)
                        return 1
                    try:
                        res = mailmod.import_sidecar(target, db)
                    except mailmod.GwsError as exc:
                        print(f"Import failed: {exc}", file=sys.stderr)
                        return 1
                else:
                    res = mailmod.import_latest(cfg, db)
                    if not res.get("sidecar"):
                        print(f"No sidecar to import in {mail_dir}", file=sys.stderr)
                        return 1
                react = res.get("waiting_reactivated") or []
                react_s = f" · reactivadas {len(react)} en espera" if react else ""
                if args.json:
                    print(json.dumps(res, indent=2, ensure_ascii=False))
                elif args.import_file:
                    print(f"imported {res['imported']} mail rows from {Path(res['sidecar']).name} "
                          f"({res['new']} new){react_s} · cockpit: tab 2")
                else:
                    names = ", ".join(Path(s).name for s in (res.get("sidecars") or [])) or Path(res['sidecar']).name
                    print(f"imported {res['imported']} mail rows from {names} "
                          f"({res['new']} new){react_s} · cockpit: tab 2")
                return 0

            if args.refresh and not args.dry_run:
                stats = mailmod.refresh(
                    cfg, db, days=args.days, cap=args.cap,
                    log=lambda m: print(m, file=sys.stderr),
                )
                if args.json:
                    print(json.dumps(stats, indent=2, ensure_ascii=False))
                else:
                    src = stats.get("source", "?")
                    remote = stats.get("remote") or {}
                    if remote and not remote.get("triggered"):
                        print(f"[warn] Mac refresh not triggered: {remote.get('reason')}", file=sys.stderr)
                    print(f"mail refreshed ({src}) · imported {stats.get('imported', 0)} rows "
                          f"({stats.get('new', 0)} new) · cockpit: tab 2")
                return 0

            stats = mailmod.collect(
                cfg, db,
                days=args.days, cap=args.cap, refresh=args.refresh,
                waiting_tasks=args.waiting_tasks, store=not args.dry_run,
                out_md=args.out or None, sidecar=args.sidecar or None,
                log=lambda m: print(m, file=sys.stderr),
            )
            if args.json:
                print(json.dumps(stats, indent=2, ensure_ascii=False))
            else:
                print(mailmod.render_stats(stats))
                for kind, pth in (stats.get("written") or {}).items():
                    print(f"[ok] {kind}: {pth}", file=sys.stderr)
                if args.dry_run:
                    print("[dry-run] nothing written to the database")
            return 0

        if command in ("star", "approve", "dismiss", "applied"):
            state_map = {"star": "starred", "approve": "approved", "dismiss": "dismissed", "applied": "applied"}
            ok = db.set_user_state(args.item_id, state_map[command])
            if not ok:
                print(f"Item #{args.item_id} not found.", file=sys.stderr)
                return 1
            print(f"Item #{args.item_id} -> {state_map[command]}")
            return 0

        if command == "collect":
            out = cmd_collect(cfg, db)
        elif command == "newsletter":
            from datetime import date as _date
            day = _date.fromisoformat(args.date) if args.date else None
            res = build_newsletter(cfg, db, day=day, write=not args.no_write)
            if args.json:
                print(json.dumps({k: v for k, v in res.items() if k != "markdown"}, indent=2, ensure_ascii=False))
            else:
                print(res["markdown"])
                if res.get("newsletter_path"):
                    print(f"[ok] guardado: {res['newsletter_path']}", file=sys.stderr)
            return 0
        elif command == "triage":
            out = cmd_triage(cfg, db, force=args.force, limit=args.limit)
        elif command == "digest":
            out = cmd_digest(cfg, db, send_tg=args.telegram)
        elif command == "run":
            c = cmd_collect(cfg, db)
            t = cmd_triage(cfg, db, limit=args.limit)
            d = cmd_digest(cfg, db, send_tg=False)
            out = {"collect": c, "triage": t, "digest": d}
        elif command == "status":
            out = {
                "db_path": cfg["db_path"],
                "output_dir": cfg["output_dir"],
                "counts": db.summary_counts(),
                "muscle": check_muscle(cfg),
            }
        elif command == "doctor":
            report = run_doctor(cfg, db)
            if args.json:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            else:
                print(render_doctor_report(report))
            return 0 if report["ok"] else 1
        elif command == "dev":
            snap_info = write_repo_snapshot(cfg) if getattr(args, "snapshot", False) else None
            dev_rep = collect_dev_status(cfg, db)
            if snap_info:
                dev_rep["snapshot"] = snap_info
            if args.json:
                print(json.dumps(dev_rep, indent=2, ensure_ascii=False))
            else:
                if snap_info:
                    print(f"Snapshot updated: {snap_info['captured']} local repo(s) -> {snap_info['snapshot_path']}\n")
                print(render_dev_report(dev_rep))
            return 0 if dev_rep["ok"] else 1
        elif command == "task":
            if args.task_cmd == "add":
                existed = bool(args.key) and db.task_exists(args.key)
                tid = db.add_task(
                    args.title, args.project, args.due, args.priority, notes=args.notes,
                    dedupe_key=args.key, owner=args.owner,
                )
                if existed and args.notes:
                    db.update_task(tid, notes=args.notes)
                if existed and args.owner:
                    db.set_task_owner(tid, args.owner)
                out = {"added_task_id": tid, "dedupe_key": args.key, "deduped": existed,
                       "owner": args.owner}
            elif args.task_cmd == "owner":
                ok = db.set_task_owner(args.task_id, args.who)
                out = {"ok": ok, "task_id": args.task_id, "owner": args.who}
            elif args.task_cmd == "edit":
                patch = {
                    "title": args.title,
                    "project": args.project,
                    "due_date": args.due,
                    "priority": args.priority,
                    "notes": args.notes,
                }
                patch = {k: v for k, v in patch.items() if v is not None}
                out = {"task_id": args.task_id, "updated": db.update_task(args.task_id, **patch), "fields": patch}
            elif args.task_cmd == "wait":
                ok = db.wait_task(args.task_id, waiting_on=args.waiting_on, until_date=args.until_date)
                out = {
                    "task_id": args.task_id,
                    "waiting": ok,
                    "waiting_on": args.waiting_on,
                    "follow_up": args.until_date,
                }
            elif args.task_cmd == "reopen":
                out = {"task_id": args.task_id, "reopened": db.reopen_task(args.task_id)}
            elif args.task_cmd == "list":
                today_iso = date.today().isoformat()
                if args.waiting:
                    tasks = db.list_tasks(status="waiting")
                    quiet_waiting = 0
                elif args.all:
                    tasks = db.list_tasks(status="active")
                    quiet_waiting = 0
                else:
                    open_tasks = db.list_tasks(status="open")
                    due_waiting = db.list_waiting_tasks(due_on_or_before=today_iso)
                    all_waiting = db.list_waiting_tasks()
                    tasks = open_tasks + due_waiting
                    quiet_waiting = max(0, len(all_waiting) - len(due_waiting))
                # Latest task_notes (Pedro's instructions/decisions) travel with every
                # list row so the next office shift cannot act on a stale state without
                # seeing the note. Full history stays in `ho task notes <id>`.
                note_map = db.task_notes_map([int(t["id"]) for t in tasks], limit=3)
                for t in tasks:
                    t["task_notes"] = note_map.get(int(t["id"]), [])
                if not args.json:
                    if not tasks:
                        msg = "No Waiting-For items." if args.waiting else "No open personal office tasks."
                        print(msg)
                    else:
                        for t in tasks:
                            is_wait = t.get("status") == "waiting"
                            on_str = f"on {t['waiting_on']}" if (t.get("waiting_on") or "").strip() else "waiting"
                            if is_wait:
                                is_due = bool(t.get("due_date")) and t["due_date"] <= today_iso
                                box = "[⏳ FOLLOW-UP]" if is_due else "[⏳]"
                                due = f" ({on_str} · follow-up {t['due_date']})" if t["due_date"] else f" ({on_str})"
                            else:
                                box = "[ ]"
                                due = f" (due {t['due_date']})" if t["due_date"] else ""
                            key = f"  [key: {t['dedupe_key']}]" if t.get("dedupe_key") else ""
                            print(f"{box} T#{t['id']} [{t['project']}] {t['title']}{due}{key}")
                            if (t.get("notes") or "").strip():
                                for line in t["notes"].strip().splitlines():
                                    print(f"      → {line}")
                            for n in t.get("task_notes") or []:
                                stamp = str(n.get("created_at") or "")[:16].replace("T", " ")
                                print(f"      📝 {stamp} {n.get('author') or '—'}: {n.get('body') or ''}")
                    if quiet_waiting:
                        print(f"({quiet_waiting} future Waiting-For item(s) hidden — see: ho task list --waiting)")
                    return 0
                out = tasks
            elif args.task_cmd == "note":
                author = (args.author or "").strip() or _default_author()
                nid = db.add_task_note(args.task_id, " ".join(args.text), author=author)
                out = {"task_id": args.task_id, "note_id": nid, "author": author, "ok": bool(nid)}
            elif args.task_cmd == "notes":
                if args.task_id is not None:
                    notes = db.list_task_notes(args.task_id)
                else:
                    notes = db.recent_task_notes(args.recent or 20)
                if not args.json and getattr(args, "watch", 0):
                    return _watch_notes(db, args.task_id, args.recent or 20, int(args.watch))
                if not args.json:
                    text = render_notes(notes)
                    print(text if text else "Sin anotaciones todavía. Añade una con: ho task note <id> \"...\"")
                    return 0
                out = notes
            elif args.task_cmd == "stale":
                rows = db.stale_open_tasks(int(args.days))
                if not args.json:
                    print(render_stale(rows, days=int(args.days)))
                    return 0
                out = rows
            elif args.task_cmd == "done":
                out = {"completed": db.complete_task(args.task_id)}
            else:
                return 2
        else:
            return 2

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
