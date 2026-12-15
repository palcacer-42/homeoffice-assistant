"""TODAY — the office agent's daily page, parsed for the cockpit.

The morning shift writes ``SHARED/HOMEOFFICE/office/TODO-<date>.md``. This module
reads that file (read-mostly) and exposes it as rows for `ho tui` / `ho today`,
so the human's single entry point is the cockpit instead of a markdown file.

Write contract (deliberately minimal — the file belongs to the office agent):
  - toggling a checkbox flips exactly one character (``[ ]`` <-> ``[x]``);
  - a ticked line appends one plain line to ``## Verlauf`` with the real time;
  - nothing else in the file is ever reformatted, reordered or deleted.
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

TODO_DIR = Path("HOMEOFFICE") / "office"
TODO_GLOB = "TODO-*.md"

CHECKBOX_RE = re.compile(r"^\s*-\s*\[([ xX])\]\s*(.*)$")
BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
TAG_RE = re.compile(r"\[([^\[\]]{1,24})\]")
MINUTES_RE = re.compile(r"~?\s*(\d{1,3})\s*(?:min|Min|minuten|Minuten|m)\b")
APPROVAL_RE = re.compile(
    r"APPROVAL(?:\s+NEEDED:\s*(yes|ja|no|nein))?"
    r"|APROBACI[ÓO]N(?:\s*(?:NECESARIA)?\s*:\s*(s[íi]|no|yes))?",
    re.I,
)
SECTION_RE = re.compile(r"^##\s+(.*)$")
SCORE_RE = re.compile(r"\((\d{1,3})\s*/\s*100")
# "20.12." / "20.12.2026" / "2026-12-20" plus the trailing "(8d)" the agent writes
# "15.12.", "15.12.2026", "2026-12-15".
# The closing dot in "dd.mm." is followed by a space, and a trailing \b there can
# never match (two non-word chars) — the pattern silently fell through to the
# relative "(3d)" form and produced a drifting date. Anchor on digits instead.
DUE_RE = re.compile(
    r"(?<!\d)(\d{1,2})\.(\d{1,2})\.?(\d{4})?(?!\d)"
    r"|(?<!\d)(20\d{2})-(\d{2})-(\d{2})(?!\d)"
)
DAYS_RE = re.compile(r"\((\d{1,3})\s*d\)")
BACKTICK_RE = re.compile(r"`([^`]+)`")


def todo_dir(brain_shared: str | Path) -> Path:
    return Path(str(brain_shared)).expanduser() / TODO_DIR


def find_todo(brain_shared: str | Path, day: str | None = None) -> Path | None:
    """Today's TODO file, else the newest one that exists (never fails loudly)."""
    d = todo_dir(brain_shared)
    if not d.is_dir():
        return None
    wanted = f"TODO-{(day or date.today().isoformat())}.md"
    exact = d / wanted
    if exact.is_file():
        return exact
    files = sorted(d.glob(TODO_GLOB))
    return files[-1] if files else None


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _parse_due(body: str, today: date) -> str:
    """Best-effort ISO due date from 'dd.mm.', 'dd.mm.yyyy' or 'yyyy-mm-dd'."""
    for m in DUE_RE.finditer(body):
        try:
            if m.group(1):
                d, mo = int(m.group(1)), int(m.group(2))
                y = int(m.group(3)) if m.group(3) else today.year
                if not m.group(3) and date(y, mo, d) < today - timedelta(days=45):
                    y += 1
                return date(y, mo, d).isoformat()
            return date(int(m.group(4)), int(m.group(5)), int(m.group(6))).isoformat()
        except (ValueError, TypeError):
            continue
    return ""


def _parse_item(idx: int, done: bool, body: str) -> dict[str, Any]:
    raw = body
    today = date.today()
    must = "[MUST]" in body.upper()
    quick = "quick win" in body.lower()
    minutes: int | None = None
    m = MINUTES_RE.search(body)
    if m:
        minutes = int(m.group(1))

    approval = False
    for ap in APPROVAL_RE.finditer(body):
        # English branch fills group(1); Spanish "APROBACIÓN: sí|no" fills group(2).
        # Reading only group(1) made every Spanish line look like approval-needed.
        verdict = (ap.group(1) or ap.group(2) or "").lower()
        if verdict not in ("no", "nein"):
            approval = True
            break

    score: int | None = None
    sc = SCORE_RE.search(body)
    if sc:
        score = int(sc.group(1))

    due = _parse_due(body, today)
    if not due:
        dm = DAYS_RE.search(body)
        if dm:
            due = (today + timedelta(days=int(dm.group(1)))).isoformat()

    bold = BOLD_RE.search(body)
    head = bold.group(1) if bold else body
    tail = body[bold.end():] if bold else ""

    project = ""
    flags: list[str] = []
    for tag in TAG_RE.findall(head):
        t = tag.strip()
        if t.upper() in ("MUST", "QUICK WIN", "QUICK"):
            continue
        if not project:
            project = t
        else:
            flags.append(t)

    title = _clean(TAG_RE.sub("", head)) or _clean(body)

    # the backticked path is the most reliable source pointer
    sources = BACKTICK_RE.findall(tail)
    source = sources[0] if sources else ""
    bits = [b.strip() for b in re.split(r"[·|]", tail) if b.strip()]
    who_waits = ""
    for b in bits:
        if BACKTICK_RE.search(b) or APPROVAL_RE.search(b) or DUE_RE.search(b) or DAYS_RE.search(b):
            continue
        who_waits = b
        break

    return {
        "id": idx,
        "kind": "todo",
        "section": "todo",
        "title": title,
        "project": project or "General",
        "must": must,
        "quick": quick,
        "minutes": minutes,
        "approval": approval,
        "score": score,
        "due": due,
        "who_waits": who_waits,
        "source": source,
        "done": done,
        "raw": raw,
    }


def parse_todo(path: Path) -> dict[str, Any]:
    """Parse a TODO-<date>.md into rows + the raw named sections."""
    day = path.stem.replace("TODO-", "")
    items: list[dict[str, Any]] = []
    sections: dict[str, list[str]] = {"Wartend": [], "Entscheidungen für Alex": [], "Verlauf": []}
    current = ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""

    for line in text.splitlines():
        sec = SECTION_RE.match(line)
        if sec:
            current = sec.group(1).strip()
            sections.setdefault(current, [])
            continue
        box = CHECKBOX_RE.match(line)
        if box and not current:
            items.append(_parse_item(len(items), box.group(1).lower() == "x", box.group(2)))
            continue
        if current and line.strip():
            sections[current].append(line.strip())

    decisions = [
        l for sec_name, sec_lines in sections.items()
        if sec_name.strip().lower().startswith((
            "decisiones para",
            "decisiones",
            "entscheidungen für",
            "decisions",
        ))
        for l in sec_lines
        if l.strip() not in (
            "- — nichts offen —", "— nichts offen —",
            "- — nada abierto —", "— nada abierto —",
        )
    ]
    waiting = [
        l for sec_name in ("En espera", "Wartend")
        for l in sections.get(sec_name, [])
        if l.strip() not in (
            "- — nichts geparkt —", "— nichts geparkt —",
            "- — nada aparcado —", "— nada aparcado —",
        )
    ]
    verlauf = sections.get("Registro") or sections.get("Verlauf") or []

    return {
        "day": day,
        "path": str(path),
        "items": items,
        "waiting": waiting,
        "decisions": decisions,
        "verlauf": verlauf,
        "open": sum(1 for it in items if not it["done"]),
    }


def ordered(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Open first, then MUST, then soonest due, then the file's own order."""
    def key(it: dict[str, Any]) -> tuple[int, int, str, int]:
        return (1 if it["done"] else 0,
                0 if it.get("must") else 1,
                it.get("due") or "9999-12-31",
                it["id"])
    return sorted(items, key=key)


def load(brain_shared: str | Path, day: str | None = None) -> dict[str, Any]:
    path = find_todo(brain_shared, day)
    if not path:
        return {"day": day or date.today().isoformat(), "path": "", "items": [],
                "waiting": [], "decisions": [], "verlauf": [], "open": 0}
    return parse_todo(path)


def toggle(path: str | Path, row_id: int) -> dict[str, Any]:
    """Flip one checkbox in place and log it. Returns {ok, done, title}."""
    p = Path(path)
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"ok": False, "error": f"cannot read {p}"}

    seen = 0
    target = None
    for i, line in enumerate(lines):
        box = CHECKBOX_RE.match(line)
        if not box:
            continue
        if seen == row_id:
            target = i
            break
        seen += 1

    if target is None:
        return {"ok": False, "error": f"row {row_id} not found"}

    line = lines[target]
    now_done = "[x]" not in line and "[X]" not in line
    if now_done:
        lines[target] = CHECKBOX_RE.sub(r"- [x] \2", line, count=1)
    else:
        lines[target] = CHECKBOX_RE.sub(r"- [ ] \2", line, count=1)

    m = CHECKBOX_RE.match(lines[target])
    title = _clean(BOLD_RE.sub(r"\1", m.group(2))) if m else ""
    stamp = datetime.now().strftime("%H:%M")

    if now_done:
        entry = f"- {stamp} ✓ {title} (ho tui)"
        idx = next(
            (i for i, l in enumerate(lines)
             if l.strip().startswith(("## Registro", "## Verlauf"))),
            -1,
        )
        if idx >= 0:
            lines.insert(idx + 1, entry)
        else:
            lines.extend(["", "## Registro", entry])

    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "done": now_done, "title": title}


def add_note(path: str | Path, text: str, *, author: str = "ho tui") -> dict[str, Any]:
    """Append one plain line under `## Registro` without reformatting anything."""
    body = " ".join(str(text or "").split()).strip()
    if not body:
        return {"ok": False, "error": "nota vacía"}
    p = Path(path)
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {"ok": False, "error": f"cannot read {p}"}
    stamp = datetime.now().strftime("%H:%M")
    entry = f"- {stamp} · {body} ({author})"
    idx = next(
        (i for i, l in enumerate(lines)
         if l.strip().startswith(("## Registro", "## Verlauf"))),
        -1,
    )
    if idx >= 0:
        lines.insert(idx + 1, entry)
    else:
        lines.extend(["", "## Registro", entry])
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"ok": True, "entry": entry}


def render_report(page: dict[str, Any]) -> str:
    """Plain-text version for `ho today` (no curses)."""
    out: list[str] = []
    head = f"HOY {page['day']}"
    if page["path"]:
        head += f"   ({page['open']} abiertas)"
    out.append(head)
    out.append("=" * len(head))
    if not page["items"]:
        out.append("Aún no hay página TODO para hoy — el turno de mañana (07:40) la genera.")
        return "\n".join(out) + "\n"
    for it in page["items"]:
        box = "[x]" if it["done"] else "[ ]"
        tags = []
        if it["must"]:
            tags.append("MUST")
        if it["quick"]:
            tags.append("QUICK")
        if it["approval"]:
            tags.append("APROBACIÓN")
        tag_s = (" " + " ".join(f"<{t}>" for t in tags)) if tags else ""
        mins = f" ~{it['minutes']}m" if it["minutes"] else ""
        inv = " FUENTE:" + it["source"] if it["source"] else ""
        out.append(f"{box} [{it['project']}]{tag_s} {it['title']}{mins}")
        out.append(f"      vence: {it['due'] or '—'}{inv}")
    if page["waiting"]:
        out.append("")
        out.append("En espera:")
        out.extend(f"  {l.lstrip('- ').strip()}" for l in page["waiting"])
    if page["decisions"]:
        out.append("")
        out.append("Decisiones abiertas:")
        out.extend(f"  {l.lstrip('- ').strip()}" for l in page["decisions"])
    return "\n".join(out) + "\n"
