"""Cockpit web ligero en stdlib (:4003, responsivo móvil + escritorio)."""

from __future__ import annotations

import base64
import getpass
import hmac
import html
import json
import re
import socket
import threading
import urllib.parse
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from . import mail as mailmod
from . import agency_projects as agproj
from . import office as officemod
from . import office_db as odb
from . import projects as projmod
from . import tasks_md as brainmod
from . import today as todaymod
from .ai import check_muscle, triage_item
from .chat import ask as chat_ask, chat_cfg, history as chat_history
from .contacts import load_summary as load_contacts_summary
from .db import Database, utc_now
from .desks.academic import collect_academic_desk, puntual_hits as academic_puntual_hits
from .desks.agency import collect_agency_desk
from .desks.briefing import _read_agency_todo_highlights, _read_open_brain_tasks, generate_briefing, read_bteb_shared_todos
from .dev import collect_dev_status, write_repo_snapshot
from .doc import search_documents
from .doctor import run_doctor
from .newsletter import build_newsletter
from .overview import build_overview
from .overview import analyze_recent_work
from .spine import mirror_errors


URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+[^\s.,;:)>\]\"'`]")
PATH_RE = re.compile(
    r"(?:~|/)[^\s)>\]\"'`]*\.(?:md|txt|json|ya?ml|pdf|gpx|py|sh|toml)(?![\w.])"
    r"|(?:SHARED|INBOX|HOMEOFFICE|NOTES|PROJECTS|ARCHIVE|ANTIGRAVITY|configs|pi)/[^\s)>\]\"'`]+"
)

_UPDATE_LOCK = threading.Lock()
_UPDATE_STATE: dict[str, Any] = {
    "running": False,
    "started_at": "",
    "finished_at": "",
    "status": "idle",
    "added": 0,
    "triaged": 0,
    "errors": 0,
    "online": None,
    "mail_error": "",
    "error": "",
}


def _default_author() -> str:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "homeoffice"
    host = (socket.gethostname() or "").split(".")[0]
    return f"{user}@{host}" if host else user


def _brain_dirs(cfg: dict[str, Any]) -> list[Path]:
    shared_raw = str(cfg.get("brain_shared_dir") or "").strip()
    if not shared_raw:
        return []
    shared = Path(shared_raw).expanduser()
    dirs = [shared]
    if shared.name == "SHARED" and shared.parent.is_dir():
        dirs.append(shared.parent)
    return [d for d in dirs if d.is_dir()]


def _safe_brain_file(cfg: dict[str, Any], raw: str) -> Path | None:
    """Resolve a read-only viewer path confined to the Brain trees (never secrets)."""
    resolved = _resolve_path(cfg, raw)
    if resolved is None or not resolved.is_file():
        return None
    roots = [d.resolve() for d in _brain_dirs(cfg)]
    if not any(resolved == r or r in resolved.parents for r in roots):
        return None
    # Never expose credential material through the viewer endpoint.
    low = resolved.as_posix().lower()
    if any(part in low for part in ("/secrets/", "auth.json", "cookies", "/.ssh/", "config.json")):
        return None
    return resolved


def _resolve_path(cfg: dict[str, Any], raw: str) -> Path | None:
    text = raw.strip()
    for _ in range(4):
        before = text
        text = text.strip().strip("\"'`").rstrip(".,;:)").strip()
        if text == before:
            break
    if not text:
        return None
    candidates: list[Path] = []
    p = Path(text).expanduser()
    if p.is_absolute():
        candidates.append(p)
    else:
        candidates.append(Path.cwd() / p)
        for base in _brain_dirs(cfg):
            if text.startswith("SHARED/") and base.name == "SHARED":
                continue
            candidates.append(base / p)
    seen: set[str] = set()
    for cand in candidates:
        key = str(cand)
        if key in seen:
            continue
        seen.add(key)
        try:
            if cand.exists():
                return cand.resolve()
        except OSError:
            continue
    return None


def _extract_task_targets(cfg: dict[str, Any], task: dict[str, Any]) -> list[dict[str, str]]:
    notes = str(task.get("notes") or "")
    found: list[dict[str, str]] = []
    for url in URL_RE.findall(notes):
        found.append({"kind": "url", "value": url})
    for raw in PATH_RE.findall(notes):
        resolved = _resolve_path(cfg, raw)
        if resolved and all(t["value"] != str(resolved) for t in found):
            found.append({"kind": "file", "value": str(resolved)})
    return found


def _extract_today_targets(cfg: dict[str, Any], page_path: str, entry: dict[str, Any]) -> list[dict[str, str]]:
    src = str(entry.get("source") or "").strip()
    if not src:
        return [{"kind": "file", "value": page_path}] if page_path else []
    if src.startswith("http"):
        return [{"kind": "url", "value": src}]
    cand = _resolve_path(cfg, src)
    return [{"kind": "file", "value": str(cand)}] if cand else []


def _office_db_path(cfg: dict[str, Any], db: Database) -> Path:
    explicit = (cfg.get("office") or {}).get("db_path")
    if explicit:
        return Path(str(explicit)).expanduser()
    return Path(db.office_db_path)


def _update_snapshot() -> dict[str, Any]:
    with _UPDATE_LOCK:
        return dict(_UPDATE_STATE)


def _run_update_worker(cfg: dict[str, Any], refresh_mail: bool = True) -> None:
    db = Database(cfg["db_path"])
    try:
        started = utc_now()
        with _UPDATE_LOCK:
            _UPDATE_STATE.update(
                status="Colectando fuentes académicas…",
                added=0,
                triaged=0,
                errors=0,
                online=None,
                mail_error="",
                error="",
                finished_at="",
            )
        acad = collect_academic_desk(cfg, db)
        with _UPDATE_LOCK:
            _UPDATE_STATE.update(
                status=f"AFAM +{acad.get('added', 0)} · colectando agencias…",
                added=int(acad.get("added", 0)),
            )
        agency = collect_agency_desk(cfg, db)
        added = int(acad.get("added", 0)) + int(agency.get("added", 0))
        mail_res: dict[str, Any] = {}
        with _UPDATE_LOCK:
            _UPDATE_STATE.update(status="Actualizando correo…", added=added)
        try:
            if refresh_mail:
                mcfg = cfg.get("mail") or {}
                mail_res = mailmod.refresh(
                    cfg,
                    db,
                    days=int(mcfg.get("days") or 14),
                    cap=int(mcfg.get("cap") or 600),
                    wait_s=20,
                )
            else:
                mail_res = mailmod.import_latest(cfg, db)
            added += int(mail_res.get("new") or 0)
        except Exception as exc:  # noqa: BLE001
            mail_res = {"error": f"{type(exc).__name__}: {exc}"}
        db.log_run(
            "collect",
            started,
            "none",
            {"academic": acad, "agency": agency, "mail": mail_res, "total_added": added},
        )
        muscle = check_muscle(cfg)
        triaged = 0
        errors = 0
        online = bool(muscle.get("muscle_online"))
        if online:
            batch = int((cfg.get("ai_gateway") or {}).get("ui_triage_batch", 10) or 10)
            pending = db.fetch_pending_ai(limit=max(1, batch))
            label = ",".join(muscle.get("preferred_chat") or muscle.get("active_chat") or [])
            for idx, it in enumerate(pending, start=1):
                with _UPDATE_LOCK:
                    _UPDATE_STATE.update(
                        status=f"Triaje IA {idx}/{len(pending)} ({label}) · +{added} nuevos",
                        added=added,
                        triaged=triaged,
                        errors=errors,
                        online=True,
                    )
                try:
                    db.save_ai_result(it["id"], triage_item(cfg, it))
                    triaged += 1
                except Exception as exc:  # noqa: BLE001
                    db.mark_ai_error(it["id"], str(exc))
                    errors += 1
        else:
            with _UPDATE_LOCK:
                _UPDATE_STATE.update(
                    status="IA durmiendo · escribiendo boletín…",
                    added=added,
                    online=False,
                )
        generate_briefing(cfg, db, muscle)
        with _UPDATE_LOCK:
            _UPDATE_STATE.update(
                running=False,
                finished_at=utc_now(),
                status=f"Listo · +{added} nuevos · {triaged} triados",
                added=added,
                triaged=triaged,
                errors=errors,
                online=online,
                mail_error=str((mail_res or {}).get("error") or ""),
            )
    except Exception as exc:  # noqa: BLE001
        with _UPDATE_LOCK:
            _UPDATE_STATE.update(
                running=False,
                finished_at=utc_now(),
                status=f"Error: {type(exc).__name__}",
                error=f"{type(exc).__name__}: {exc}",
            )
    finally:
        db.close()


def _md_to_html(md: str) -> str:
    """Conversor seguro y ligero de Markdown a HTML (cero HTML crudo sin escapar)."""
    out: list[str] = []
    in_ul = False

    def _close_ul() -> None:
        nonlocal in_ul
        if in_ul:
            out.append("</ul>")
            in_ul = False

    def _inline(text: str) -> str:
        s = html.escape(text)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        s = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"_([^_]+)_", r"<em>\1</em>", s)
        s = re.sub(r"\[([^\]]+)\]\((https?://[^)]+)\)", r"<a href='\2' target='_blank'>\1</a>", s)
        return s

    for raw in md.splitlines():
        ln = raw.rstrip()
        s = ln.strip()
        if not s:
            _close_ul()
            continue
        if s == "---":
            _close_ul()
            out.append("<hr>")
            continue
        if s.startswith("### "):
            _close_ul()
            out.append(f"<h4>{_inline(s[4:])}</h4>")
        elif s.startswith("## "):
            _close_ul()
            out.append(f"<h3>{_inline(s[3:])}</h3>")
        elif s.startswith("# "):
            _close_ul()
            out.append(f"<div class='nl-title'>{_inline(s[2:])}</div>")
        elif s.startswith(("- ", "* ")):
            if not in_ul:
                out.append("<ul>")
                in_ul = True
            body = s[2:]
            if body.startswith("[x] ") or body.startswith("[X] "):
                out.append(f"<li class='done'>&#9745; {_inline(body[4:])}</li>")
            elif body.startswith("[ ] "):
                out.append(f"<li>&#9744; {_inline(body[4:])}</li>")
            else:
                out.append(f"<li>{_inline(body)}</li>")
        else:
            _close_ul()
            out.append(f"<p>{_inline(s)}</p>")
    _close_ul()
    return "\n".join(out)


def _load_newsletter_md(cfg: dict[str, Any], db: Database) -> tuple[str, str]:
    out_dir = Path(str(cfg.get("output_dir") or "."))
    today_file = out_dir / "newsletter" / f"{date.today().isoformat()}.md"
    if today_file.is_file():
        return today_file.name, today_file.read_text(encoding="utf-8", errors="replace")
    nl_dir = out_dir / "newsletter"
    if nl_dir.is_dir():
        files = sorted(nl_dir.glob("*.md"))
        if files:
            return files[-1].name, files[-1].read_text(encoding="utf-8", errors="replace")
    try:
        res = build_newsletter(cfg, db, write=False)
        return f"{res['date']}.md", res["markdown"]
    except Exception:
        return "—", "_Boletín aún no disponible._"


def _render_today(page: dict[str, Any]) -> str:
    if not page.get("items"):
        return "<p class='muted'>Aún no hay lista TODO para hoy — el turno de mañana (07:40) la genera.</p>"
    fname = Path(page.get("path") or "").name or "TODO"
    out = [
        f"<div class='meta'>{html.escape(str(page.get('day') or ''))} · "
        f"<b>{page.get('open', 0)}</b> abiertas · {html.escape(fname)}</div>",
        "<ul class='todo-list'>",
    ]
    for it in page.get("items") or []:
        done = bool(it.get("done"))
        chk = "checked" if done else ""
        flags = ["MUST"] if it.get("must") else []
        if it.get("quick"):
            flags.append("QUICK")
        if it.get("approval"):
            flags.append("APROBACIÓN")
        flag_s = (" <span class='badge badge-warn'>" + "/".join(flags) + "</span>") if flags else ""
        due = f" <span class='meta'>{html.escape(it['due'])}</span>" if it.get("due") else ""
        cls = " class='done'" if done else ""
        out.append(
            f"<li{cls} data-project='{html.escape(projmod.normalize_name(it.get('project')))}'><label class='chk-row'>"
            f"<input type='checkbox' {chk} onchange='toggleToday({int(it['id'])})'> "
            f"<span class='badge'>{html.escape(str(it.get('project') or 'General'))}</span> "
            f"<span>{html.escape(str(it.get('title') or ''))}</span>{flag_s}{due}"
            f"</label></li>"
        )
    out.append("</ul>")
    if page.get("decisions"):
        out.append("<h3>Decisiones para Alex</h3><ul>")
        for d in page["decisions"]:
            out.append(f"<li class='warn-text'>{html.escape(str(d))}</li>")
        out.append("</ul>")
    if page.get("waiting"):
        out.append("<h3>En espera</h3><ul>")
        for w in page["waiting"]:
            out.append(f"<li class='muted'>{html.escape(str(w))}</li>")
        out.append("</ul>")
    return "".join(out)


def _render_contacts_card(summary: dict[str, Any] | None) -> str:
    if not summary:
        return (
            "<div class='card'><b>Bóveda Gmail 15 años</b>"
            "<div class='meta'>Aún no exportada — ejecuta en el Mac: <code>ho contacts export-summary</code></div></div>"
        )
    b = summary.get("buckets") or {}
    ys = summary.get("year_span") or {}
    rel = summary.get("propose_by_relationship") or {}
    past_hosts = next((v for k, v in rel.items() if "past host" in str(k).lower()), 0)
    langs = ", ".join(f"{k}:{v}" for k, v in (summary.get("propose_by_lang") or {}).items())
    locs = ", ".join(f"{loc} ({n})" for loc, n in (summary.get("propose_top_locations") or [])[:5])
    guide_rows = "".join(
        f"<li><b>{html.escape(str(g['category']))} ({int(g['count'])})</b> — "
        f"{html.escape(str(g['purpose']))}<br><span class='meta'>{html.escape(str(g['where']))}</span></li>"
        for g in (summary.get("action_guide") or [])[:6]
    )
    return (
        "<div class='card card-accent'>"
        f"<div class='row'><span class='badge badge-ok'>BÓVEDA 15 AÑOS · 0% PII</span>"
        f"<b>{summary.get('total_messages_indexed', 0):,} mensajes ({ys.get('min_year', '?')}–{ys.get('max_year', '?')})</b></div>"
        "<div class='stats-row'>"
        f"<div class='stat'><b>{b.get('propose', 0)}</b><span>Para proponer</span></div>"
        f"<div class='stat'><b>{past_hosts}</b><span>Anfitriones A+</span></div>"
        f"<div class='stat'><b>{b.get('crm_warm_overlaps', 0)}</b><span>Solapamientos CRM</span></div>"
        f"<div class='stat'><b>{b.get('newsletter', 0)}</b><span>Newsletter</span></div>"
        f"<div class='stat'><b>{b.get('bteb_isolated', 0)}</b><span>BTEB (aislado)</span></div>"
        "</div>"
        f"<div class='meta'>Idiomas: {html.escape(langs)} · Top plazas: {html.escape(locs)}</div>"
        f"<details style='margin-top:8px'><summary class='muted'>Qué es cada categoría y dónde consultarla</summary><ul>{guide_rows}</ul></details>"
        "</div>"
    )


def _project_chip(cfg: dict[str, Any], item: dict[str, Any]) -> str:
    """Insignia de proyecto + botón que cicla BTEB → Aperto → ambos → auto."""
    project = projmod.classify(cfg, item)
    label = projmod.badge(project)
    cls = {"bteb": "badge-bteb", "aperto": "badge-aperto", "none": "badge-sector"}.get(
        project, "badge-warn"
    )
    next_project = {
        "": "bteb",
        "bteb": "aperto",
        "aperto": "both",
        "both": "none",
        "none": "",
    }[project if project in ("", "bteb", "aperto", "both", "none") else ""]
    return (
        f"<span class='badge {cls}'>{html.escape(label)}</span>"
        f"<button class='mini' title='Clasificar (BTEB · Aperto · ambos · automático)' "
        f"onclick=\"setProject({int(item['id'])}, '{next_project}')\">⇄</button>"
    )


def _render_desk_rows(
    items: list[dict[str, Any]],
    *,
    desk: str,
    cfg: dict[str, Any] | None = None,
) -> str:
    if not items:
        return "<p class='muted'>Sin elementos activos en este escritorio.</p>"
    out = []
    for it in items:
        is_top = (it.get("ai_score") or 0) >= 60 or it["rule_priority"] in ("urgent", "high")
        is_star = it["user_state"] in ("starred", "approved", "applied")
        score = f"{it['ai_score']}/100" if it.get("ai_score") is not None else it["rule_priority"].upper()
        cls = "urgent" if (it["rule_priority"] == "urgent" or (it.get("ai_score") or 0) >= 80) else "normal"
        deadline = html.escape(it.get("ai_deadline") or it.get("deadline_at") or "—")
        # Mail cards show the mail, not an AI essay on every message (user, 2026-12-15).
        if desk == "mail":
            summary = ""
            action = ""
        else:
            summary = html.escape(it.get("ai_summary") or it.get("institution") or "")
            action = html.escape(it.get("ai_next_action") or "")
        url = str(it.get("url") or "")
        title_html = (
            f"<a href='{html.escape(url)}' target='_blank'>{html.escape(it['title'])}</a>"
            if url and not url.startswith("file://")
            else f"<b>{html.escape(it['title'])}</b>"
        )
        proj_tag = html.escape(str(it.get("location") or ""))
        badge_proj = f"<span class='badge'>{proj_tag}</span>" if proj_tag else ""
        search_blob = html.escape(
            f"{it['title']} {it.get('institution', '')} {it.get('location', '')} {it['source']} {it.get('ai_summary', '')}".lower()
        )
        done_btn_lbl = "✓ Respondido" if desk == "mail" else "✓ Aprobar"
        done_state = "applied" if desk == "mail" else "approved"
        out.append(
            f"<div class='card {cls} filterable' data-desk='{html.escape(desk)}' "
            f"data-top='{1 if is_top else 0}' data-star='{1 if is_star else 0}' data-q='{search_blob}' "
            f"data-project='{html.escape(projmod.classify(cfg or {}, it)) if desk in ('agency', 'bteb', 'aperto') else ''}'>"
            f"<div class='row'><span class='badge'>{html.escape(score)}</span>{badge_proj}"
            + (_project_chip(cfg or {}, it) if desk in ("agency", "bteb", "aperto") else "") +
            title_html + "</div>"
            f"<div class='meta'>Fuente: {html.escape(it['source'])} · Plazo: {deadline} · Estado: {html.escape(it['user_state'])}</div>"
            + (f"<div class='summary'>{summary}</div>" if summary else "")
            + (f"<div class='action'>→ {action}</div>" if action else "")
            + "<div class='btns'>"
            + f"<button onclick=\"setState({it['id']},'starred')\">★ Destacar</button>"
            + f"<button onclick=\"setState({it['id']},'{done_state}')\">{done_btn_lbl}</button>"
            + f"<button onclick=\"setState({it['id']},'dismissed')\">✕ Descartar</button>"
            + "</div></div>"
        )
    return "\n".join(out)


def _in_project(cfg: dict[str, Any], item: dict[str, Any], project: str) -> bool:
    """``none`` (prensa de sector) no entra en ninguna pestaña de agencia."""
    value = projmod.classify(cfg, item)
    return value in (project, projmod.BOTH, projmod.UNCLASSIFIED)


def _render_mail_status_card(mstatus: dict[str, Any]) -> str:
    gm = mstatus.get("gmail") or {}
    bt = mstatus.get("bteb") or {}

    def _box(info: dict[str, Any], label: str, badge_cls: str) -> str:
        if not info.get("present"):
            return f"<div class='card'><span class='badge {badge_cls}'>{label}</span> Sin digest todavía</div>"
        ts = html.escape(str(info.get("generated_at") or info.get("generated") or "?"))
        age = info.get("age_minutes")
        stale = " <span class='badge badge-warn'>DESACTUALIZADO</span>" if info.get("stale") else " <span class='badge badge-ok'>AL DÍA</span>"
        b = info.get("buckets") or {}
        ans = int(b.get("answer") or 0) + int(b.get("deadline") or 0) + int(b.get("event") or 0)
        unread = int(info.get("unread") or 0)
        age_s = f" (hace {age}m)" if isinstance(age, int) else ""
        items = "".join(
            f"<li><b>{'[NO LEÍDO] ' if a.get('unread') else ''}{html.escape(a.get('title', ''))}</b> — "
            f"{html.escape(a.get('sender', ''))} ({html.escape(a.get('date', ''))})</li>"
            for a in (info.get("actionable") or [])[:4]
        )
        return (
            f"<div class='card card-accent'><div class='row'>"
            f"<span class='badge {badge_cls}'>{label}</span>"
            f"<b>{ans} accionables · {unread} sin leer</b>{stale}</div>"
            f"<div class='meta'>Último sync: {ts}{age_s} · {info.get('threads_total', 0)} hilos</div>"
            + (f"<ul>{items}</ul>" if items else "<div class='meta'>Sin pendientes de respuesta.</div>")
            + "</div>"
        )

    return _box(gm, "GMAIL", "badge-ok") + _box(bt, "BTEB (Postfach)", "badge-bteb")


def _render_ragu_card(ragu: dict[str, Any]) -> str:
    if not ragu.get("present"):
        return ""
    v = ragu.get("verdicts") or {}
    caps = "".join(f"<li>{html.escape(c)}</li>" for c in (ragu.get("capabilities") or [])[:4])
    samples = ", ".join(html.escape(s) for s in (ragu.get("sample_yes") or [])[:4])
    return (
        "<div class='card card-accent'>"
        "<div class='row'><span class='badge badge-ok'>RAGU & MULTIMODAL EMBEDDINGS</span>"
        f"<b>{ragu.get('docs_indexed', 0)} docs · {ragu.get('pages_indexed', 0)} pág · "
        f"{ragu.get('proposals_total', 0)} propuestas</b></div>"
        f"<div class='meta'>Review sheet ({ragu.get('docs_read', 0)} leídos): "
        f"<b>{v.get('yes', 0)} sí</b> · {v.get('partial', 0)} parcial · {v.get('no', 0)} no · "
        f"Archivos espejo: {ragu.get('mirrored_files', 0)}</div>"
        + (f"<ul>{caps}</ul>" if caps else "")
        + (f"<div class='meta'>Ejemplos verificados: {samples}</div>" if samples else "")
        + "</div>"
    )


def _render_project_workspace_cards(ov: dict[str, Any], key: str) -> str:
    pst = (ov.get("projects") or {}).get(key) or {}
    parts: list[str] = []
    tasks = pst.get("open_tasks") or []
    if tasks:
        lis = "".join(
            f"<li><b>#{t['id']}</b> {html.escape(t['title'])}"
            + (f" <span class='meta'>(vence {html.escape(t['due_date'])})</span>" if t.get("due_date") else "")
            + "</li>"
            for t in tasks[:12]
        )
        parts.append(f"<div class='card'><b>Tareas abiertas ({len(tasks)})</b><ul>{lis}</ul></div>")
    if key == "bteb":
        shared = pst.get("shared_todos") or []
        if shared:
            lis = "".join(
                f"<li><span class='badge badge-bteb'>{html.escape(s['owner'])} · {html.escape(s['id'])}</span> "
                f"{html.escape(s['title'])}"
                + (f" <span class='meta'>({html.escape(s['due'])})</span>" if s.get("due") else "")
                + "</li>"
                for s in shared[:15]
            )
            parts.append(f"<div class='card'><b>Lista compartida con Johann ({len(shared)})</b><ul>{lis}</ul></div>")
        mb = pst.get("mailbox") or {}
        act = mb.get("actionable") or []
        if act:
            lis = "".join(
                f"<li><b>{html.escape(a['title'])}</b> — {html.escape(a['sender'])} ({html.escape(a['date'])})</li>"
                for a in act[:6]
            )
            parts.append(f"<div class='card card-accent'><b>Correo BTEB (Postfach)</b><ul>{lis}</ul></div>")
    elif key == "afam" and pst.get("verdict"):
        parts.append(f"<div class='card card-accent'><b>AFAM023 Liuto:</b> {html.escape(pst['verdict'])}</div>")
    return "".join(parts)


def _render_html(cfg: dict[str, Any], db: Database) -> str:
    counts = db.summary_counts()
    muscle = check_muscle(cfg)
    doc_rep = run_doctor(cfg, db)
    dev_rep = collect_dev_status(cfg, db, muscle=muscle)
    ov = build_overview(cfg, db)
    acad = db.list_items(desk="academic", limit=50)
    agency_all = db.list_items(desk="agency", limit=200)
    # BTEB y Aperto separados; lo no clasificado sale en las dos, marcado.
    # lo clasificado primero; lo que aún no tiene proyecto, al final (visible)
    def _route_order(item: dict[str, Any]) -> int:
        return 1 if projmod.classify(cfg, item) == projmod.UNCLASSIFIED else 0

    bteb_items = sorted((it for it in agency_all if _in_project(cfg, it, "bteb")), key=_route_order)
    aperto_items = sorted((it for it in agency_all if _in_project(cfg, it, "aperto")), key=_route_order)
    mail = db.list_items(desk="mail", limit=50)
    contacts_sum = load_contacts_summary(cfg)

    try:
        today_page = todaymod.load(cfg.get("brain_shared_dir", ""))
    except Exception:  # noqa: BLE001
        today_page = {"day": date.today().isoformat(), "path": "", "items": [],
                      "waiting": [], "decisions": [], "verlauf": [], "open": 0}
    today_html = _render_today(today_page)
    nl_name, nl_md = _load_newsletter_md(cfg, db)
    nl_html = _md_to_html(nl_md)

    mail_html = _render_desk_rows(mail, desk="mail") if mail else "<p class='muted'>Sin correos importados — ejecuta <code>ho mail --import-latest</code>.</p>"
    mail_status_html = _render_mail_status_card(ov.get("mail_status") or {})
    ragu_html = _render_ragu_card(ov.get("ragu") or {})
    bteb_ws_html = _render_project_workspace_cards(ov, "bteb")
    aperto_ws_html = _render_project_workspace_cards(ov, "aperto")
    afam_ws_html = _render_project_workspace_cards(ov, "afam")
    contacts_html = _render_contacts_card(contacts_sum)

    today_iso = date.today().isoformat()
    open_tasks = db.list_tasks(status="open")
    due_waiting = db.list_waiting_tasks(due_on_or_before=today_iso)
    all_waiting = db.list_waiting_tasks()
    parked_waiting = [t for t in all_waiting if t["id"] not in {x["id"] for x in due_waiting}]
    note_map = db.task_notes_map(
        [int(t["id"]) for t in [*due_waiting, *open_tasks, *parked_waiting]], limit=3
    )

    muscle_badge = (
        f"<span class='ok'>ACTIVO ({html.escape(', '.join(muscle.get('preferred_chat') or muscle.get('active_chat') or []))})</span>"
        if muscle.get("muscle_online")
        else "<span class='warn'>DURMIENDO (cola local)</span>"
    )
    doc_cls = "ok" if (doc_rep["ok"] and doc_rep["warnings"] == 0) else ("error" if not doc_rep["ok"] else "warn")
    doc_txt = (
        "TODO EN VERDE"
        if (doc_rep["ok"] and doc_rep["warnings"] == 0)
        else f"{doc_rep['errors']} err · {doc_rep['warnings']} avisos"
    )
    doctor_badge = f"<span class='{doc_cls}'>{html.escape(doc_txt)}</span>"

    cfg_for_chat = dict(cfg)
    cfg_for_chat.setdefault("office", {})["db_path"] = (
        (cfg.get("office") or {}).get("db_path") or str(db.office_db_path)
    )
    chat_rows = chat_history(cfg_for_chat, thread="office", limit=16)
    chat_html = "".join(
        f"<div class='msg {html.escape(m['role'])}'><span class='who'>{'Tú' if m['role']=='user' else 'Oficina'}</span>"
        f" {html.escape(m['text'])}</div>"
        for m in chat_rows
    ) or "<div class='muted'>Sin mensajes aún. Escribe abajo: el asistente responde en español y mantiene el contexto.</div>"
    chat_conf = chat_cfg(cfg)
    chat_badge = f"{html.escape(chat_conf['model'] or 'deepseek-flash')} · tools: {html.escape(chat_conf['tools'])}"

    def _task_li(t: dict[str, Any], is_waiting: bool = False, is_due_followup: bool = False) -> str:
        who = f"esperando a {html.escape(t['waiting_on'])}" if (t.get("waiting_on") or "").strip() else "en espera"
        t_json = html.escape(json.dumps({
            "id": t["id"],
            "title": t["title"],
            "project": t["project"],
            "due_date": t["due_date"],
            "notes": t.get("notes") or "",
            "waiting_on": t.get("waiting_on") or "",
        }, ensure_ascii=False))
        if is_waiting:
            prefix = "⏳ <b>[SEGUIMIENTO]</b> " if is_due_followup else "⏳ "
            meta = f" <span class='warn'>({who}" + (f" · hasta {html.escape(t['due_date'])}" if t["due_date"] else "") + ")</span>"
            btns = f" <button onclick='reopenTask({t['id']})'>Reabrir</button> <button onclick='doneTask({t['id']})'>Hecho</button>"
        else:
            prefix = ""
            meta = f" <span class='muted'>(vence {html.escape(t['due_date'])})</span>" if t["due_date"] else ""
            btns = (
                f" <button onclick='doneTask({t['id']})'>Hecho</button>"
                f" <button onclick='openWaitModal({t_json})'>En espera</button>"
                f" <button onclick='openEditModal({t_json})'>Editar</button>"
            )
        notes_line = f"<div class='meta'>→ {html.escape(t['notes'][:120])}</div>" if (t.get("notes") or "").strip() else ""
        thread = note_map.get(int(t["id"])) or []
        thread_html = ""
        for n in thread:
            stamp = str(n.get("created_at") or "")[:16].replace("T", " ")
            thread_html += (
                f"<div class='meta'>· <span class='warn'>{html.escape(stamp)}</span> "
                f"{html.escape(str(n.get('author') or '—'))}: {html.escape(str(n.get('body') or ''))}</div>"
            )
        return (
            f"<li class='task-row' data-project='{html.escape(projmod.normalize_name(t['project']))}'>{prefix}<b>#{t['id']}</b> "
            f"<span class='badge'>{html.escape(t['project'])}</span> {html.escape(t['title'])}{meta}"
            f"<div class='btns'>{btns} <button onclick='openNoteModal({t['id']})'>Anotar</button></div>"
            f"{notes_line}{thread_html}</li>"
        )

    task_rows = "".join(
        [_task_li(t, is_waiting=True, is_due_followup=True) for t in due_waiting]
        + [_task_li(t, is_waiting=False) for t in open_tasks]
    ) or "<li class='muted'>Sin tareas abiertas.</li>"
    waiting_rows = "".join(_task_li(t, is_waiting=True, is_due_followup=False) for t in parked_waiting)
    waiting_html = (
        f"<details style='margin-top:12px'><summary class='muted'>En espera ({len(parked_waiting)} aparcadas)</summary><ul class='clean-ul'>{waiting_rows}</ul></details>"
        if parked_waiting
        else ""
    )

    doc_cards = []
    for chk in doc_rep["checks"]:
        st = chk["status"]
        icon = "✓" if st == "ok" else ("⚠" if st == "warn" else "✗")
        cls = "urgent" if st in ("warn", "error") else "normal"
        fix_html = f"<div class='action'>→ {html.escape(chk['fix'])}</div>" if chk.get("fix") else ""
        doc_cards.append(
            f"<div class='card {cls}'><div class='row'><span class='badge'>{icon} {html.escape(st.upper())}</span>"
            f"<b>{html.escape(chk['name'])}</b></div>"
            f"<div class='summary'>{html.escape(chk['summary'])}</div>{fix_html}</div>"
        )
    dev_cards = []
    for e in dev_rep["entries"]:
        cls = "urgent" if e["status"] in ("warn", "error") else "normal"
        dev_cards.append(
            f"<div class='card {cls}'>"
            f"<div class='row'><span class='badge'>{html.escape(e['badge'])}</span>"
            f"<b>{html.escape(e['title'])}</b></div>"
            f"<div class='meta'>{html.escape(e['section'].upper())} · {html.escape(e.get('summary') or '')}</div>"
            "</div>"
        )
    dev_html = "<h3>Autodiagnóstico (Doctor)</h3>" + "".join(doc_cards) + "<h3>Servidor, Repositorios y Noticias</h3>" + ("".join(dev_cards) or "<p class='muted'>Sin entradas.</p>")

    mail_cnt = counts.get("by_desk", {}).get("mail", 0)
    acad_cnt = counts.get("by_desk", {}).get("academic", 0)
    bteb_cnt = len(bteb_items)
    aperto_cnt = len(aperto_items)
    sector_cnt = sum(1 for it in agency_all if projmod.classify(cfg, it) == projmod.NONE_OF)

    return f"""<!doctype html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>HomeOffice Cockpit</title>
<style>
  :root {{ --bg:#0d1017; --panel:#161b24; --card:#10141c; --border:#252c3b; --text:#e6e9ef; --muted:#94a3b8; --accent:#5eead4; --link:#93c5fd; --warn:#fbbf24; --err:#f87171; }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); margin:0; padding:16px; line-height:1.45; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  .header {{ display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap; margin-bottom:12px; }}
  h1 {{ margin:0; font-size:20px; letter-spacing:-0.01em; }}
  h2 {{ margin:0 0 12px 0; font-size:17px; }}
  h3 {{ margin:14px 0 8px 0; font-size:14px; color:var(--accent); text-transform:uppercase; letter-spacing:0.04em; }}
  h4 {{ margin:10px 0 6px 0; font-size:14px; color:#e2e8f0; }}
  .bar {{ display:flex; flex-wrap:wrap; gap:14px; background:var(--panel); border:1px solid var(--border); padding:10px 14px; border-radius:10px; margin-bottom:12px; font-size:13px; }}
  .tabs {{ display:flex; flex-wrap:wrap; gap:6px; margin-bottom:14px; }}
  .tab-btn {{ background:var(--panel); color:var(--muted); border:1px solid var(--border); border-radius:8px; padding:7px 12px; font-size:13px; font-weight:600; cursor:pointer; }}
  .tab-btn.active {{ background:#1e293b; color:var(--accent); border-color:var(--accent); }}
  .tab-pane {{ display:none; }} .tab-pane.active {{ display:block; }}
  .panel {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:16px; }}
  .toolbar {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:12px; align-items:center; }}
  .card {{ border-left:3px solid #334155; padding:10px 12px; margin-bottom:10px; background:var(--card); border-radius:8px; border:1px solid #1e2533; border-left-width:3px; }}
  .card.urgent {{ border-left-color:var(--warn); }}
  .card-accent {{ border-left-color:var(--accent); }}
  .stats-row {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(110px,1fr)); gap:8px; margin:10px 0; }}
  .stat {{ background:#161c28; border-radius:6px; padding:8px; text-align:center; }}
  .stat b {{ display:block; font-size:18px; color:var(--accent); }}
  .stat span {{ font-size:11px; color:var(--muted); }}
  .ok {{ color:var(--accent); font-weight:600; }} .warn {{ color:var(--warn); font-weight:600; }} .error {{ color:var(--err); font-weight:600; }} .muted {{ color:var(--muted); }}
  .warn-text {{ color:var(--warn); }}
  .row a {{ color:var(--link); text-decoration:none; font-weight:600; }} .row a:hover {{ text-decoration:underline; }}
  .badge {{ display:inline-block; font-size:11px; padding:2px 7px; border-radius:5px; background:#1e293b; color:#e2e8f0; margin-right:6px; }}
  .badge-warn {{ background:#451a03; color:#fde68a; }}
  .badge-ok {{ background:#064e3b; color:#6ee7b7; }}
  .badge-bteb {{ background:#7c4a03; color:#fde68a; font-weight:700; }}
  .badge-aperto {{ background:#4c1d95; color:#ddd6fe; font-weight:700; }}
  .badge-sector {{ background:#1f2937; color:#9ca3af; font-weight:700; }}
  .mini {{ padding:2px 7px; font-size:11px; border-radius:5px; }}
  .scope-box select {{ margin-left:6px; }}
  .scope-pill {{ background:#0f766e; color:#fff; border-radius:999px; padding:2px 9px; font-size:11px; font-weight:700; }}
  .meta {{ font-size:12px; color:var(--muted); margin-top:4px; }}
  .summary {{ font-size:13px; margin-top:6px; color:#cbd5e1; }}
  .action {{ font-size:12px; margin-top:4px; color:var(--accent); }}
  .btns {{ margin-top:8px; display:flex; gap:6px; flex-wrap:wrap; }}
  button {{ background:#1e293b; color:#e2e8f0; border:1px solid #334155; border-radius:6px; padding:5px 10px; font-size:12px; cursor:pointer; }}
  button:hover {{ background:#334155; }}
  button.primary {{ background:#0f766e; border-color:#14b8a6; color:#fff; }}
  form {{ display:flex; gap:8px; margin-bottom:12px; flex-wrap:wrap; }}
  input, select, textarea {{ background:var(--bg); color:var(--text); border:1px solid #334155; border-radius:6px; padding:6px 10px; font-size:13px; font-family:inherit; }}
  textarea {{ width:100%; }}
  ul {{ padding-left:18px; }}
  .todo-list, .clean-ul {{ list-style:none; padding-left:0; }}
  .todo-list li {{ padding:6px 4px; border-bottom:1px solid #1e2533; }}
  .todo-list li.done, li.done {{ opacity:0.5; text-decoration:line-through; }}
  .chk-row {{ display:flex; align-items:flex-start; gap:8px; cursor:pointer; }}
  .task-row {{ padding:8px 10px; margin-bottom:8px; background:var(--card); border-radius:8px; border:1px solid #1e2533; }}
  .chatlog {{ max-height:360px; overflow-y:auto; background:var(--card); border:1px solid #1e2533; border-radius:8px; padding:10px; margin-bottom:10px; }}
  .msg {{ margin-bottom:8px; padding:6px 10px; border-radius:8px; white-space:pre-wrap; }}
  .msg.user {{ background:#1e293b; }}
  .msg.assistant {{ background:#0f2926; }}
  .msg .who {{ font-size:11px; font-weight:700; text-transform:uppercase; color:var(--accent); margin-right:6px; }}
  .nl-title {{ font-size:18px; font-weight:700; margin-bottom:6px; }}
  code {{ background:#0b0e14; padding:1px 5px; border-radius:4px; font-size:12px; }}
  dialog {{ background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:12px; padding:18px; max-width:440px; width:92%; }}
  dialog::backdrop {{ background:rgba(0,0,0,0.65); }}
  .dlg-grid {{ display:flex; flex-direction:column; gap:10px; margin:10px 0; }}
</style></head><body><div class="wrap">
<div class="header">
  <h1>HomeOffice Cockpit</h1>
  <button onclick="location.reload()">↻ Actualizar</button>
</div>
<div class="bar">
  <div>Músculo IA: {muscle_badge}</div>
  <div>Salud: <a href="#dev" onclick="showTab('dev')" style="text-decoration:none">{doctor_badge}</a></div>
  <div>Correo: <b>{mail_cnt}</b></div>
  <div>AFAM: <b>{acad_cnt}</b></div>
  <div>BTEB: <b>{bteb_cnt}</b> · Aperto: <b>{aperto_cnt}</b> · Sector: <b>{sector_cnt}</b></div>
  <div class="scope-box">Proyecto:
    <select id="scope" onchange="setScope(this.value)">
      <option value="">Todos</option>
      <option value="bteb">BTEB</option>
      <option value="aperto">Aperto</option>
    </select>
  </div>
  <div>Tareas: <b>{counts['open_office_tasks']}</b> abiertas · <b>{counts.get('waiting_office_tasks', 0)}</b> en espera</div>
  <div>Pendientes IA: <b>{counts['pending_ai']}</b></div>
</div>
<div class="tabs" id="tabbar">
  <button class="tab-btn" data-tab="today" onclick="showTab('today')">1. Hoy ({today_page.get('open', 0)})</button>
  <button class="tab-btn" data-tab="newsletter" onclick="showTab('newsletter')">2. Boletín</button>
  <button class="tab-btn" data-tab="mail" onclick="showTab('mail')">3. Correo y Contactos ({mail_cnt})</button>
  <button class="tab-btn" data-tab="afam" onclick="showTab('afam')">4. AFAM ({acad_cnt})</button>
  <button class="tab-btn" data-tab="bteb" onclick="showTab('bteb')">5. BTEB ({bteb_cnt})</button>
  <button class="tab-btn" data-tab="aperto" onclick="showTab('aperto')">6. Aperto ({aperto_cnt})</button>
  <button class="tab-btn" data-tab="tasks" onclick="showTab('tasks')">7. Tareas ({counts['open_office_tasks']})</button>
  <button class="tab-btn" data-tab="dev" onclick="showTab('dev')">8. Dev y Salud</button>
  <button class="tab-btn" data-tab="chat" onclick="showTab('chat')">9. Chat</button>
  <button class="tab-btn" onclick="document.getElementById('menuDlg').showModal()">⋯ Menú</button>
</div>

<div id="pane-today" class="tab-pane panel"><h2>Hoy · Agenda del día</h2>{today_html}</div>

<div id="pane-newsletter" class="tab-pane panel">
  <div class="toolbar">
    <h2 style="margin:0;flex:1">Boletín Matutino ({html.escape(nl_name)})</h2>
    <button class="primary" onclick="refreshNewsletter()">Regenerar boletín</button>
  </div>
  {ragu_html}
  <div id="nl-body">{nl_html}</div>
</div>

<div id="pane-mail" class="tab-pane panel">
  <h2>Correo (Gmail + BTEB) y Bóveda de Contactos (15 años)</h2>
  {mail_status_html}
  {contacts_html}
  <div class="toolbar">
    <input id="q-mail" placeholder="Buscar remitente, asunto o proyecto…" oninput="filterDesk('mail')" style="flex:1;min-width:200px">
    <select id="f-mail" onchange="filterDesk('mail')"><option value="all" selected>Todos</option><option value="top">Prioritarios</option><option value="star">Marcados</option></select>
  </div>
  {mail_html}
</div>

<div id="pane-afam" class="tab-pane panel">
  <h2>Desk 1 · Radar AFAM y Academia</h2>
  {afam_ws_html}
  <div class="toolbar">
    <input id="q-afam" placeholder="Buscar conservatorio, código o plaza…" oninput="filterDesk('afam')" style="flex:1;min-width:200px">
    <select id="f-afam" onchange="filterDesk('afam')"><option value="top">Top</option><option value="all" selected>Todos</option><option value="star">Marcados</option></select>
  </div>
  {_render_desk_rows(acad, desk="afam", cfg=cfg)}
</div>

<div id="pane-bteb" class="tab-pane panel">
  <h2>BTEB · Barocktrompeten Ensemble Berlin</h2>
  <p class="muted">Tareas BTEB, lista compartida con Johann, correo BTEB Postfach y convocatorias del ensemble. Aislado de Aperto.</p>
  {bteb_ws_html}
  <div class="toolbar">
    <input id="q-bteb" placeholder="Buscar festival, convocatoria, órgano…" oninput="filterDesk('bteb')" style="flex:1;min-width:200px">
    <select id="f-bteb" onchange="filterDesk('bteb')"><option value="top">Top</option><option value="all" selected>Todos</option><option value="star">Marcados</option></select>
  </div>
  {_render_desk_rows(bteb_items, desk="bteb", cfg=cfg)}
</div>

<div id="pane-aperto" class="tab-pane panel">
  <h2>Aperto Artists · roster</h2>
  <p class="muted">Tareas Aperto, correo etiquetado y convocatorias de cámara/laúd/Voz Latina. Aislado de BTEB.</p>
  {aperto_ws_html}
  <div class="toolbar">
    <input id="q-aperto" placeholder="Buscar festival, laúd, tiorba…" oninput="filterDesk('aperto')" style="flex:1;min-width:200px">
    <select id="f-aperto" onchange="filterDesk('aperto')"><option value="top">Top</option><option value="all" selected>Todos</option><option value="star">Marcados</option></select>
  </div>
  {_render_desk_rows(aperto_items, desk="aperto", cfg=cfg)}
</div>

<div id="pane-tasks" class="tab-pane panel">
  <h2>Desk 3 · Tareas de Oficina</h2>
  <form onsubmit="addTask(event)">
    <input id="t_title" placeholder="Nueva tarea…" required style="flex:1;min-width:200px">
    <select id="t_proj">
      <option value="Aperto">Aperto</option><option value="BTEB">BTEB</option>
      <option value="AFAM">AFAM</option><option value="Personal">Personal</option>
      <option value="HomeOffice">HomeOffice</option><option value="HomeCloud">HomeCloud</option>
    </select>
    <input id="t_due" placeholder="YYYY-MM-DD" style="width:120px">
    <button type="submit" class="primary">+ Añadir</button>
  </form>
  <ul class="clean-ul">{task_rows}</ul>
  {waiting_html}
</div>

<div id="pane-dev" class="tab-pane panel"><h2>Desk 4 · Desarrollo y Salud del Servidor</h2>{dev_html}</div>

<div id="pane-chat" class="tab-pane panel">
  <h2>Chat de Oficina <span class="muted" style="font-size:12px">{chat_badge}</span></h2>
  <div id="chatlog" class="chatlog">{chat_html}</div>
  <form onsubmit="return sendChat(event)">
    <textarea id="chatmsg" rows="2" placeholder="Escribe en español… (Ctrl+Enter para enviar)" onkeydown="if(event.key==='Enter'&&(event.ctrlKey||event.metaKey)){{event.preventDefault();sendChat(event);}}"></textarea>
    <button type="submit" class="primary">Enviar</button>
    <span id="chatstate" class="muted"></span>
  </form>
</div>
</div>

<dialog id="editDlg">
  <form method="dialog" onsubmit="submitEdit(event)">
    <h3 style="margin-top:0">Editar tarea <span id="ed_id_lbl"></span></h3>
    <input type="hidden" id="ed_id">
    <div class="dlg-grid">
      <input id="ed_title" placeholder="Título" required>
      <select id="ed_proj">
        <option value="Aperto">Aperto</option><option value="BTEB">BTEB</option>
        <option value="AFAM">AFAM</option><option value="Personal">Personal</option>
        <option value="HomeOffice">HomeOffice</option><option value="HomeCloud">HomeCloud</option>
        <option value="General">General</option>
      </select>
      <input id="ed_due" placeholder="YYYY-MM-DD (vacío limpia)">
      <input id="ed_notes" placeholder="Notas / enlace / handoff">
    </div>
    <div class="btns">
      <button type="submit" class="primary">Guardar</button>
      <button type="button" onclick="document.getElementById('editDlg').close()">Cancelar</button>
    </div>
  </form>
</dialog>

<dialog id="menuDlg">
  <h3 style="margin-top:0">Funciones del cockpit</h3>
  <p class="muted">Lo mismo que la tecla <code>M</code> del cockpit de terminal.</p>
  <div class="dlg-grid">
    <div><b>Hoy</b> — marcar casillas, recargar la página TODO, nueva tarea.</div>
    <div><b>Correo · AFAM · BTEB · Aperto</b> — ★ destacar, aprobar, responder, descartar, clasificar proyecto (⇄), buscar, filtrar.</div>
    <div><b>Tareas</b> — nueva, editar, completar, aparcar en En espera, reabrir.</div>
    <div><b>Espina / Dev</b> — diagnóstico (Doctor), salud de repos y servidores, snapshot git.</div>
    <div><b>Sistema</b> — Boletín (regenerar), contactos 15 años, documentos (Paperless), chat de oficina.</div>
    <div><b>Proyecto</b> — el selector del encabezado enfoca Hoy y Tareas en BTEB o Aperto.</div>
  </div>
  <div class="btns">
    <button type="button" onclick="document.getElementById('menuDlg').close()">Cerrar</button>
  </div>
</dialog>

<dialog id="noteDlg">
  <form method="dialog" onsubmit="submitNote(event)">
    <h3 style="margin-top:0">Anotar tarea <span id="nt_id_lbl"></span></h3>
    <p class="muted">Se añade al historial con fecha y autor: no borra nada.</p>
    <input type="hidden" id="nt_id">
    <div class="dlg-grid">
      <input id="nt_body" placeholder="Comentario / decisión / por qué" required>
    </div>
    <div class="btns">
      <button type="submit" class="primary">Guardar nota</button>
      <button type="button" onclick="document.getElementById('noteDlg').close()">Cancelar</button>
    </div>
  </form>
</dialog>

<dialog id="waitDlg">
  <form method="dialog" onsubmit="submitWait(event)">
    <h3 style="margin-top:0">Aparcar en En espera</h3>
    <input type="hidden" id="wt_id">
    <div class="dlg-grid">
      <input id="wt_on" placeholder="Esperando a (persona o entidad)">
      <input id="wt_until" placeholder="Fecha de seguimiento YYYY-MM-DD (opcional)">
    </div>
    <div class="btns">
      <button type="submit" class="primary">Aparcar</button>
      <button type="button" onclick="document.getElementById('waitDlg').close()">Cancelar</button>
    </div>
  </form>
</dialog>

<script>
function showTab(name) {{
  const valid = ['today','newsletter','mail','afam','bteb','aperto','tasks','dev','chat'];
  const tab = valid.includes(name) ? name : 'today';
  document.querySelectorAll('.tab-btn').forEach(b => b.classList.toggle('active', b.dataset.tab === tab));
  document.querySelectorAll('.tab-pane').forEach(p => p.classList.toggle('active', p.id === 'pane-' + tab));
  try {{ localStorage.setItem('ho_tab', tab); }} catch (e) {{}}
}}
(function() {{
  const hash = (location.hash || '').replace('#','');
  const saved = hash || (function(){{ try {{ return localStorage.getItem('ho_tab'); }} catch(e){{ return ''; }} }})() || 'today';
  showTab(saved);
}})();

function filterDesk(desk) {{
  const q = (document.getElementById('q-' + desk).value || '').toLowerCase();
  const f = document.getElementById('f-' + desk).value;
  document.querySelectorAll(".filterable[data-desk='" + desk + "']").forEach(el => {{
    const mq = !q || (el.dataset.q || '').includes(q);
    const mf = f === 'all' || (f === 'top' && el.dataset.top === '1') || (f === 'star' && el.dataset.star === '1');
    el.style.display = (mq && mf) ? '' : 'none';
  }});
}}

async function toggleToday(rowId) {{
  await fetch('/api/today/toggle', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{row_id: rowId}})}});
  location.reload();
}}
async function refreshNewsletter() {{
  await fetch('/api/newsletter/refresh', {{method:'POST'}});
  location.reload();
}}
async function setProject(id, project) {{
  await fetch('/api/items/' + id + '/project', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{project}})}});
  location.reload();
}}
function setScope(value) {{
  try {{ localStorage.setItem('ho_scope', value); }} catch (e) {{}}
  applyScope(value);
}}
function applyScope(value) {{
  const scope = value === undefined ? (function(){{ try {{ return localStorage.getItem('ho_scope') || ''; }} catch(e){{ return ''; }} }})() : value;
  document.querySelectorAll('[data-project]').forEach(el => {{
    const p = el.dataset.project || '';
    const show = !scope || !p || p === 'both' || p === scope;
    if (!show) {{ el.dataset.hiddenByScope = '1'; el.style.display = 'none'; }}
    else if (el.dataset.hiddenByScope) {{ delete el.dataset.hiddenByScope; el.style.display = ''; }}
  }});
}}
document.addEventListener('DOMContentLoaded', function() {{
  const sel = document.getElementById('scope');
  let saved = '';
  try {{ saved = localStorage.getItem('ho_scope') || ''; }} catch(e) {{}}
  if (sel) {{
    sel.value = saved;
    // si el usuario abre directamente una pestaña de proyecto, acompáñala
    if (location.hash === '#bteb' || location.hash === '#aperto') {{ sel.value = location.hash.slice(1); }}
  }}
  applyScope();
}});
async function setState(id, state) {{
  await fetch('/api/items/' + id + '/state', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{state}})}});
  location.reload();
}}
async function addTask(e) {{
  e.preventDefault();
  await fetch('/api/tasks', {{method:'POST', headers:{{'Content-Type':'application/json'}}, body:JSON.stringify({{
    title: document.getElementById('t_title').value,
    project: document.getElementById('t_proj').value,
    due_date: document.getElementById('t_due').value
  }})}});
  location.reload();
}}
async function doneTask(id) {{
  await fetch('/api/tasks/' + id + '/done', {{method:'POST'}});
  location.reload();
}}
async function reopenTask(id) {{
  await fetch('/api/tasks/' + id + '/reopen', {{method:'POST'}});
  location.reload();
}}
function openEditModal(t) {{
  document.getElementById('ed_id').value = t.id;
  document.getElementById('ed_id_lbl').textContent = '#' + t.id;
  document.getElementById('ed_title').value = t.title || '';
  document.getElementById('ed_proj').value = t.project || 'General';
  document.getElementById('ed_due').value = t.due_date || '';
  document.getElementById('ed_notes').value = t.notes || '';
  document.getElementById('editDlg').showModal();
}}
async function submitEdit(e) {{
  e.preventDefault();
  const id = document.getElementById('ed_id').value;
  await fetch('/api/tasks/' + id + '/edit', {{method:'POST', headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{
      title: document.getElementById('ed_title').value,
      project: document.getElementById('ed_proj').value,
      due_date: document.getElementById('ed_due').value,
      notes: document.getElementById('ed_notes').value
    }})}});
  location.reload();
}}
function openNoteModal(id) {{
  document.getElementById('nt_id').value = id;
  document.getElementById('nt_id_lbl').textContent = '#' + id;
  document.getElementById('nt_body').value = '';
  document.getElementById('noteDlg').showModal();
}}
async function submitNote(e) {{
  e.preventDefault();
  const id = document.getElementById('nt_id').value;
  const body = document.getElementById('nt_body').value.trim();
  if (!body) return;
  await fetch('/api/tasks/' + id + '/note', {{method:'POST', headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{body}})}});
  location.reload();
}}
function openWaitModal(t) {{
  document.getElementById('wt_id').value = t.id;
  document.getElementById('wt_on').value = t.waiting_on || '';
  document.getElementById('wt_until').value = t.due_date || '';
  document.getElementById('waitDlg').showModal();
}}
async function submitWait(e) {{
  e.preventDefault();
  const id = document.getElementById('wt_id').value;
  await fetch('/api/tasks/' + id + '/wait', {{method:'POST', headers:{{'Content-Type':'application/json'}},
    body:JSON.stringify({{
      waiting_on: document.getElementById('wt_on').value,
      until_date: document.getElementById('wt_until').value
    }})}});
  location.reload();
}}
async function sendChat(e) {{
  e.preventDefault();
  const box = document.getElementById('chatmsg');
  const msg = box.value.trim();
  if (!msg) return false;
  const state = document.getElementById('chatstate');
  const log = document.getElementById('chatlog');
  box.value = '';
  log.innerHTML += '<div class="msg user"><span class="who">Tú</span> ' + msg.replace(/[<>&]/g, c => ({{'<':'&lt;','>':'&gt;','&':'&amp;'}}[c])) + '</div>';
  log.scrollTop = log.scrollHeight;
  state.textContent = 'Pensando…';
  try {{
    const r = await fetch('/api/chat', {{method:'POST', headers:{{'Content-Type':'application/json'}},
      body:JSON.stringify({{message: msg, thread: 'office'}})}});
    const d = await r.json();
    log.innerHTML += '<div class="msg assistant"><span class="who">Oficina · ' + (d.seconds||'?') + 's</span> ' +
      String(d.reply||'').replace(/[<>&]/g, c => ({{'<':'&lt;','>':'&gt;','&':'&amp;'}}[c])) + '</div>';
    log.scrollTop = log.scrollHeight;
    state.textContent = d.ok ? '' : 'error — revisa el registro';
  }} catch (err) {{ state.textContent = 'error de red'; }}
  return false;
}}
</script></body></html>"""


class _HomeOfficeHTTPServer(ThreadingHTTPServer):
    request_queue_size = 64
    daemon_threads = True


def create_server(
    cfg: dict[str, Any],
    host: str | None = None,
    port: int | None = None,
) -> ThreadingHTTPServer:
    bind_host = cfg.get("web", {}).get("host", "0.0.0.0") if host is None else host
    bind_port = int(cfg.get("web", {}).get("port", 4003)) if port is None else int(port)

    auth_user = str(cfg.get("web", {}).get("user") or "")
    auth_pass = str(cfg.get("web", {}).get("pass") or "")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _require_auth(self) -> bool:
            """HTTP Basic auth when web.pass is configured (2026-12-16 audit)."""
            if not auth_pass:
                return True
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                self._send_401()
                return False
            try:
                raw = base64.b64decode(header[6:].strip()).decode("utf-8", errors="strict")
            except Exception:  # noqa: BLE001
                self._send_401()
                return False
            if not hmac.compare_digest(raw, f"{auth_user}:{auth_pass}"):
                self._send_401()
                return False
            return True

        def _send_401(self) -> None:
            self.send_response(401)
            self.send_header("WWW-Authenticate", 'Basic realm="HomeOffice"')
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send_json(self, code: int, data: Any) -> None:
            raw = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if not self._require_auth():
                return
            parsed = urllib.parse.urlparse(self.path)
            qs = urllib.parse.parse_qs(parsed.query)
            with Database(cfg["db_path"]) as db:
                if parsed.path in ("/", "/index.html"):
                    body = _render_html(cfg, db).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif parsed.path in ("/health", "/api/status"):
                    self._send_json(200, {"status": "ok", "counts": db.summary_counts(), "muscle": check_muscle(cfg)})
                elif parsed.path == "/api/today":
                    try:
                        page = todaymod.load(cfg.get("brain_shared_dir", ""))
                    except Exception as exc:  # noqa: BLE001
                        page = {
                            "day": date.today().isoformat(),
                            "path": "",
                            "items": [],
                            "waiting": [],
                            "decisions": [],
                            "verlauf": [],
                            "open": 0,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    page_path = str(page.get("path") or "")
                    ordered_items = []
                    for it in todaymod.ordered(list(page.get("items") or [])):
                        row = dict(it)
                        row["project_key"] = projmod.normalize_name(row.get("project"))
                        row["targets"] = _extract_today_targets(cfg, page_path, row)
                        ordered_items.append(row)
                    out = dict(page)
                    out["items"] = ordered_items
                    self._send_json(200, out)
                elif parsed.path == "/api/items":
                    desk = qs.get("desk", [None])[0]
                    inc_raw = str(qs.get("include_dismissed", ["0"])[0]).strip().lower()
                    include_dismissed = inc_raw in ("1", "true", "yes")
                    try:
                        limit = max(1, min(1000, int(qs.get("limit", ["400"])[0])))
                    except ValueError:
                        limit = 400
                    rows = db.list_items(desk=desk, include_dismissed=include_dismissed, limit=limit)
                    enriched: list[dict[str, Any]] = []
                    offsplit_sector = 0
                    for it in rows:
                        row = dict(it)
                        pkey = projmod.classify(cfg, row)
                        row["classified_project"] = pkey
                        row["project_badge"] = projmod.badge(pkey)
                        if row.get("desk") == "academic":
                            text = f"{row.get('title') or ''} {row.get('institution') or ''} {row.get('ai_summary') or ''}"
                            row["puntual_hits"] = academic_puntual_hits(cfg, text)
                        if row.get("desk") == "agency" and pkey == projmod.NONE_OF:
                            offsplit_sector += 1
                        row["targets"] = (
                            [{"kind": "url", "value": row["url"]}] if (row.get("url") or "").strip() else []
                        )
                        enriched.append(row)
                    if str(qs.get("wrapped", ["0"])[0]).strip() in ("1", "true"):
                        self._send_json(200, {"items": enriched, "offsplit_sector_count": offsplit_sector})
                    else:
                        self._send_json(200, enriched)
                elif parsed.path == "/api/tasks":
                    today_iso = date.today().isoformat()
                    open_tasks = db.list_tasks(status="open")
                    due_waiting = db.list_waiting_tasks(due_on_or_before=today_iso)
                    all_waiting = db.list_waiting_tasks()
                    due_ids = {int(t["id"]) for t in due_waiting}
                    parked_waiting = [t for t in all_waiting if int(t["id"]) not in due_ids]
                    all_ids = [int(t["id"]) for t in [*due_waiting, *open_tasks, *parked_waiting]]
                    notes_raw = db.task_notes_map(all_ids, limit=10)
                    notes_map = {str(k): v for k, v in notes_raw.items()}

                    def _enrich_task(t: dict[str, Any]) -> dict[str, Any]:
                        row = dict(t)
                        row["project_key"] = projmod.normalize_name(row.get("project"))
                        row["targets"] = _extract_task_targets(cfg, row)
                        return row

                    self._send_json(
                        200,
                        {
                            "open": [_enrich_task(t) for t in open_tasks],
                            "due_waiting": [_enrich_task(t) for t in due_waiting],
                            "parked_waiting": [_enrich_task(t) for t in parked_waiting],
                            "notes_map": notes_map,
                            "anna_todos": _read_agency_todo_highlights(cfg.get("brain_shared_dir", ""), max_items=8),
                            "bteb_shared_todos": read_bteb_shared_todos(cfg.get("brain_shared_dir", "")),
                            "brain_highlights": _read_open_brain_tasks(cfg.get("brain_shared_dir", ""), max_items=8),
                        },
                    )
                elif parsed.path == "/api/spine":
                    flt = str(qs.get("filter", ["active"])[0] or "active").strip().lower()
                    if flt not in ("active", "task", "lead", "title", "document"):
                        flt = "active"
                    odb_file = _office_db_path(cfg, db)
                    m_errs, m_last = mirror_errors(db.mirror_log_path)
                    if not odb_file.is_file():
                        self._send_json(
                            200,
                            {
                                "exists": False,
                                "entities": [],
                                "projects": {},
                                "mirror_errors": {"count": m_errs, "last": m_last},
                            },
                        )
                        return
                    conn = odb.connect(str(odb_file))
                    try:
                        projects = {r["key"]: dict(r) for r in conn.execute("SELECT * FROM projects").fetchall()}
                        if flt == "active":
                            sql = (
                                "SELECT * FROM entities "
                                "WHERE status NOT IN ('done','dropped','excluded','dismissed','applied') "
                                "ORDER BY (due_date IS NULL OR due_date = ''), due_date ASC, kind ASC, id DESC LIMIT 200"
                            )
                            entities = [dict(r) for r in conn.execute(sql).fetchall()]
                        else:
                            sql = (
                                "SELECT * FROM entities WHERE kind = ? "
                                "AND status NOT IN ('done','dropped','excluded','dismissed') "
                                "ORDER BY (due_date IS NULL OR due_date = ''), due_date ASC, COALESCE(score, -1) DESC, id DESC LIMIT 200"
                            )
                            entities = [dict(r) for r in conn.execute(sql, (flt,)).fetchall()]
                    finally:
                        conn.close()
                    for ent in entities:
                        ent_targets: list[dict[str, str]] = []
                        try:
                            payload = json.loads(ent.get("payload_json") or "{}")
                        except json.JSONDecodeError:
                            payload = {}
                        if payload.get("url"):
                            ent_targets.append({"kind": "url", "value": str(payload["url"])})
                        for t in _extract_task_targets(cfg, {"notes": ent.get("notes") or ""}):
                            if t not in ent_targets:
                                ent_targets.append(t)
                        ent["targets"] = ent_targets
                    self._send_json(
                        200,
                        {
                            "exists": True,
                            "entities": entities,
                            "projects": projects,
                            "mirror_errors": {"count": m_errs, "last": m_last},
                        },
                    )
                elif parsed.path == "/api/brain":
                    stale_raw = str(qs.get("stale", ["0"])[0]).strip().lower()
                    stale_only = stale_raw in ("1", "true", "yes")
                    q_text = str(qs.get("q", [""])[0] or "")
                    try:
                        page = brainmod.load(cfg.get("brain_shared_dir", ""))
                    except Exception as exc:  # noqa: BLE001
                        page = {"path": "", "day": date.today().isoformat(), "items": [], "sections": [], "stale": 0, "error": str(exc)}
                    all_items = list(page.get("items") or [])
                    ordered = brainmod.ordered(page, stale_only=stale_only, query=q_text)
                    self._send_json(
                        200,
                        {
                            "path": page.get("path") or "",
                            "day": page.get("day") or date.today().isoformat(),
                            "stale": int(page.get("stale") or 0),
                            "total": len(all_items),
                            "open": sum(1 for x in all_items if not x.get("done")),
                            "error": page.get("error") or "",
                            "items": ordered,
                        },
                    )
                elif parsed.path == "/api/chat/history":
                    thread = str(qs.get("thread", ["office"])[0] or "office")
                    try:
                        limit = max(1, min(100, int(qs.get("limit", ["30"])[0])))
                    except ValueError:
                        limit = 30
                    cfg_for_chat = dict(cfg)
                    cfg_for_chat.setdefault("office", {})["db_path"] = (
                        (cfg.get("office") or {}).get("db_path") or str(db.office_db_path)
                    )
                    msgs = chat_history(cfg_for_chat, thread=thread, limit=limit)
                    conf = chat_cfg(cfg)
                    self._send_json(
                        200,
                        {
                            "thread": thread,
                            "messages": msgs,
                            "model": conf.get("model") or "deepseek-flash",
                            "tools": conf.get("tools") or "read-only",
                        },
                    )
                elif parsed.path == "/api/update/status":
                    self._send_json(200, _update_snapshot())
                elif parsed.path == "/api/dev":
                    self._send_json(200, collect_dev_status(cfg, db))
                elif parsed.path == "/api/doctor":
                    self._send_json(200, run_doctor(cfg, db))
                elif parsed.path == "/api/overview":
                    self._send_json(200, build_overview(cfg, db))
                elif parsed.path == "/api/mail/status":
                    self._send_json(200, mailmod.mail_status(cfg, db))
                elif parsed.path == "/api/projects":
                    scope = str(qs.get("scope", [""])[0] or "").strip().lower()
                    shared_dir = Path(str(cfg.get("brain_shared_dir") or Path(cfg.get("output_dir") or ".").parent)).expanduser()
                    projects = agproj.list_projects(shared_dir, scope=scope if scope in agproj.SCOPES else "")
                    by_scope = {
                        s: [p for p in projects if p.get("scope") == s]
                        for s in (*agproj.SCOPES, "other")
                    }
                    recent_all = agproj.recent_work_by_scope(analyze_recent_work(shared_dir, db), shared_dir)
                    if scope in agproj.SCOPES:
                        recent_all = {scope: recent_all.get(scope) or []}
                    self._send_json(
                        200,
                        {
                            "generated_at": utc_now(),
                            "projects": projects,
                            "by_scope": by_scope,
                            "recent": recent_all,
                            "counts": {
                                s: {
                                    "projects": len(by_scope.get(s) or []),
                                    "open_tasks": sum(int((p.get("progress") or {}).get("open") or 0) for p in by_scope.get(s) or []),
                                }
                                for s in (*agproj.SCOPES, "other")
                            },
                        },
                    )
                elif parsed.path == "/api/reads":
                    self._send_json(200, {"marks": db.read_marks_map()})
                elif parsed.path == "/api/plans":
                    self._send_json(200, {"plans": db.plans_map()})
                elif parsed.path == "/api/file":
                    raw_path = str(qs.get("path", [""])[0] or "")
                    target = _safe_brain_file(cfg, raw_path)
                    if target is None:
                        self._send_json(404, {"ok": False, "error": "archivo no disponible o fuera del Brain"})
                        return
                    suffix = target.suffix.lower()
                    try:
                        size = target.stat().st_size
                        if size > 2_000_000:
                            self._send_json(400, {"ok": False, "error": "archivo demasiado grande para el visor (máx 2 MB)"})
                            return
                        content = target.read_text(encoding="utf-8", errors="replace")
                        mtime = date.fromtimestamp(target.stat().st_mtime).isoformat()
                    except OSError as exc:
                        self._send_json(500, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "path": str(target),
                            "name": target.name,
                            "content": content,
                            "lines": len(content.splitlines()),
                            "mtime": mtime,
                            "markdown": suffix in (".md", ".markdown", ".txt"),
                        },
                    )
                elif parsed.path == "/api/newsletter":
                    name, md = _load_newsletter_md(cfg, db)
                    self._send_json(200, {"file": name, "markdown": md})
                elif parsed.path == "/api/contacts/summary":
                    self._send_json(200, load_contacts_summary(cfg) or {"error": "not exported"})
                else:
                    self._send_json(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._require_auth():
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
            parts = [p for p in self.path.strip("/").split("/") if p]
            with Database(cfg["db_path"]) as db:
                if parts == ["api", "reads"]:
                    state = str(body.get("state") or "").strip().lower()
                    if state not in ("read", "unread", ""):
                        self._send_json(400, {"ok": False, "error": "estado inválido"})
                        return
                    keys = body.get("keys")
                    if not isinstance(keys, list):
                        keys = [body.get("key")] if body.get("key") else []
                    clean = [str(k) for k in keys if str(k or "").strip()]
                    n = db.set_read_marks(clean, state)
                    self._send_json(200, {"ok": True, "updated": n, "marks": db.read_marks_map()})
                elif parts == ["api", "plans"]:
                    key = str(body.get("key") or "").strip()
                    if not key:
                        self._send_json(400, {"ok": False, "error": "clave requerida"})
                        return
                    ok = db.set_plan(key, str(body.get("body") or ""))
                    self._send_json(200 if ok else 400, {"ok": ok, "plans": db.plans_map()})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "items" and parts[3] == "state":
                    try:
                        ok = db.set_user_state(int(parts[2]), body.get("state", "new"))
                    except ValueError as exc:
                        self._send_json(400, {"ok": False, "error": str(exc)})
                        return
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "items" and parts[3] == "project":
                    project = str(body.get("project") or "")
                    if project not in ("", "bteb", "aperto", "both", "none"):
                        self._send_json(400, {"ok": False, "error": "proyecto inválido"})
                        return
                    ok = db.set_item_project(int(parts[2]), project)
                    self._send_json(200 if ok else 404, {"ok": ok, "project": project})
                elif parts == ["api", "today", "toggle"]:
                    page = todaymod.load(cfg.get("brain_shared_dir", ""))
                    if not page.get("path"):
                        self._send_json(404, {"ok": False, "error": "sin página TODO"})
                        return
                    res = todaymod.toggle(page["path"], int(body.get("row_id", 0)))
                    self._send_json(200 if res.get("ok") else 400, res)
                elif parts == ["api", "today", "note"]:
                    page = todaymod.load(cfg.get("brain_shared_dir", ""))
                    if not page.get("path"):
                        self._send_json(404, {"ok": False, "error": "sin página TODO"})
                        return
                    author = str(body.get("author") or "").strip() or _default_author()
                    res = todaymod.add_note(page["path"], str(body.get("body") or ""), author=author)
                    self._send_json(201 if res.get("ok") else 400, res)
                elif parts == ["api", "newsletter", "refresh"]:
                    res = build_newsletter(cfg, db, write=True)
                    self._send_json(200, {"ok": True, "date": res["date"], "path": res.get("newsletter_path")})
                elif parts == ["api", "tasks"]:
                    tid = db.add_task(
                        body.get("title", ""),
                        body.get("project", "General"),
                        body.get("due_date", ""),
                        body.get("priority", "normal"),
                        notes=str(body.get("notes") or ""),
                        owner=str(body.get("owner") or ""),
                    )
                    self._send_json(201, {"id": tid})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "done":
                    ok = db.complete_task(int(parts[2]))
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "wait":
                    until = body.get("until_date")
                    ok = db.wait_task(
                        int(parts[2]),
                        waiting_on=body.get("waiting_on", ""),
                        until_date=until if until is not None else None,
                    )
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "reopen":
                    ok = db.reopen_task(int(parts[2]))
                    self._send_json(200 if ok else 404, {"ok": ok})
                elif parts == ["api", "doctor"]:
                    self._send_json(200, run_doctor(cfg, db))
                elif parts == ["api", "chat"]:
                    msg = (body.get("message") or "").strip()
                    if not msg:
                        self._send_json(400, {"ok": False, "reply": "mensaje vacío"})
                        return
                    cfg_for_chat = dict(cfg)
                    cfg_for_chat.setdefault("office", {})["db_path"] = (
                        (cfg.get("office") or {}).get("db_path") or str(db.office_db_path)
                    )
                    res = chat_ask(cfg_for_chat, msg, thread=body.get("thread") or "office")
                    self._send_json(200, res)
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "note":
                    author = str(body.get("author") or "").strip() or _default_author()
                    nid = db.add_task_note(int(parts[2]), str(body.get("body") or ""), author=author)
                    self._send_json(201 if nid else 400, {"ok": bool(nid), "note_id": nid})
                elif len(parts) == 4 and parts[0] == "api" and parts[1] == "tasks" and parts[3] == "edit":
                    fields = {k: body.get(k, "") for k in ("title", "project", "due_date", "notes") if k in body}
                    ok = db.update_task(int(parts[2]), **fields) if fields else False
                    self._send_json(200 if ok else 400, {"ok": ok})
                elif parts == ["api", "spine", "migrate"]:
                    odb_file = _office_db_path(cfg, db)
                    conn = odb.connect(str(odb_file))
                    try:
                        officemod.migrate_projects(conn)
                        st_t = officemod.migrate_tasks(conn, str(db.path))
                        st_l = officemod.migrate_leads(conn, str(db.path))
                        conn.commit()
                    finally:
                        conn.close()
                    self._send_json(200, {"ok": True, "tasks": st_t["rows"], "leads": st_l["rows"]})
                elif parts == ["api", "spine", "project"]:
                    uid = str(body.get("uid") or "").strip()
                    current = str(body.get("current_project") or "").strip().lower()
                    target = str(body.get("target_project") or "").strip().lower()
                    if not uid or not target:
                        self._send_json(400, {"ok": False, "error": "uid y target_project requeridos"})
                        return
                    odb_file = _office_db_path(cfg, db)
                    if not odb_file.is_file():
                        self._send_json(404, {"ok": False, "error": "sin office.db"})
                        return
                    conn = odb.connect(str(odb_file))
                    try:
                        odb.enqueue_op(
                            conn,
                            project=current or target,
                            action="set_project",
                            target_uid=uid,
                            args={"target_project": target},
                        )
                        res = odb.apply_pending_ops(conn)
                    finally:
                        conn.close()
                    self._send_json(
                        200,
                        {
                            "ok": bool(res.get("applied")),
                            "firewall_blocked": bool(res.get("rejected")),
                            **res,
                        },
                    )
                elif parts == ["api", "brain", "done"]:
                    try:
                        line = int(body.get("line") or 0)
                    except (TypeError, ValueError):
                        line = 0
                    res = brainmod.complete(cfg.get("brain_shared_dir", ""), line)
                    self._send_json(200 if res.get("ok") else 400, res)
                elif parts == ["api", "brain", "note"]:
                    try:
                        line = int(body.get("line") or 0)
                    except (TypeError, ValueError):
                        line = 0
                    author = str(body.get("author") or "").strip() or f"ho tui · {_default_author()}"
                    res = brainmod.annotate(
                        cfg.get("brain_shared_dir", ""),
                        line,
                        str(body.get("body") or ""),
                        author=author,
                    )
                    self._send_json(201 if res.get("ok") else 400, res)
                elif parts == ["api", "docs", "search"]:
                    query = str(body.get("query") or "").strip()
                    if not query:
                        self._send_json(400, {"ok": False, "results": [], "error": "consulta vacía"})
                        return
                    top = int(body.get("top") or 8)
                    engine = str(body.get("engine") or "auto").strip().lower()
                    if engine and engine != "auto":
                        ok, results, err = search_documents(cfg, query, top=top, engine=engine)
                    else:
                        ok, results, err = search_documents(cfg, query, top=top)
                    self._send_json(200, {"ok": ok, "engine": engine, "results": results, "error": err})
                elif parts == ["api", "dev", "snapshot"]:
                    snap = write_repo_snapshot(cfg)
                    self._send_json(200, {"ok": True, **snap})
                elif parts == ["api", "update"]:
                    refresh_mail = bool(body.get("refresh_mail", True))
                    with _UPDATE_LOCK:
                        already = bool(_UPDATE_STATE["running"])
                        if not already:
                            _UPDATE_STATE.update(
                                running=True,
                                started_at=utc_now(),
                                finished_at="",
                                status="Iniciando actualización…",
                                error="",
                            )
                            t = threading.Thread(
                                target=_run_update_worker,
                                args=(cfg, refresh_mail),
                                name="ho-web-update",
                                daemon=True,
                            )
                            t.start()
                        snap = dict(_UPDATE_STATE)
                    self._send_json(202 if not already else 200, {"started": not already, "state": snap})
                else:
                    self._send_json(404, {"error": "not found"})

    return _HomeOfficeHTTPServer((bind_host, bind_port), Handler)


def serve_dashboard(cfg: dict[str, Any]) -> None:
    server = create_server(cfg)
    host, port = server.server_address[:2]
    print(f"HomeOffice Assistant cockpit listening on http://{host}:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.server_close()
