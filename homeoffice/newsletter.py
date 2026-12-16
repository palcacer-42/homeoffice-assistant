"""Boletín Matutino (`ho newsletter`) — la página diaria por categorías para leer con el café.

Determinista y sin LLM: el timer `ho digest` (07:30) lo genera incluso si el Mac o el
Ryzen duermen. Combina la agenda de hoy, decisiones abiertas (incluidos handoffs de
INBOX/), la actividad de ayer agrupada por categorías (tareas + PROJECTS + NOTES +
turnos), la inteligencia de correo y la bóveda de 15 años (sin PII), y el estado por
áreas (AFAM, Agencias, En espera, Dev/Salud).

Salida: HOMEOFFICE/newsletter/YYYY-MM-DD.md
"""

from __future__ import annotations

import json
import re
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from .contacts import load_summary as load_contacts_summary
from . import mail as mailmod
from .notify import write_markdown
from .overview import (
    CATEGORY_ORDER,
    analyze_recent_work,
    categorize_text as _categorize_text,
    collect_project_states,
    collect_ragu_intel,
)

WEEKDAYS = ("Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo")


# ── helpers markdown ──────────────────────────────────────────────────────────


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _section(md: str, *headings: str) -> list[str]:
    """Devuelve las líneas bajo cualquiera de los encabezados `## <heading>`."""
    out: list[str] = []
    inside = False
    targets = tuple(h.lower() for h in headings)
    for line in md.splitlines():
        if line.startswith("## "):
            title = line[3:].strip().lower()
            inside = any(title.startswith(t) for t in targets)
            continue
        if inside:
            out.append(line)
    return out


def _bullets(lines: list[str]) -> list[str]:
    out = []
    for ln in lines:
        s = ln.strip()
        if s.startswith(("- ", "* ")) or re.match(r"^\d+[.)]\s", s):
            out.append(s)
    return out


def _checkbox(lines: list[str], mark: str) -> list[str]:
    want = f"- [{mark}]"
    return [ln.strip() for ln in lines if ln.strip().lower().startswith(want)]


def _short(line: str, limit: int = 160) -> str:
    line = re.sub(r"\s+", " ", line).strip()
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


def _de_md(line: str) -> str:
    line = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
    line = re.sub(r"`(.+?)`", r"\1", line)
    line = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", line)
    return line


def _clean_todo_line(raw: str) -> str:
    s = _de_md(raw)
    s = re.sub(r"^-\s*\[[ xX]\]\s*", "", s).strip()
    s = s.replace("/media/naranja/Antigravity_Brain/SHARED/", "SHARED/")
    s = s.replace("/srv/homeoffice/Antigravity_Brain/SHARED/", "SHARED/")
    s = s.replace("APPROVAL NEEDED: yes", "APROBACIÓN: sí")
    s = s.replace("APPROVAL NEEDED: no", "APROBACIÓN: no")
    return _short(s, 170)


# `_categorize_text` imported from `.overview` above.


# ── lectores de fuentes ───────────────────────────────────────────────────────


def _deadlines(briefing: str, desk_filter: str | None = None, limit: int = 5) -> list[str]:
    out: list[str] = []
    for ln in _bullets(_section(briefing, "Upcoming Deadlines", "Próximos plazos")):
        m = re.match(r"-\s*\*\*(\d{4}-\d{2}-\d{2}) \((-?\d+)d\)\*\*\s*—\s*\[(.+?)\]\([^)]+\)\s*(?:\(`([^`]+)`\))?", ln)
        if m:
            d_str, days_s, title, desk = m.group(1), m.group(2), m.group(3), (m.group(4) or "")
            if desk_filter and desk and desk != desk_filter:
                continue
            out.append(f"{_de_md(title)[:85]} — {d_str} ({days_s}d)")
        elif not desk_filter:
            out.append(_de_md(ln)[2:])
        if len(out) >= limit:
            break
    return out


def _radar_by_desk(briefing: str) -> dict[str, list[str]]:
    """Extrae top hits del Desk 1 (academic) y Desk 2 (agency) por separado."""
    res: dict[str, list[str]] = {"academic": [], "agency": []}
    for desk_key, headings in (
        ("academic", ("Desk 1",)),
        ("agency", ("Desk 2",)),
    ):
        sec_lines = _section(briefing, *headings)
        for idx, ln in enumerate(sec_lines):
            m = re.match(r"-\s*\*\*\[(\d+)/100\]\*\*\s*\[(.+?)\]\((https?://\S+)\)", ln.strip())
            if not m:
                continue
            score, title = int(m.group(1)), m.group(2)
            if score < 70:
                continue
            nxt = sec_lines[idx + 1] if idx + 1 < len(sec_lines) else ""
            dl = re.search(r"Deadline:\s*\*?\*?(\d{4}-\d{2}-\d{2})", f"{ln} {nxt}")
            tail = f" · hasta {dl.group(1)}" if dl else ""
            res[desk_key].append(f"[{score}] {_de_md(title)[:90]}{tail}")
            if len(res[desk_key]) >= 4:
                break
    return res


def _done_tasks(db: Any, day: date) -> list[tuple[str, str]]:
    if db is None:
        return []
    try:
        rows = db.conn.execute(
            "SELECT title, project FROM office_tasks "
            "WHERE status = 'done' AND substr(updated_at, 1, 10) = ? "
            "ORDER BY updated_at DESC LIMIT 15",
            (day.isoformat(),),
        ).fetchall()
    except Exception:
        return []
    return [(r["project"] or "General", r["title"]) for r in rows]


def _due_today(db: Any, day: date) -> list[str]:
    if db is None:
        return []
    try:
        rows = db.conn.execute(
            "SELECT title, project, waiting_on, due_date, status FROM office_tasks "
            "WHERE status IN ('open', 'waiting') AND due_date != '' AND due_date <= ? "
            "ORDER BY due_date ASC, id ASC LIMIT 8",
            (day.isoformat(),),
        ).fetchall()
    except Exception:
        return []
    out: list[str] = []
    for r in rows:
        if r["status"] == "waiting":
            who = f" · esperando a {r['waiting_on']}" if r["waiting_on"] else ""
            out.append(f"⏳ [{r['project'] or 'General'}] {r['title']}{who} ({r['due_date']})")
        else:
            out.append(f"[{r['project'] or 'General'}] {r['title']} ({r['due_date']})")
    return out


def _waiting_db(db: Any) -> list[str]:
    if db is None:
        return []
    try:
        rows = db.list_waiting_tasks()
    except Exception:
        return []
    out: list[str] = []
    for r in rows[:6]:
        who = f"esperando a {r['waiting_on']}" if (r.get("waiting_on") or "").strip() else "en espera"
        dl = f" · seguimiento {r['due_date']}" if r.get("due_date") else ""
        out.append(f"⏳ [{r.get('project') or 'General'}] {r['title']} — {who}{dl}")
    return out


def _shift_summary(log: str, day: date) -> list[str]:
    """Resume turnos de `day`, agrupando turnos automáticos sin cambios."""
    out: list[str] = []
    quiet_count = 0
    head = day.isoformat()
    for ln in log.splitlines():
        if not ln.startswith(head):
            continue
        parts = [p.strip() for p in ln.split("|", 3)]
        if len(parts) < 4:
            continue
        stamp, shift, status, raw_sum = parts[0], parts[1], parts[2], parts[3]
        if "(no SUMMARY block)" in raw_sum and status == "ok":
            quiet_count += 1
            continue
        summary = re.sub(r"\s+", " ", raw_sum)
        summary = re.sub(r"^SUMMARY:\s*", "", summary)[:130]
        out.append(f"{stamp[11:16]} · {shift} · {status} — {summary}")
    if quiet_count:
        out.append(f"{quiet_count} turno(s) sin bloque SUMMARY (revisar SHIFT-LOG)")
    return out


def _project_logs_for_day(shared_dir: Path, day: date) -> list[tuple[str, str]]:
    """Lee encabezados fechados `## YYYY-MM-DD — ...` en PROJECTS/*.md."""
    proj_dir = shared_dir / "PROJECTS"
    if not proj_dir.is_dir():
        return []
    prefix = f"## {day.isoformat()}"
    cat_map = {
        "HomeOfficeAssistant.md": "HomeOffice / Dev",
        "Office.md": "HomeOffice / Dev",
        "ManagementAgency.md": "BTEB (Aislado)",
        "ManagementAgency-CRM.md": "BTEB (Aislado)",
        "ApertoArtists.md": "Aperto Artists",
        "ApertoArtists-CRM.md": "Aperto Artists",
        "HomeCloud.md": "Infraestructura / HomeCloud",
        "Webpage.md": "HomeOffice / Dev",
    }
    found: list[tuple[str, str]] = []
    for fname, cat in cat_map.items():
        fpath = proj_dir / fname
        if not fpath.is_file():
            continue
        for ln in _read(fpath).splitlines():
            if ln.startswith(prefix):
                headline = ln[len(prefix):].lstrip(" —-:")
                if headline:
                    found.append((cat, _short(headline, 130)))
    return found


def _notes_for_day(shared_dir: Path, day: date) -> list[tuple[str, str]]:
    """Notas de NOTES/ creadas o fechadas en `day`."""
    notes_dir = shared_dir / "NOTES"
    if not notes_dir.is_dir():
        return []
    day_s = day.isoformat()
    found: list[tuple[str, str]] = []
    for dom in ("01-fleet", "02-agents", "03-desktop", "04-incidents"):
        dpath = notes_dir / dom
        if not dpath.is_dir():
            continue
        for f in sorted(dpath.glob("*.md")):
            if f.name.startswith("_"):
                continue
            head = _read(f)[:600]
            if f"**Date:** {day_s}" in head or day_s in f.name or day_s.replace("-", "") in f.name:
                h1 = next((ln.lstrip("# ").strip() for ln in head.splitlines() if ln.startswith("# ")), f.stem)
                cat = _categorize_text(f"{f.name} {h1}", dom)
                found.append((cat, f"{_short(h1, 110)} (`NOTES/{dom}/{f.name}`)"))
    return found


def _open_inbox_approvals(shared_dir: Path, day: date) -> list[str]:
    """Handoffs en INBOX/ abiertos o bloqueados que esperan decisión o vencen hoy."""
    inbox = shared_dir / "INBOX"
    if not inbox.is_dir():
        return []
    out: list[str] = []
    day_s = day.isoformat()
    for f in sorted(inbox.glob("*.md")):
        if f.name.endswith("-reply.md"):
            continue
        txt = _read(f)[:1600]
        m_st = re.search(r"(?m)^status:\s*([a-zA-Z_-]+)\s*$", txt)
        status = m_st.group(1).lower() if m_st else ""
        if status not in ("open", "blocked"):
            continue
        m_due = re.search(r"(?m)^due:\s*(\d{4}-\d{2}-\d{2})\s*$", txt)
        due = m_due.group(1) if m_due else ""
        m_app = re.search(r"(?m)^approval:\s*([a-zA-Z_-]+)\s*$", txt)
        app = m_app.group(1).lower() if m_app else ""
        # Blocked always matters; otherwise only what is due within a week.
        # An "approval required" handoff due in three weeks is not today's news.
        soon = (day + timedelta(days=7)).isoformat()
        if status == "blocked" or (due and due <= soon) or (app == "required" and not due):
            body = re.sub(r"\A---\s*\n.*?\n---\s*\n?", "", txt, count=1, flags=re.S)
            h1 = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.startswith("# ")), f.stem)
            tag = "BLOQUEADO" if status == "blocked" else "APROBACIÓN"
            due_s = f" · vence {due}" if due else ""
            out.append(f"[{tag}] {_short(h1, 90)}{due_s} (`INBOX/{f.name}`)")
    return out[:6]


def _parse_mail(path: Path) -> dict[str, Any] | None:
    md = _read(path)
    if not md:
        return None
    counts: dict[str, int] = {}
    for m in re.finditer(r"^##\s+(.+?)\s*\((\d+)\)\s*$", md, re.MULTILINE):
        counts[m.group(1).strip()] = int(m.group(2))

    def _get_list(*names: str, limit: int = 5) -> list[str]:
        items: list[str] = []
        for ln in _bullets(_section(md, *names)):
            if ln.startswith(("- —", "- …")):
                continue
            items.append(_scrub_emails(_de_md(ln)[2:])[:130])
            if len(items) >= limit:
                break
        return items

    return {
        "counts": counts,
        "deadlines": _get_list("Plazos", "Fristen", limit=5),
        "events": _get_list("Citas / Eventos", "Terminiert / Termine", "Termine / Veranstaltungen", limit=5),
        "answers": _get_list("Requiere respuesta", "Antwort nötig", "Erfordert Antwort", limit=8),
        "waiting": _get_list("Esperando respuesta", "Wartet auf Antwort", limit=5),
        "sent_recent": _get_list("Respondidos recientemente", limit=6),
        "info": _get_list("Para información", "Zur Kenntnis", limit=6),
        "path": path.name,
    }


def _latest_mail(mail_dir: Path, day: date, pattern: str = "MAIL-[0-9]*.md") -> dict[str, Any] | None:
    prefix = "MAIL-BTEB-" if "BTEB" in pattern else "MAIL-"
    exact = mail_dir / f"{prefix}{day.isoformat()}.md"
    got = _parse_mail(exact)
    if got:
        return got
    candidates = sorted(mail_dir.glob(pattern)) if mail_dir.is_dir() else []
    return _parse_mail(candidates[-1]) if candidates else None


def _afam_liuto_digest(out_dir: Path) -> list[str]:
    """Sección editorial de seguimiento AFAM023 Laúd: `HOMEOFFICE/office/AFAM-LIUTO.md`.

    Se imprime tal cual cada día (sin IA) hasta que se actualice el archivo; así el
    boletín mantiene el tema visible sin recalcular tablas en el generador.
    """
    md = _read(out_dir / "office" / "AFAM-LIUTO.md").strip()
    if not md:
        return []
    return [ln.rstrip() for ln in md.splitlines()][:160]


def _dev_summary(out_dir: Path) -> list[str]:
    dev_md = _read(out_dir / "DEV_PROJECTS.md")
    if not dev_md:
        return []
    out: list[str] = []
    for ln in _bullets(_section(dev_md, "1. Server", "3. Recent")):
        out.append(_short(_de_md(ln)[2:], 145))
        if len(out) >= 6:
            break
    return out


# ── lectores del periódico y de las tareas ────────────────────────────────────


def _days_until(iso: str, day: date) -> int | None:
    """Días hasta `iso` (negativo = vencido). None si no es una fecha usable."""
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", (iso or "").strip())
    if not m:
        return None
    try:
        return (date(int(m.group(1)), int(m.group(2)), int(m.group(3))) - day).days
    except ValueError:
        return None


def _due_label(iso: str, day: date) -> str:
    d = _days_until(iso, day)
    if d is None:
        return ""
    if d < -1:
        return f"vencida el {iso[8:10]}.{iso[5:7]} (hace {-d} d)"
    if d == -1:
        return f"vencida ayer ({iso[8:10]}.{iso[5:7]})"
    if d == 0:
        return "vence hoy"
    return f"vence {iso[8:10]}.{iso[5:7]} (en {d} d)"


def _n(count: int, one: str, many: str) -> str:
    return f"{count} {one if count == 1 else many}"


def _headline(raw: str) -> str:
    """Título legible de una línea de TODO: lo que va en negrita, sin rutas."""
    bold = re.search(r"\*\*(.+?)\*\*", raw)
    if bold:
        return _short(_de_md(bold.group(1)), 120)
    return _short(_de_md(raw.split(" — ")[0]), 120)


def _scrub_emails(text: str) -> str:
    """Nada de direcciones en el boletín: el correo es solo contexto, sin PII."""
    return re.sub(r"[\w.+-]+@[\w.-]+\.[a-zA-Z]{2,}", "(correo)", text)


def _clean_title(title: str) -> str:
    """Los títulos de feed traen ruido ('News 05. Dez 2026 … Weiterlesen')."""
    t = re.sub(r"^(Top News|News)\s+\d{1,2}\.\s*\w+\.?\s*\d{4}\s*", "", title.strip())
    t = re.sub(r"\s*Weiterlesen\s*$", "", t)
    t = re.sub(r"\s*Bildnachweis.*$", "", t)
    return re.sub(r"\s+", " ", t).strip()


def _radar_kind(item: dict[str, Any], day: date) -> str:
    """Clasifica una noticia del radar en su sección de periódico."""
    desk = (item.get("desk") or "").lower()
    source = (item.get("source") or "").lower()
    deadline = item.get("ai_deadline") or item.get("deadline_at") or ""
    pr = (item.get("rule_priority") or "").lower()
    score = item.get("ai_score") or 0
    if desk == "academic":
        return "AFAM / Academia"
    if deadline and (_days_until(str(deadline), day) or 0) >= -1:
        return "Convocatorias, festivales y escena"
    if pr in ("urgent", "high") or score >= 70:
        return "Convocatorias, festivales y escena"
    if any(k in source for k in ("news", "nachrichten", "blog", "journal")):
        return "Señales del sector (política, gente, escena)"
    return "Cerca de tu perfil (para un amigo o un proyecto)"


RADAR_ORDER = (
    "AFAM / Academia",
    "Convocatorias, festivales y escena",
    "Cerca de tu perfil (para un amigo o un proyecto)",
    "Señales del sector (política, gente, escena)",
)


def _radar_newspaper(
    db: Any, day: date, per_section: int = 15
) -> tuple[dict[str, list[str]], dict[str, int], int]:
    """Todas las noticias de las fuentes, agrupadas como un periódico.

    Devuelve (líneas por sección, descartadas por sección, total descartado).
    Incluye lo cercano-pero-no-exacto a propósito: es lo que puede interesarle a
    un amigo o abrir una idea. Lo descartado por ruido solo se cuenta.
    """
    if db is None:
        return {}, {}, 0
    try:
        rows = db.list_items(desk="academic", include_dismissed=True, limit=400)
        rows += db.list_items(desk="agency", include_dismissed=True, limit=400)
    except Exception:  # noqa: BLE001 — el boletín no puede morir por un radar roto
        return {}, {}, 0

    sections: dict[str, list[tuple[tuple[Any, ...], str]]] = {k: [] for k in RADAR_ORDER}
    dropped: dict[str, int] = {}
    total_dropped = 0
    for it in rows:
        kind = _radar_kind(it, day)
        state = (it.get("user_state") or "new").lower()
        if state == "dismissed":
            dropped[kind] = dropped.get(kind, 0) + 1
            total_dropped += 1
            continue
        score = it.get("ai_score")
        deadline = str(it.get("ai_deadline") or it.get("deadline_at") or "")
        pr = (it.get("rule_priority") or "").lower()
        rank = (
            0 if state in ("starred", "approved", "applied") else 1,
            0 if (deadline and (_days_until(deadline, day) or 99) >= 0) else 1,
            {"urgent": 0, "high": 1, "normal": 2}.get(pr, 3),
            -(score or 0),
        )
        bits = [_clean_title(str(it.get("title") or ""))]
        where = ", ".join(x for x in (it.get("institution") or "", it.get("location") or "") if x)
        if where:
            bits.append(_scrub_emails(where))
        if deadline:
            label = _due_label(deadline, day)
            if label:
                bits.append("plazo: " + label)
        if state in ("starred", "approved", "applied"):
            bits.append(f"marcada: {state}")
        if (it.get("created_at") or "")[:10] == day.isoformat():
            bits.append("nueva")
        url = str(it.get("url") or "")
        star = "★" if state in ("starred", "approved", "applied") else ""
        head = f"**[{score if score is not None else '–'}] {star}{_short(bits[0], 110)}**"
        line = f"- {head}" + ((" — " + " · ".join(bits[1:])) if len(bits) > 1 else "")
        if url:
            line += f" · <{url}>"
        why = str(it.get("ai_next_action") or it.get("ai_summary") or it.get("ai_category") or "").strip()
        if re.match(r"^(ignore|descartar|ninguna|nada que hacer|no action)\b", why, re.I):
            why = ""
        line = _scrub_emails(line)
        if why:
            line += "\n  ↳ " + _short(_de_md(_scrub_emails(why)), 165)
        sections[kind].append((rank, line))

    out: dict[str, list[str]] = {}
    for kind in RADAR_ORDER:
        limit = 5 if kind.startswith("Señales del sector") else per_section
        picked = [ln for _, ln in sorted(sections[kind], key=lambda t: t[0])[:limit]]
        if picked:
            out[kind] = picked
    return out, dropped, total_dropped


def _task_lines(db: Any, day: date) -> dict[str, list[str]]:
    """Tareas abiertas agrupadas por urgencia real, no por orden de la DB."""
    buckets: dict[str, list[str]] = {"overdue": [], "week": [], "later": [], "waiting": []}
    if db is None:
        return buckets
    try:
        tasks = db.list_tasks(status="active")
    except Exception:  # noqa: BLE001
        return buckets
    # La última anotación de cada tarea viaja con ella: es la decisión que Alex ya
    # tomó, y sin ella el boletín repite la pregunta en vez de recordar la respuesta.
    try:
        last_note = {
            tid: rows[-1] for tid, rows in db.task_notes_map([int(t["id"]) for t in tasks], limit=1).items()
        }
    except Exception:  # noqa: BLE001
        last_note = {}
    for t in tasks:
        title = _short(_de_md(str(t.get("title") or "")), 120)
        project = t.get("project") or "General"
        due = str(t.get("due_date") or "")
        if (t.get("status") or "") == "waiting":
            who = (t.get("waiting_on") or "").strip()
            tail = f" · esperando a {who}" if who else ""
            tail += f" · seguimiento {_due_label(due, day)}" if due else ""
            buckets["waiting"].append(f"- ⏳ [{project}] {title}{tail}")
            continue
        d = _days_until(due, day) if due else None
        line = f"- [{project}] {title}"
        if d is not None:
            line += f" — {_due_label(due, day)}"
        notes = (t.get("notes") or "").strip()
        if notes:
            line += f" · {_short(_de_md(notes), 70)}"
        note = last_note.get(int(t["id"]))
        if note:
            who = str(note.get("author") or "").split("@")[0]
            line += f" · 📝 {_short(_de_md(str(note.get('body') or '')), 70)}"
            if who:
                line += f" ({who})"
        if d is None:
            buckets["later"].append(line)
        elif d <= 0:
            buckets["overdue"].append(line)
        elif d <= 7:
            buckets["week"].append(line)
        else:
            buckets["later"].append(line)
    return buckets


def _new_annotations(db: Any, since: date, day: date, limit: int = 8) -> list[str]:
    """Anotaciones escritas a mano desde `since`: lo que ya decidiste, no lo que te pregunto."""
    if db is None:
        return []
    try:
        rows = db.recent_task_notes(60)
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for row in rows:
        stamp = str(row.get("created_at") or "")[:10]
        if not stamp or stamp < since.isoformat():
            continue
        when = "hoy" if stamp == day.isoformat() else "ayer"
        title = _short(_de_md(str(row.get("task_title") or f"T#{row.get('task_id')}")), 70)
        who = str(row.get("author") or "").split("@")[0]
        line = f"- 📝 [{row.get('task_project') or 'General'}] T#{row.get('task_id')} {title} — "
        line += _short(_de_md(str(row.get("body") or "")), 160)
        line += f" ({who}, {when})" if who else f" ({when})"
        out.append(line)
        if len(out) >= limit:
            break
    return out


def _cooling_annotations(db: Any, day: date, *, oldest: int = 7, newest: int = 2, limit: int = 6) -> list[str]:
    """Notas de hace 2–7 días: lo que anotaste y se está enfriando sin que nadie lo mire.

    Es el punto ciego del boletín: ayer/hoy ya sale arriba, y lo de hace un mes se ve en
    la lista de tareas; lo de la semana pasada desaparecía en medio.
    """
    if db is None:
        return []
    try:
        rows = db.recent_task_notes(120)
    except Exception:  # noqa: BLE001
        return []
    floor = (day - timedelta(days=oldest)).isoformat()
    ceil = (day - timedelta(days=newest)).isoformat()  # ayer es «fresca», no «fría»
    out: list[str] = []
    for row in rows:
        stamp = str(row.get("created_at") or "")[:10]
        if not stamp or not (floor <= stamp <= ceil):
            continue
        try:
            age = (day - date.fromisoformat(stamp)).days
        except ValueError:
            continue
        title = _short(_de_md(str(row.get("task_title") or f"T#{row.get('task_id')}")), 60)
        line = f"- 📝 hace {age} d · T#{row.get('task_id')} {title} — "
        line += _short(_de_md(str(row.get("body") or "")), 130)
        if (row.get("task_status") or "open") != "done":
            line += " _(sigue abierta)_"
        out.append(line)
        if len(out) >= limit:
            break
    return out


def _mail_bits(mail: dict[str, Any]) -> list[str]:
    c = mail.get("counts") or {}
    metric_keys = [
        (("Requiere respuesta", "Antwort nötig", "Erfordert Antwort / Entscheidung"), "requieren respuesta"),
        (("Citas / Eventos", "Terminiert / Termine", "Termine / Veranstaltungen"), "citas"),
        (("Esperando respuesta", "Wartet auf Antwort"), "esperando respuesta"),
        (("Respondidos recientemente — nuestro envío", "Respondidos recientemente"), "respondidos"),
        (("Para información", "Zur Kenntnis"), "para información"),
        (("Plazos", "Fristen"), "con plazo"),
    ]
    parts = []
    for keys, label in metric_keys:
        val = next((c[k] for k in keys if k in c and c[k]), 0)
        if val:
            parts.append(f"{val} {label}")
    return parts


# ── renderizado ───────────────────────────────────────────────────────────────


def _load_mail_archive_summary(out_dir: Path) -> dict[str, Any] | None:
    """Resumen sin PII del archivo de correo (Apple Mail + BTEB), si existe."""
    p = out_dir / "mail" / "MAIL-ARCHIVE-SUMMARY.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and "messages" in data and "conversations" in data:
            return data
    except (OSError, ValueError):
        pass
    return None


def build_newsletter(
    cfg: dict[str, Any],
    db: Any = None,
    *,
    day: date | None = None,
    write: bool = True,
) -> dict[str, Any]:
    """La página del café: tareas, correo, periódico del radar y panorama completo."""
    day = day or date.today()
    prev = day - timedelta(days=1)
    out_dir = Path(cfg["output_dir"])
    shared_dir = Path(str(cfg.get("brain_shared_dir") or out_dir.parent)).expanduser()
    office = out_dir / "office"

    briefing = _read(out_dir / "BRIEFING.md")
    today_md = _read(office / f"TODO-{day.isoformat()}.md")
    prev_md = _read(office / f"TODO-{prev.isoformat()}.md")
    shift_log = _read(office / "SHIFT-LOG.md")
    mail = _latest_mail(out_dir / "mail", day, "MAIL-[0-9]*.md")
    mail_bteb = _latest_mail(out_dir / "mail", day, "MAIL-BTEB-*.md")
    mstatus = mailmod.mail_status(cfg, db)
    contacts_sum = load_contacts_summary(cfg)
    mail_archive_sum = _load_mail_archive_summary(out_dir)
    recent_work = analyze_recent_work(shared_dir, db, day)
    ragu_intel = collect_ragu_intel(shared_dir, cfg)
    proj_states = collect_project_states(shared_dir, db, cfg, mstatus)

    todo_open = _checkbox(today_md.splitlines(), " ")
    todo_done_today = _checkbox(today_md.splitlines(), "x")
    todo_today = todo_open or todo_done_today

    decisions = [
        _de_md(b).lstrip("- ").strip()
        for b in _bullets(_section(today_md, "Decisiones para", "Decisiones", "Entscheidungen für", "Decisions"))
        if not any(ph in b for ph in ("nichts offen", "nada abierto"))
    ]
    def _words(text: str) -> set[str]:
        return {w for w in re.findall(r"[a-zàèéìòóùäöüß]{5,}", text.lower())}

    # A handoff that only restates something already on the page adds a line and
    # steals attention: the source link is in the TODO file anyway.
    page_words = _words(" ".join(decisions) + " " + " ".join(_clean_todo_line(x) for x in todo_today))
    for hb in _open_inbox_approvals(shared_dir, day):
        if any(hb.split("`")[-2] in d for d in decisions if "`" in hb):
            continue
        if len(_words(hb) & page_words) >= 2:
            continue
        decisions.append(hb)

    waiting = [
        _de_md(b).lstrip("- ").strip()
        for b in _bullets(_section(today_md, "En espera", "Wartend"))
        if not any(ph in b for ph in ("nichts geparkt", "nada aparcado"))
    ]

    shifts_prev = _shift_summary(shift_log, prev)
    deadlines_acad = _deadlines(briefing, desk_filter="academic", limit=6)
    deadlines_ag = _deadlines(briefing, desk_filter="agency", limit=6)
    dev_lines = _dev_summary(out_dir)

    tasks = _task_lines(db, day)
    fresh_notes = _new_annotations(db, prev, day)
    cooling_notes = _cooling_annotations(db, day)
    radar, radar_dropped, radar_dropped_total = _radar_newspaper(db, day)
    radar_total = sum(len(v) for v in radar.values())
    mail_bits = _mail_bits(mail) if mail else []
    bteb_bits = _mail_bits(mail_bteb) if mail_bteb else []
    next_deadlines = sorted(
        {d for d in deadlines_acad + deadlines_ag},
        key=lambda s: _days_until(s.rsplit(" — ", 1)[-1].split(" ")[0], day) or 999,
    )

    def _fresh_tag(info: dict[str, Any]) -> str:
        if not info.get("present"):
            return "sin digest"
        ts = info.get("generated_at") or info.get("generated") or "?"
        age = info.get("age_minutes")
        stale = " · ⚠️ desactualizado" if info.get("stale") else ""
        age_s = f" (hace {age}m)" if isinstance(age, int) else ""
        return f"sync {ts}{age_s}{stale}"

    owner = (str((cfg.get("profile") or {}).get("owner") or "Pedro").strip().split() or ["Pedro"])[0]
    weekday = WEEKDAYS[day.weekday()]
    lines: list[str] = [
        f"# Boletín Matutino HomeOffice — {weekday}, {day.strftime('%d.%m.%Y')}",
        "",
        f"_Generado {day.isoformat()} · determinista (sin IA) · "
        f"Agenda + Correo (Gmail & BTEB) + Análisis por Proyecto + ragu + Radar_",
        "",
        "## 0. En un vistazo",
    ]
    gm_info = mstatus.get("gmail") or {}
    bt_info = mstatus.get("bteb") or {}
    glance = [
        f"**Tareas:** {_n(len(tasks['overdue']), 'vencida', 'vencidas')} · "
        f"{_n(len(tasks['week']), 'esta semana', 'esta semana')} · "
        f"{len(tasks['later'])} más adelante · {len(tasks['waiting'])} en espera",
        f"**Decisiones:** {_n(len(decisions), 'esperando tu sí', 'esperando tu sí')}",
    ]
    if fresh_notes:
        glance.append(f"**Anotaciones:** {_n(len(fresh_notes), 'nueva tuya', 'nuevas tuyas')} (ayer/hoy)")
    gm_lbl = " · ".join(mail_bits) if mail_bits else "sin correos accionables"
    if gm_info.get("unread"):
        gm_lbl = f"**{gm_info['unread']} sin leer** · {gm_lbl}"
    glance.append(f"**Correo Gmail:** {gm_lbl} _({_fresh_tag(gm_info)})_")
    bt_lbl = " · ".join(bteb_bits) if bteb_bits else ("sin digest BTEB" if not mail_bteb else "sin pendientes")
    glance.append(f"**Correo BTEB (Postfach):** {bt_lbl} _({_fresh_tag(bt_info)})_")
    if recent_work["total_items"]:
        glance.append(
            f"**Ayer y madrugada:** {recent_work['total_items']} avances en {recent_work['active_categories']} proyectos"
        )
    bteb_st = proj_states.get("bteb") or {}
    bt_shared_n = len(bteb_st.get("shared_todos") or [])
    glance.append(
        f"**BTEB estado:** {len(bteb_st.get('open_tasks') or [])} tareas abiertas · "
        f"{bt_shared_n} ítems compartidos con Johann · {bteb_st.get('radar_count', 0)} radar"
    )
    if ragu_intel.get("present"):
        v = ragu_intel.get("verdicts") or {}
        glance.append(
            f"**ragu & Embeddings:** {ragu_intel.get('docs_indexed', 0)} docs · "
            f"{ragu_intel.get('pages_indexed', 0)} pág · {ragu_intel.get('proposals_total', 0)} propuestas "
            f"(review: {v.get('yes', 0)} sí / {v.get('partial', 0)} parcial / {v.get('no', 0)} no)"
        )
    glance.append(
        f"**Radar:** {radar_total} noticias abiertas · {radar_dropped_total} descartadas por ruido"
    )
    if next_deadlines:
        glance.append(f"**Plazo más próximo:** {next_deadlines[0]}")
    lines += [f"- {g}" for g in glance]

    # 1 ── tareas abiertas
    lines += ["", "## 1. Tareas abiertas — lo que pide atención"]
    if todo_today:
        lines.append(f"### Plan del día (`HOMEOFFICE/office/TODO-{day.isoformat()}.md`)")
        lines += [
            (f"- [ ] {_clean_todo_line(x)}" if "[ ]" in x[:6] else f"- [x] {_clean_todo_line(x)}")
            for x in todo_today[:8]
        ]
    todo_word_sets = [_words(_clean_todo_line(x)) for x in todo_today]

    def _not_in_today(rows: list[str]) -> list[str]:
        if not todo_word_sets:
            return rows
        kept: list[str] = []
        for r in rows:
            rw = _words(r)
            if any(len(rw & tw) >= 3 for tw in todo_word_sets):
                continue
            kept.append(r)
        return kept

    overdue_dedup = _not_in_today(tasks["overdue"])
    week_dedup = _not_in_today(tasks["week"])
    if overdue_dedup:
        lines.append("### Vencidas — hazlo hoy o aparca")
        lines += overdue_dedup[:8]
    if week_dedup:
        lines.append("### Esta semana")
        lines += week_dedup[:8]
    if tasks["later"]:
        lines.append("### Más adelante")
        lines += tasks["later"][:6]
    if tasks["waiting"] or waiting:
        lines.append("### En espera (`Waiting-For`)")
        lines += (tasks["waiting"] or [f"- {_short(x, 140)}" for x in waiting])[:6]
    if decisions:
        lines.append(f"### Decisiones para {owner}")
        lines += [f"- **{d}**" if not d.startswith("[") else f"- {d}" for d in decisions[:10]]
    if fresh_notes:
        lines.append("### Anotaciones tuyas — ayer y hoy (`ho task note`)")
        lines += fresh_notes
    if cooling_notes:
        lines.append("### Notas que se enfrían — 2 a 7 días")
        lines += cooling_notes
    if day.weekday() == 0:  # lunes: la propuesta semanal de limpieza
        stale = db.stale_open_tasks(30, today=day) if db is not None else []
        lines.append("### Propuesta semanal — cerrar lo que lleva >30 días sin mirada")
        if stale:
            for r in stale[:8]:
                stamp = str(r.get("last_note_at") or "")[:10]
                lines.append(
                    f"- T#{r['id']} [{r.get('project') or 'General'}] "
                    f"{_short(_de_md(str(r.get('title') or '')), 70)} — última nota {stamp}: "
                    f"{_short(_de_md(str(r.get('last_note_body') or '')), 90)}"
                )
            lines.append(
                "  _(una línea basta: `ho tui` → `x` la cierra, o `ho task note <id> \"...\"` dice por qué sigue)_"
            )
        else:
            lines.append("- — nada que cerrar esta semana: ninguna tarea abierta con nota de más de 30 días —")
    if not any((todo_today, tasks["overdue"], tasks["week"], tasks["later"], tasks["waiting"])):
        lines.append("- — sin tareas abiertas —")

    # 2 ── correo dual (Gmail + BTEB)
    lines += ["", "## 2. Correo — Gmail y BTEB (solo lectura)"]
    lines.append(f"### 2a. Gmail personal/agencia (`HOMEOFFICE/mail/{(mail or {}).get('path') or 'sin digest'}` · {_fresh_tag(gm_info)})")
    if mail:
        if mail_bits:
            lines.append(f"- **Resumen:** {' · '.join(mail_bits)}" + (f" · **{gm_info['unread']} sin leer**" if gm_info.get("unread") else ""))
        sections = (
            ("Requiere tu respuesta", mail.get("answers") or [], 8),
            ("Citas y eventos", mail.get("events") or [], 5),
            ("Esperando respuesta", mail.get("waiting") or [], 5),
            ("Respondidos recientemente (tú respondiste)", mail.get("sent_recent") or [], 5),
            ("Plazos detectados en el correo", mail.get("deadlines") or [], 4),
            ("Para información", mail.get("info") or [], 6),
        )
        for title, rows, cap in sections:
            if not rows:
                continue
            lines.append(f"#### {title} ({len(rows)})")
            lines += [
                f"- {_scrub_emails(re.sub(r'\s·\s+a\s+\S+@\S+', '', str(x)))}" for x in rows[:cap]
            ]
            if len(rows) > cap:
                lines.append(f"- … y {len(rows) - cap} más")
        info = mail.get("counts") or {}
        noise = next((info[k] for k in ("Ruido", "Rauschen") if k in info), 0)
        if noise:
            lines.append(f"- Ruido filtrado: {noise} mensajes automáticos/newsletters")
    else:
        lines.append("- _sin digest de correo Gmail disponible hoy_")

    lines.append(f"### 2b. BTEB Postfach aislado (`HOMEOFFICE/mail/{(mail_bteb or {}).get('path') or 'sin digest'}` · {_fresh_tag(bt_info)})")
    if mail_bteb:
        if bteb_bits:
            lines.append(f"- **Stand (DE):** {' · '.join(bteb_bits)}")
        for title, rows, cap in (
            ("Erfordert Antwort / Entscheidung", mail_bteb.get("answers") or [], 8),
            ("Fristen", mail_bteb.get("deadlines") or [], 5),
            ("Termine / Veranstaltungen", mail_bteb.get("events") or [], 5),
            ("Zur Kenntnis", mail_bteb.get("info") or [], 4),
        ):
            if not rows:
                continue
            lines.append(f"#### {title} ({len(rows)})")
            lines += [f"- {_scrub_emails(str(x))}" for x in rows[:cap]]
    else:
        lines.append("- _sin digest BTEB disponible todavía_")

    # 3 ── el periódico
    lines += [
        "",
        "## 3. El periódico — lo que trajeron las fuentes",
        "",
        "_Primero lo que encaja con tu perfil; después lo cercano-pero-no-exacto, "
        "que puede interesarle a un amigo, a un ensemble o abrir una idea._",
    ]
    if radar:
        for kind in RADAR_ORDER:
            rows = radar.get(kind) or []
            if not rows:
                continue
            dropped = radar_dropped.get(kind, 0)
            extra = f" · {_n(dropped, 'descartada', 'descartadas')}" if dropped else ""
            lines.append(f"### {kind} ({len(rows)}{extra})")
            lines += rows
    elif deadlines_acad or deadlines_ag:
        lines.append("### Próximos plazos del radar")
        lines += [f"- {d}" for d in (deadlines_acad + deadlines_ag)[:8]]
    else:
        lines.append("- — las fuentes no trajeron nada nuevo —")

    # 4 ── panorama completo: análisis por proyecto, ragu, BTEB/Aperto/AFAM, infra y contactos
    lines += ["", "## 4. Panorama completo — ayer, ragu y proyectos"]
    lines.append("### Lo que se hizo ayer y esta madrugada")
    if recent_work["total_items"]:
        for cat in recent_work["order"]:
            entries = recent_work["by_category"].get(cat) or []
            if not entries:
                continue
            lines.append(f"#### {cat} ({len(entries)})")
            for ent in entries[:8]:
                when_tag = f" _({ent['when']})_" if ent.get("when") == "hoy" else ""
                src_tag = f" · `{ent['source']}`" if ent.get("source") else ""
                lines.append(f"- **{_scrub_emails(str(ent['headline']))}**{when_tag}{src_tag}")
                for hl in ent.get("highlights") or []:
                    lines.append(f"  - {_scrub_emails(str(hl))}")
    else:
        lines.append("- — sin registros detallados de ayer —")

    # ragu & embeddings
    lines.append("### ragu & Embeddings — hallazgos y capacidades")
    if ragu_intel.get("present"):
        v = ragu_intel.get("verdicts") or {}
        lines.append(
            f"- **Índice actual:** {ragu_intel.get('docs_indexed', 0)} documentos · "
            f"{ragu_intel.get('pages_indexed', 0)} páginas indexadas · "
            f"{ragu_intel.get('mirrored_files', 0)} archivos espejo · "
            f"{ragu_intel.get('proposals_total', 0)} propuestas de nombre"
        )
        area_bits = []
        for area, counts in sorted((ragu_intel.get("by_area") or {}).items()):
            area_bits.append(
                f"{area}: {counts.get('yes', 0)} sí / {counts.get('partial', 0)} parcial / {counts.get('no', 0)} no"
            )
        lines.append(
            f"- **Review sheet (`{ragu_intel.get('docs_read', 0)}` leídos):** "
            f"{v.get('yes', 0)} sí · {v.get('partial', 0)} parcial · {v.get('no', 0)} no"
            + (f" ({' · '.join(area_bits)})" if area_bits else "")
        )
        for cap in ragu_intel.get("capabilities") or []:
            lines.append(f"- {cap}")
        if ragu_intel.get("sample_yes"):
            lines.append(f"- **Ejemplos verificados (`yes`):** {' · '.join(ragu_intel['sample_yes'][:4])}")
        if ragu_intel.get("open_decisions"):
            lines.append(f"- **Decisiones abiertas ragu:** {' | '.join(ragu_intel['open_decisions'][:3])}")
    else:
        lines.append("- — sin notas de ragu registradas aún —")

    # estado por proyecto (BTEB / Aperto / AFAM)
    lines.append("### Estado por Proyecto — BTEB · Aperto · AFAM")
    bteb_open = bteb_st.get("open_tasks") or []
    bteb_shared = bteb_st.get("shared_todos") or []
    bteb_sc = bteb_st.get("shared_counts") or {}
    lines.append(
        f"#### BTEB (Aislado) — {len(bteb_open)} tareas ({bteb_st.get('overdue_count', 0)} vencidas) · "
        f"{len(bteb_shared)} compartidas (`Johann:{bteb_sc.get('Johann', 0)}`, `Agentur:{bteb_sc.get('Agentur', 0)}`, `Gemeinsam:{bteb_sc.get('Gemeinsam', 0)}`) · "
        f"{bteb_st.get('mail_count', 0)} correos · {bteb_st.get('radar_count', 0)} radar"
    )
    for t in bteb_open[:6]:
        due_s = f" — {_due_label(t['due_date'], day)}" if t.get("due_date") else ""
        lines.append(f"- T#{t['id']} {t['title']}{due_s}")
    for s in bteb_shared[:5]:
        due_s = f" ({s['due']})" if s.get("due") else ""
        lines.append(f"- [{s['owner']} · {s['id']}] {s['title']}{due_s}")

    aperto_st = proj_states.get("aperto") or {}
    aperto_open = aperto_st.get("open_tasks") or []
    lines.append(
        f"#### Aperto Artists — {len(aperto_open)} tareas ({aperto_st.get('overdue_count', 0)} vencidas) · "
        f"{aperto_st.get('mail_count', 0)} correos · {aperto_st.get('radar_count', 0)} radar"
    )
    for t in aperto_open[:6]:
        due_s = f" — {_due_label(t['due_date'], day)}" if t.get("due_date") else ""
        lines.append(f"- T#{t['id']} {t['title']}{due_s}")

    # seguimiento AFAM Liuto (archivo editorial en office/AFAM-LIUTO.md)
    afam_liuto = _afam_liuto_digest(out_dir)
    if afam_liuto:
        lines += ["", "### AFAM023 Liuto — seguimiento", ""]
        lines += afam_liuto

    if deadlines_acad or deadlines_ag:
        lines.append("### Plazos y calendario (≤30 días)")
        lines += [f"- [AFAM] {d}" for d in deadlines_acad]
        lines += [f"- [Agencias] {d}" for d in deadlines_ag]
    if dev_lines:
        lines.append("### Desarrollo y salud del servidor")
        lines += [f"- {d}" for d in dev_lines[:5]]

    if contacts_sum:
        b = contacts_sum["buckets"]
        ys = contacts_sum.get("year_span") or {}
        rel = contacts_sum.get("propose_by_relationship") or {}
        past_hosts = next(
            (v for k, v in rel.items() if "past host" in str(k).lower()),
            0,
        )
        langs_p = ", ".join(f"{k}:{v}" for k, v in (contacts_sum.get("propose_by_lang") or {}).items())
        langs_n = ", ".join(f"{k}:{v}" for k, v in (contacts_sum.get("newsletter_by_lang") or {}).items())
        locs = ", ".join(f"{loc} ({n})" for loc, n in (contacts_sum.get("propose_top_locations") or [])[:5])
        lines += [
            f"### Bóveda de contactos (Gmail 15 años · {contacts_sum.get('total_messages_indexed', 0):,} mensajes · "
            f"{ys.get('min_year', '?')}–{ys.get('max_year', '?')} · solo local)",
            f"- **Para proponer (Aperto/AFAM): {b.get('propose', 0)}** — "
            f"{past_hosts} anfitriones pasados (`A+`), "
            f"{rel.get('Promoter / Curator (Pitched or Inquired)', 0)} promotores/curadores, "
            f"{rel.get('Ensemble Leader / Co-Producer', 0)} directores/ensembles, "
            f"{rel.get('Academic / Conservatory Contact', 0)} académicos",
            f"- **Solapamientos cálidos con el CRM Aperto:** {b.get('crm_warm_overlaps', 0)} salas ya en tu CRM (nunca en frío)",
            f"- **Idiomas y plazas:** {langs_p} · Top ciudades: {locs}",
            f"- **Base para newsletter:** {b.get('newsletter', 0)} contactos ({langs_n}) listos para invitación opt-in",
            f"- **Cuarentena BTEB:** {b.get('bteb_isolated', 0)} contactos aislados · Descartados no musicales: {b.get('skip', 0)}",
            "- **Cómo aprovecharlo:** `ho contacts plan` · `ho contacts list --bucket propose --warmth A+`",
        ]

    if mail_archive_sum:
        am = mail_archive_sum.get("messages") or {}
        ac = mail_archive_sum.get("conversations") or {}
        ak = mail_archive_sum.get("contacts") or {}
        nb = ", ".join(f"{k}:{v}" for k, v in (ak.get("new_by_bucket") or {}).items())
        ap = ", ".join(f"{k}:{v}" for k, v in (ac.get("awaiting_by_project") or {}).items())
        lines += [
            f"### Archivo de correo (Apple Mail + BTEB · {am.get('total', 0):,} mensajes · "
            f"{am.get('min_year', '?')}–{am.get('max_year', '?')} · solo local)",
            f"- **Conversaciones:** {ac.get('total', 0):,} · {ac.get('multi_message', 0):,} con varios mensajes · "
            f"{ac.get('active_365d', 0):,} activas en 12 meses · {ac.get('active_90d', 0):,} en 90 días",
            f"- **Esperando respuesta:** {ac.get('awaiting_reply_365d', 0):,} (12 meses) · "
            f"{ac.get('awaiting_reply_90d', 0):,} (90 días) — por proyecto: {ap}",
            f"- **Contactos:** {ak.get('unique_seen', 0):,} direcciones · {ak.get('personal', 0):,} personales · "
            f"{ak.get('newsletter_senders', 0):,} remitentes de newsletter · "
            f"{ak.get('matched_existing_vault', 0):,} ya en la bóveda 15a",
            f"- **Candidatos nuevos (sin bóveda):** {ak.get('new_candidates_total', 0):,} ({nb}) · "
            f"{ak.get('new_active_2023_2026', 0):,} activos 2023–2026 · {ak.get('new_music_signal', 0):,} con señal musical · "
            f"{ak.get('new_bteb_isolated', 0):,} BTEB aislado",
            "- **Cómo aprovecharlo:** `ragu ask mail \"...\"` · informe local `data/mail_archive/INFORME_MAIL_ARCHIVE.md`",
        ]

    if shifts_prev:
        lines.append("### Turnos automáticos de la oficina")
        lines += [f"- _{s}_" for s in shifts_prev[:4]]

    lines += [
        "",
        "---",
        "Abrir: `ho newsletter` · Cockpit: `ho tui` · Tareas: `ho task list` · "
        "Contactos: `ho contacts status` · Móvil: `http://127.0.0.1:4003`",
    ]
    md = "\n".join(lines).rstrip() + "\n"

    done_count = recent_work["total_items"]
    result: dict[str, Any] = {
        "date": day.isoformat(),
        "markdown": md,
        "todo_items": len(todo_today),
        "tasks_overdue": len(tasks["overdue"]),
        "tasks_week": len(tasks["week"]),
        "radar_items": radar_total,
        "radar_dropped": radar_dropped_total,
        "done_yesterday": done_count,
        "decisions": len(decisions),
        "mail": (mail or {}).get("path"),
        "mail_bteb": (mail_bteb or {}).get("path"),
        "ragu_docs": ragu_intel.get("docs_indexed", 0),
        "contacts_summary": bool(contacts_sum),
        "mail_archive_summary": bool(mail_archive_sum),
    }
    if write:
        path = write_markdown(out_dir / "newsletter" / f"{day.isoformat()}.md", md)
        result["newsletter_path"] = str(path)
    return result
