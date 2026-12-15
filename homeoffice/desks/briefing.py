"""Desk 3: Personal Office Organizer, Deadlines, and Brain/Telegram Briefings."""

from __future__ import annotations

import json
import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from ..db import Database
from ..notify import write_markdown
# `.dev` is imported lazily inside generate_briefing(): dev -> term -> desks.briefing
# is a cycle, so a module-level import here breaks `import homeoffice.cli`.
from ..notify import write_markdown


def _days_until(date_str: str) -> int | None:
    if not date_str or len(date_str) < 10:
        return None
    try:
        target = date.fromisoformat(date_str[:10])
        return (target - date.today()).days
    except ValueError:
        return None


def _deadline_badge(item: dict[str, Any]) -> str:
    d = item.get("ai_deadline") or item.get("deadline_at") or ""
    if not d:
        return "—"
    days = _days_until(d)
    if days is None:
        return d
    if days < 0:
        return f"{d} (expired)"
    if days <= 7:
        return f"**{d} ({days}d left!)**"
    return f"{d} ({days}d)"


def _read_open_brain_tasks(brain_shared: str, max_items: int = 12) -> list[str]:
    """Read-only scan of open checkboxes in SHARED/TASKS.md."""
    if not brain_shared:
        return []
    tasks_file = Path(brain_shared) / "TASKS.md"
    if not tasks_file.is_file():
        return []
    found: list[str] = []
    for line in tasks_file.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*[-*]\s+\[( |~)\]\s+(.+)$", line)
        if m:
            marker = "~" if m.group(1) == "~" else " "
            found.append(f"[{marker}] {m.group(2).strip()[:120]}")
            if len(found) >= max_items:
                break
    return found


def read_bteb_shared_todos(brain_shared: str) -> list[dict[str, str]]:
    """Read structured BTEB shared action items (Johann / Agentur / Gemeinsam)."""
    if not brain_shared:
        return []
    root = Path(brain_shared)
    shared_doc = root / "PROJECTS/ManagementAgency-Todo-Shared.md"
    items: list[dict[str, str]] = []
    if shared_doc.is_file():
        owner = ""
        for raw in shared_doc.read_text(encoding="utf-8", errors="replace").splitlines():
            line = raw.strip()
            if line.startswith("## "):
                sec = line[3:].strip().lower()
                if sec.startswith("johann"):
                    owner = "Johann"
                elif sec.startswith("agentur"):
                    owner = "Agentur"
                elif sec.startswith("gemeinsam"):
                    owner = "Gemeinsam"
                else:
                    owner = ""
                continue
            if not owner:
                continue
            m = re.match(r"^\d+\.\s+\*\*([A-Z]-\d+)\*\*\s+(.+)$", line)
            if m:
                code, rest = m.group(1), m.group(2).strip()
                parts = [p.strip() for p in rest.rsplit("—", 1)]
                title = parts[0]
                due = parts[1] if len(parts) > 1 else ""
                items.append({
                    "id": code,
                    "owner": owner,
                    "title": title[:140],
                    "due": due[:40],
                    "source": "PROJECTS/ManagementAgency-Todo-Shared.md",
                })
        if items:
            return items

    for fname in ("PROJECTS/ManagementAgency-Johann-Todo.md", "PROJECTS/ManagementAgency-Anna-Todo.md"):
        f = root / fname
        if not f.is_file():
            continue
        for idx, line in enumerate(f.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
            m = re.match(r"^\s*[-*]\s+\[( |~)\]\s+(.+)$", line)
            if m:
                items.append({
                    "id": f"J-{idx:02d}",
                    "owner": "Johann",
                    "title": m.group(2).strip()[:140],
                    "due": "",
                    "source": fname,
                })
        if items:
            return items
    return items


def _read_agency_todo_highlights(brain_shared: str, max_items: int = 8) -> list[str]:
    rows = read_bteb_shared_todos(brain_shared)
    out: list[str] = []
    for r in rows[:max_items]:
        tail = f" ({r['due']})" if r.get("due") else ""
        out.append(f"[{r['owner']} · {r['id']}] {r['title']}{tail}"[:130])
    return out


def _render_item_md(it: dict[str, Any]) -> str:
    score_txt = f"{it['ai_score']}/100" if it.get("ai_score") is not None else it["rule_priority"].upper()
    projects = []
    try:
        projects = json.loads(it.get("ai_matched_projects") or "[]")
    except json.JSONDecodeError:
        projects = []
    proj_line = f" | Roster: {', '.join(projects)}" if projects else ""
    inst_line = f" — *{it['institution']}*" if it.get("institution") else ""
    loc_line = f" ({it['location']})" if it.get("location") else ""
    lines = [
        f"- **[{score_txt}]** [{it['title']}]({it['url']}){inst_line}{loc_line}",
        f"  - Source: `{it['source']}` | Deadline: {_deadline_badge(it)}{proj_line}",
    ]
    if it.get("ai_summary"):
        lines.append(f"  - Summary: {it['ai_summary']}")
    if it.get("ai_next_action"):
        lines.append(f"  - Next action: _{it['ai_next_action']}_")
    return "\n".join(lines)


def generate_briefing(cfg: dict[str, Any], db: Database, muscle_info: dict[str, Any]) -> dict[str, Any]:
    today = date.today().isoformat()
    now_local = datetime.now().strftime("%Y-%m-%d %H:%M")
    out_dir = Path(cfg["output_dir"])
    counts = db.summary_counts()

    acad_items = db.list_items(desk="academic", limit=50)
    agency_items = db.list_items(desk="agency", limit=50)
    office_tasks = db.list_tasks(status="open")
    due_waiting = db.list_waiting_tasks(due_on_or_before=today)
    all_waiting = db.list_waiting_tasks()
    brain_tasks = _read_open_brain_tasks(cfg.get("brain_shared_dir", ""))
    anna_todos = _read_agency_todo_highlights(cfg.get("brain_shared_dir", ""))

    # Keep relevant items at the top: trust AI score once triaged; use rule_priority only while untriaged
    def is_top(x: dict[str, Any]) -> bool:
        if x.get("ai_status") == "done" and x.get("ai_score") is not None:
            return int(x["ai_score"]) >= 60
        return x["rule_priority"] in ("urgent", "high")

    top_acad = [x for x in acad_items if is_top(x)][:12]
    top_agency = [x for x in agency_items if is_top(x)][:12]

    # Collect upcoming deadlines across both desks
    deadlines: list[tuple[int, str, dict[str, Any]]] = []
    for it in acad_items + agency_items:
        d = it.get("ai_deadline") or it.get("deadline_at") or ""
        days = _days_until(d)
        if days is not None and 0 <= days <= 30:
            if it["rule_priority"] in ("urgent", "high") or (it.get("ai_score") or 0) >= 50:
                deadlines.append((days, d, it))
    deadlines.sort(key=lambda t: t[0])

    muscle_str = (
        f"ONLINE ({', '.join(muscle_info.get('preferred_chat') or muscle_info.get('active_chat') or [])})"
        if muscle_info.get("muscle_online")
        else "OFFLINE (queueing non-urgent AI work)"
    )

    # 1. Main BRIEFING.md
    md: list[str] = [
        f"# HomeOffice Assistant Briefing — {today}",
        "",
        f"_Generated {now_local} | AI Muscle: **{muscle_str}** | Active items: {counts['total_items']} | Pending AI: {counts['pending_ai']}_",
        "",
        "## Upcoming Deadlines (Next 30 Days)",
    ]
    if deadlines:
        for days, d, it in deadlines[:10]:
            md.append(f"- **{d} ({days}d)** — [{it['title'][:95]}]({it['url']}) (`{it['desk']}`)")
    else:
        md.append("- _No urgent deadlines in the next 30 days._")

    md += ["", "## Desk 1 — Academic & AFAM Radar (Top Matches)"]
    if top_acad:
        md.extend(_render_item_md(it) for it in top_acad)
    else:
        md.append("- _No high-priority academic matches yet. Full list in [RADAR_ACADEMIC.md](RADAR_ACADEMIC.md)._")

    md += ["", "## Desk 2 — Aperto Artists & BTEB Scout (Top Leads)"]
    if top_agency:
        md.extend(_render_item_md(it) for it in top_agency)
    else:
        md.append("- _No high-priority agency leads yet. Full list in [LEADS_AGENCY.md](LEADS_AGENCY.md)._")

    md += ["", "## Desk 3 — Office Tasks & Open Priorities"]
    if due_waiting:
        md.append("### Follow-Ups Due Today (`Waiting-For`)")
        for t in due_waiting:
            who = f" (waiting on {t['waiting_on']})" if (t.get("waiting_on") or "").strip() else ""
            md.append(f"- [ ] **#{t['id']}** [{t['project']}] ⏳ {t['title']}{who} — follow-up `{t['due_date']}`")
    if office_tasks:
        md.append("### Personal Secretary Tasks")
        for t in office_tasks:
            due = f" (due {t['due_date']})" if t["due_date"] else ""
            md.append(f"- [ ] **#{t['id']}** [{t['project']}] {t['title']}{due}")
    future_waiting = [t for t in all_waiting if not (t.get("due_date") and t["due_date"] <= today)]
    if future_waiting:
        md.append("### Parked (`Waiting-For` — not yet due)")
        for t in future_waiting[:6]:
            who = f" on {t['waiting_on']}" if (t.get("waiting_on") or "").strip() else ""
            until = f" · follow-up `{t['due_date']}`" if t.get("due_date") else ""
            md.append(f"- ⏳ **#{t['id']}** [{t['project']}] {t['title']} _(waiting{who}{until})_")
    if anna_todos:
        md.append("### BTEB / Anna Action Items")
        for j in anna_todos:
            md.append(f"- [ ] {j}")
    if brain_tasks:
        md.append("### Open Brain Tasks (top snapshot from `SHARED/TASKS.md`)")
        for bt in brain_tasks[:8]:
            md.append(f"- {bt}")
    if not (due_waiting or office_tasks or future_waiting or anna_todos or brain_tasks):
        md.append("- _All clear!_")

    from ..dev import collect_dev_status, render_dev_markdown  # lazy, see module docstring

    dev_rep = collect_dev_status(cfg, db, muscle=muscle_info)
    md += ["", "## Desk 4 — Software Dev & Server Fleet Health"]
    for e in dev_rep["entries"]:
        if e["section"] in ("server", "repo") or e["status"] in ("warn", "error"):
            md.append(f"- **[{e['badge']}]** {e['title']} — _{e['summary']}_")
    md.append("- _Full coding & fleet health report in [DEV_PROJECTS.md](DEV_PROJECTS.md)._")

    briefing_md = "\n".join(md) + "\n"
    briefing_path = write_markdown(out_dir / "BRIEFING.md", briefing_md)
    write_markdown(out_dir / "briefings" / f"{today}.md", briefing_md)
    dev_path = write_markdown(out_dir / "DEV_PROJECTS.md", render_dev_markdown(dev_rep, now_local))

    # 2. Full RADAR_ACADEMIC.md
    acad_md = [f"# Academic & AFAM Radar — Updated {now_local}", ""]
    if acad_items:
        acad_md.extend(_render_item_md(it) for it in acad_items)
    else:
        acad_md.append("_No items collected yet._")
    acad_path = write_markdown(out_dir / "RADAR_ACADEMIC.md", "\n".join(acad_md) + "\n")

    # 3. Full LEADS_AGENCY.md
    ag_md = [f"# Aperto Artists & BTEB Scout — Updated {now_local}", ""]
    if agency_items:
        ag_md.extend(_render_item_md(it) for it in agency_items)
    else:
        ag_md.append("_No items collected yet._")
    ag_path = write_markdown(out_dir / "LEADS_AGENCY.md", "\n".join(ag_md) + "\n")

    # 4. Crisp Telegram summary
    tg_lines = [
        f"HomeOffice Briefing ({today})",
        f"AI Muscle: {muscle_str} | Pending AI: {counts['pending_ai']}",
        "",
    ]
    if deadlines:
        tg_lines.append("DEADLINES (<=30d):")
        for days, d, it in deadlines[:5]:
            tg_lines.append(f"- {d} ({days}d): {it['title'][:70]}")
            tg_lines.append(f"  {it['url']}")
        tg_lines.append("")
    if top_acad:
        tg_lines.append(f"ACADEMIC / AFAM ({len(top_acad)} top):")
        for it in top_acad[:4]:
            sc = f"{it['ai_score']}/100" if it.get("ai_score") is not None else it["rule_priority"].upper()
            tg_lines.append(f"- [{sc}] {it['title'][:75]}")
            tg_lines.append(f"  {it['url']}")
        tg_lines.append("")
    if top_agency:
        tg_lines.append(f"AGENCY SCOUT ({len(top_agency)} top):")
        for it in top_agency[:4]:
            sc = f"{it['ai_score']}/100" if it.get("ai_score") is not None else it["rule_priority"].upper()
            tg_lines.append(f"- [{sc}] {it['title'][:75]}")
            tg_lines.append(f"  {it['url']}")
        tg_lines.append("")
    if office_tasks:
        tg_lines.append(f"OFFICE TASKS ({len(office_tasks)} open):")
        for t in office_tasks[:5]:
            due = f" [{t['due_date']}]" if t["due_date"] else ""
            tg_lines.append(f"- #{t['id']} {t['title'][:70]}{due}")

    return {
        "briefing_path": str(briefing_path),
        "academic_path": str(acad_path),
        "agency_path": str(ag_path),
        "dev_path": str(dev_path),
        "telegram_text": "\n".join(tg_lines).strip(),
        "top_academic": len(top_acad),
        "top_agency": len(top_agency),
        "upcoming_deadlines": len(deadlines),
    }
