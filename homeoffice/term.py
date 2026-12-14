"""Clean ANSI terminal renderer for HomeOffice Assistant (Ghostty / TUIOS friendly)."""

from __future__ import annotations

import json
import os
import sys
from datetime import date
from typing import Any

from .db import Database
from .desks.briefing import _days_until, _read_agency_todo_highlights, _read_open_brain_tasks


def _use_color() -> bool:
    if os.environ.get("NO_COLOR"):
        return False
    return sys.stdout.isatty() or bool(os.environ.get("FORCE_COLOR"))


def _c(code: str, text: str) -> str:
    if not _use_color():
        return text
    return f"\033[{code}m{text}\033[0m"


BOLD = "1"
DIM = "2"
RED = "31;1"
GREEN = "32;1"
YELLOW = "33;1"
BLUE = "34;1"
CYAN = "36;1"
MAGENTA = "35;1"


def _score_tag(it: dict[str, Any]) -> str:
    if it.get("ai_score") is not None:
        sc = int(it["ai_score"])
        color = GREEN if sc >= 80 else (YELLOW if sc >= 60 else DIM)
        return _c(color, f"{sc:3d}/100")
    pr = it["rule_priority"].upper()
    color = RED if pr == "URGENT" else (YELLOW if pr == "HIGH" else DIM)
    return _c(color, f"{pr:>6s}")


def _deadline_tag(it: dict[str, Any]) -> str:
    d = it.get("ai_deadline") or it.get("deadline_at") or ""
    if not d:
        return ""
    days = _days_until(d)
    if days is None:
        return f"due {d}"
    if days < 0:
        return _c(DIM, f"expired {d}")
    if days <= 7:
        return _c(RED, f"DUE {d} ({days}d!)")
    if days <= 21:
        return _c(YELLOW, f"due {d} ({days}d)")
    return _c(DIM, f"due {d} ({days}d)")


def _state_tag(state: str) -> str:
    if state == "starred":
        return _c(YELLOW, "★")
    if state == "approved":
        return _c(GREEN, "✓")
    if state == "applied":
        return _c(CYAN, "✉")
    return " "


def render_terminal_brief(cfg: dict[str, Any], db: Database, muscle: dict[str, Any]) -> str:
    counts = db.summary_counts()
    acad = db.list_items(desk="academic", limit=50)
    agency = db.list_items(desk="agency", limit=50)
    office_tasks = db.list_tasks(status="open")
    today_iso = date.today().isoformat()
    due_waiting = db.list_waiting_tasks(due_on_or_before=today_iso)
    all_waiting = db.list_waiting_tasks()
    anna_todos = _read_agency_todo_highlights(cfg.get("brain_shared_dir", ""), max_items=5)
    brain_tasks = _read_open_brain_tasks(cfg.get("brain_shared_dir", ""), max_items=5)

    def is_top(x: dict[str, Any]) -> bool:
        if x.get("ai_status") == "done" and x.get("ai_score") is not None:
            return int(x["ai_score"]) >= 60
        return x["rule_priority"] in ("urgent", "high")

    top_acad = [x for x in acad if is_top(x)][:10]
    top_agency = [x for x in agency if is_top(x)][:10]

    deadlines: list[tuple[int, str, dict[str, Any]]] = []
    for it in acad + agency:
        if not is_top(it):
            continue
        d = it.get("ai_deadline") or it.get("deadline_at") or ""
        days = _days_until(d)
        if days is not None and 0 <= days <= 30:
            deadlines.append((days, d, it))
    deadlines.sort(key=lambda t: t[0])

    if muscle.get("muscle_online"):
        up = ", ".join(muscle.get("preferred_chat") or muscle.get("active_chat") or [])
        m_str = _c(GREEN, f"ONLINE ({up})")
    else:
        m_str = _c(YELLOW, "SLEEPING (queued locally)")

    lines: list[str] = []
    lines.append(_c(BOLD, f"━━━ HOMEOFFICE SECRETARY · {date.today().isoformat()} ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"))
    lines.append(
        f"  AI Muscle: {m_str}  |  Active: {_c(BOLD, str(counts['total_items']))}"
        f"  |  Pending AI: {_c(CYAN if counts['pending_ai'] else DIM, str(counts['pending_ai']))}"
        f"  |  Tasks: {_c(BOLD, str(counts['open_office_tasks']))}"
    )

    if deadlines:
        lines.append("")
        lines.append(_c(RED, "▸ UPCOMING DEADLINES (≤30 days)"))
        for days, d, it in deadlines[:8]:
            badge = _c(RED if days <= 7 else YELLOW, f"{d} ({days:2d}d)")
            lines.append(f"  #{it['id']:<3d} {badge}  [{it['desk'][:4]}] {it['title'][:82]}")

    lines.append("")
    lines.append(_c(CYAN, f"▸ DESK 1 · ACADEMIC & AFAM RADAR ({len(top_acad)} top / {len(acad)} total)"))
    if not top_acad:
        lines.append(_c(DIM, "  (No high-priority academic items right now. Try: ho list --desk academic)"))
    for it in top_acad:
        dl = _deadline_tag(it)
        dl_part = f" · {dl}" if dl else ""
        inst = f" · {it['institution']}" if it.get("institution") else ""
        lines.append(f"  {_state_tag(it['user_state'])} #{it['id']:<3d} [{_score_tag(it)}] {it['title'][:85]}")
        lines.append(_c(DIM, f"          {it['source']}{inst}") + (f" · {dl}" if dl else ""))
        if it.get("ai_next_action"):
            lines.append(f"          {_c(GREEN, '→')} {it['ai_next_action'][:100]}")

    lines.append("")
    lines.append(_c(MAGENTA, f"▸ DESK 2 · APERTO ARTISTS & BTEB SCOUT ({len(top_agency)} top / {len(agency)} total)"))
    if not top_agency:
        lines.append(_c(DIM, "  (No high-priority agency leads right now. Try: ho list --desk agency)"))
    for it in top_agency:
        dl = _deadline_tag(it)
        projects = []
        try:
            projects = json.loads(it.get("ai_matched_projects") or "[]")
        except json.JSONDecodeError:
            pass
        proj_str = f" · Roster: {', '.join(projects[:3])}" if projects else ""
        lines.append(f"  {_state_tag(it['user_state'])} #{it['id']:<3d} [{_score_tag(it)}] {it['title'][:85]}")
        lines.append(_c(DIM, f"          {it['source']}{proj_str}") + (f" · {dl}" if dl else ""))
        if it.get("ai_next_action"):
            lines.append(f"          {_c(GREEN, '→')} {it['ai_next_action'][:100]}")

    lines.append("")
    lines.append(_c(BLUE, "▸ DESK 3 · OFFICE TASKS & PRIORITIES"))
    if due_waiting:
        for t in due_waiting[:5]:
            who = f"on {t['waiting_on']} · " if (t.get("waiting_on") or "").strip() else ""
            lines.append(
                f"  {_c(YELLOW, '[⏳ FOLLOW-UP]')} T#{t['id']} [{t['project']}] {t['title']} "
                + _c(YELLOW, f"[{who}due {t['due_date']}]")
            )
    if office_tasks:
        for t in office_tasks[:8]:
            due = _c(YELLOW, f" [due {t['due_date']}]") if t["due_date"] else ""
            lines.append(f"  [ ] T#{t['id']} [{t['project']}] {t['title']}{due}")
    elif not due_waiting:
        lines.append(_c(DIM, "  (No personal office tasks. Add one: ho task add \"...\" --project Agency --due YYYY-MM-DD)"))
    quiet_waiting = max(0, len(all_waiting) - len(due_waiting))
    if quiet_waiting:
        lines.append(_c(DIM, f"  Waiting-For ledger: {quiet_waiting} parked item(s) (see: ho task list --waiting)"))
    if anna_todos:
        lines.append(_c(DIM, f"  BTEB / Anna open items: {len(anna_todos)} (see BRIEFING.md)"))
    if brain_tasks:
        lines.append(_c(DIM, f"  Brain TASKS.md open snapshot: {len(brain_tasks)} shown in BRIEFING.md"))

    lines.append("")
    lines.append(
        _c(
            DIM,
            "Commands: ho tui | ho doctor | ho update | ho show <id> | ho task wait <id> --on \"...\" --until YYYY-MM-DD",
        )
    )
    return "\n".join(lines)


def render_item_detail(it: dict[str, Any]) -> str:
    projects = []
    try:
        projects = json.loads(it.get("ai_matched_projects") or "[]")
    except json.JSONDecodeError:
        pass
    kws = []
    try:
        kws = json.loads(it.get("matched_keywords") or "[]")
    except json.JSONDecodeError:
        pass

    lines = [
        _c(BOLD, f"━━━ ITEM #{it['id']} · {it['desk'].upper()} ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"),
        f"  Title:       {_c(BOLD, it['title'])}",
        f"  URL:         {_c(CYAN, it['url'])}",
        f"  Source:      {it['source']}   |   State: {it['user_state']}   |   Score: {_score_tag(it)}",
    ]
    if it.get("institution"):
        lines.append(f"  Institution: {it['institution']}")
    if it.get("location"):
        lines.append(f"  Location:    {it['location']}")
    dl = _deadline_tag(it)
    if dl:
        lines.append(f"  Deadline:    {dl}")
    if projects:
        lines.append(f"  Roster fit:  {_c(MAGENTA, ', '.join(projects))}")
    if kws:
        lines.append(f"  Keywords:    {', '.join(kws)}")
    if it.get("ai_summary"):
        lines.append("")
        lines.append(_c(BOLD, "  AI Summary:"))
        lines.append(f"  {it['ai_summary']}")
    if it.get("ai_next_action"):
        lines.append("")
        lines.append(_c(GREEN, f"  Next Action: {it['ai_next_action']}"))
    if it.get("desk") == "mail":
        from . import mail as mailmod
        msg = mailmod.local_message(it.get("url") or "")
        if msg and msg.get("body"):
            lines.append("")
            lines.append(_c(BOLD, "  Message:"))
            lines.extend(f"  {ln}" for ln in msg["body"][:3000].splitlines())
    if it.get("raw_text"):
        lines.append("")
        lines.append(_c(DIM, "  Excerpt:"))
        lines.append(f"  {it['raw_text'][:900]}")
    lines.append("")
    lines.append(_c(DIM, f"  Actions: ho star {it['id']} | ho approve {it['id']} | ho applied {it['id']} | ho dismiss {it['id']}"))
    return "\n".join(lines)


def render_item_list(items: list[dict[str, Any]], title: str) -> str:
    lines = [_c(BOLD, f"━━━ {title} ({len(items)}) ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━")]
    if not items:
        lines.append(_c(DIM, "  (empty)"))
        return "\n".join(lines)
    for it in items:
        dl = _deadline_tag(it)
        dl_part = f" · {dl}" if dl else ""
        lines.append(f"  {_state_tag(it['user_state'])} #{it['id']:<3d} [{_score_tag(it)}] {it['title'][:85]}{dl_part}")
    return "\n".join(lines)
