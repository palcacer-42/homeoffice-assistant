"""TASKS.md — the brain's shared task list, parsed for the cockpit.

Why this exists: `SHARED/TASKS.md` is where every agent writes what it left open,
but until 2026-12-13 **no tool read it**. The file grew to 1 871 lines with 46 % of
its open items older than two weeks, and asking a human to decide on them meant
asking about text he could not see. This module puts the list in `ho tui`.

Read-mostly contract (same discipline as `today.py`):
  - completing an item flips exactly one character (``[ ]`` -> ``[x]``) and appends
    `` (ho tui, <date>)`` to that same line;
  - nothing else in the file is ever reformatted, reordered or deleted;
  - a file that cannot be parsed yields no rows instead of taking the TUI down.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Any

TASKS_FILE = "TASKS.md"

SECTION_RE = re.compile(r"^##\s+(.*)$")
ITEM_RE = re.compile(r"^(\s*)- \[( |x|X|~)\]\s+(.*)$")
# An annotation is an indented bullet under an item: "  - <texto> (ho tui, fecha, autor)".
ANNOT_RE = re.compile(r"^(\s+)[-*]\s+(.+)$")
DATE_RE = re.compile(r"(\d{4}-\d\d-\d\d)")
# "2026-12-13 — workstation.local (pi) — título"
HEADER_RE = re.compile(r"^(\d{4}-\d\d-\d\d)?\s*(?:—|-)?\s*([^—]*?)\s*—\s*(.*)$")
AGENT_RE = re.compile(r"\(([^)]*)\)\s*$")
TAG_RE = re.compile(r"^\*\*(.+?)\*\*")


def tasks_path(brain_shared: str | Path) -> Path:
    return Path(str(brain_shared)).expanduser() / TASKS_FILE


def load(brain_shared: str | Path, *, today: date | None = None) -> dict[str, Any]:
    """Parse TASKS.md into ``{path, sections, items, stale, done, error}``."""
    path = tasks_path(brain_shared)
    day = today or date.today()
    out: dict[str, Any] = {
        "path": str(path),
        "day": day.isoformat(),
        "sections": [],
        "items": [],
        "error": "",
    }
    if not path.is_file():
        out["error"] = "sin TASKS.md en el brain"
        return out
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        out["error"] = f"{type(exc).__name__}: {exc}"
        return out

    section: dict[str, Any] | None = None
    last_item: dict[str, Any] | None = None
    for idx, raw in enumerate(lines, start=1):
        head = SECTION_RE.match(raw)
        if head:
            title = head.group(1).strip()
            found = DATE_RE.search(title)
            stamp = date.fromisoformat(found.group(1)) if found else None
            body = HEADER_RE.match(title)
            agent = ""
            if body:
                agent = body.group(2).strip()
            section = {
                "title": title,
                "date": stamp,
                "age": (day - stamp).days if stamp else None,
                "agent": agent,
                "line": idx,
                "open": 0,
                "done": 0,
            }
            out["sections"].append(section)
            continue
        item = ITEM_RE.match(raw)
        if not item:
            note = ANNOT_RE.match(raw)
            if note and last_item is not None and section is not None:
                last_item.setdefault("annotations", []).append(note.group(2).strip())
            elif raw.strip():
                last_item = None
            continue
        marker, text = item.group(2), item.group(3).strip()
        done = marker in ("x", "X")
        section["done" if done else "open"] += 1
        last_item = {
            "line": idx,
            "section": section["title"],
            "section_age": section["age"],
            "section_agent": section["agent"],
            "section_line": section["line"],
            "done": done,
            "legacy_claim": marker == "~",
            "text": text,
            "plain": plain(text),
            "project": _project_of(text),
            "annotations": [],
        }
        out["items"].append(last_item)
    out["stale"] = sum(1 for it in out["items"] if not it["done"] and (it["section_age"] or 0) > 14)
    return out


_MD_RE = re.compile(r"(\*\*|\*|`)")


def plain(text: str) -> str:
    """Quita el marcado ligero para poder leerlo en una fila de 40 columnas."""
    return _MD_RE.sub("", text).strip()


def _project_of(text: str) -> str:
    for tag in ("AFAM", "BTEB", "Aperto", "HomeCloud", "Webpage", "Gaming", "Desktop"):
        if f"[{tag}]" in text:
            return tag
    return ""


def ordered(page: dict[str, Any], *, stale_only: bool = False, query: str = "") -> list[dict[str, Any]]:
    """Open items, oldest section first: rot shows up at the top."""
    rows = [it for it in page.get("items") or [] if not it["done"]]
    if stale_only:
        rows = [it for it in rows if (it["section_age"] or 0) > 14]
    if query:
        needle = query.casefold()
        rows = [
            it for it in rows
            if needle in f"{it['text']} {it['section']} {it['project']}".casefold()
        ]
    return sorted(rows, key=lambda it: (-(it["section_age"] or 0), it["line"]))


def complete(brain_shared: str | Path, line: int, *, stamp: str | None = None) -> dict[str, Any]:
    """Tick one item: flip ``[ ]``→``[x]`` and note who did it. Nothing else changes."""
    path = tasks_path(brain_shared)
    if not path.is_file():
        return {"ok": False, "error": "sin TASKS.md"}
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if not (1 <= line <= len(lines)):
        return {"ok": False, "error": "línea fuera de rango"}
    match = ITEM_RE.match(lines[line - 1])
    if not match or match.group(2) in ("x", "X"):
        return {"ok": False, "error": "esa línea no es un ítem abierto"}
    prefix, _marker, text = match.group(1), match.group(2), match.group(3)
    day = stamp or date.today().isoformat()
    new_line = f"{prefix}- [x] {text.rstrip()} (ho tui, {day})\n"
    lines[line - 1] = new_line
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)
    return {"ok": True, "line": line, "text": text.strip(), "path": str(path)}


def annotate(
    brain_shared: str | Path,
    line: int,
    note: str,
    *,
    author: str = "ho tui",
    stamp: str | None = None,
) -> dict[str, Any]:
    """Append an annotation under one item — append-only, never rewrites the item.

    The note goes after the item's existing annotations, as an indented bullet:

        - [ ] **Tarea** …
          - la nota (ho tui, 2026-12-14, homeoffice@workstation)

    Nothing else in the file moves, so two agents annotating different items
    never fight over the same lines.
    """
    text = " ".join(str(note or "").split()).strip()
    if not text:
        return {"ok": False, "error": "nota vacía"}
    path = tasks_path(brain_shared)
    if not path.is_file():
        return {"ok": False, "error": "sin TASKS.md"}
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    if not (1 <= line <= len(lines)):
        return {"ok": False, "error": "línea fuera de rango"}
    match = ITEM_RE.match(lines[line - 1])
    if not match:
        return {"ok": False, "error": "esa línea no es un ítem de TASKS.md"}
    indent = match.group(1)
    day = stamp or date.today().isoformat()
    new_line = f"{indent}  - {text} ({author}, {day})\n"
    at = line  # 0-based index of the line *after* the item
    while at < len(lines) and ANNOT_RE.match(lines[at]):
        at += 1
    lines.insert(at, new_line)
    tmp = path.with_suffix(".md.tmp")
    tmp.write_text("".join(lines), encoding="utf-8")
    tmp.replace(path)
    return {"ok": True, "line": line, "at": at + 1, "text": text, "path": str(path)}
