"""Structured project cards for the agency workspaces.

Reads the live `SHARED/PROJECTS/` tree (top-level `*.md` and project folders with
a `README.md`) and turns each project document into one auditable row:

  * ``status``  — the project's own **Stand** line when declared, otherwise a
    derived line from open checkboxes and the latest dated log entry;
  * ``tasks``   — every markdown checkbox (`- [ ]` / `- [x]`) with line numbers;
  * ``notes``   — explicit note lines / blocks plus a short summary paragraph;
  * ``recent``  — the latest `## YYYY-MM-DD — ...` headings of the document;
  * ``updated`` — file modification date.

Everything is deterministic pure Python stdlib, read-only, and safe to call on
every reload: no network, no LLM, no writes. A project that is not in a fixed
allow-list still shows up — classification is by filename prefix + deterministic
keywords, never by an allow-list that rots when a new project is started.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .overview import CATEGORY_ORDER, _PROJECT_FILE_CATEGORY, categorize_text

SCOPES = ("bteb", "aperto", "afam")
CATEGORY_SCOPE = {
    "BTEB (Aislado)": "bteb",
    "Aperto Artists": "aperto",
    "AFAM y Academia": "afam",
    "Sonate / Proyectos Artísticos": "aperto",
    "Newsletter & Editorial": "aperto",
}

# Files that are reference manuals rather than live project sheets.
_SKIP_NAME_PARTS = ("manual", "readme", "plantilla", "index", "crm", "kontakte", "prompt", "presentacion", "italien-db", "manifesto")

_CHECKBOX_RE = re.compile(r"^\s*[-*]\s+\[([ xX~])\]\s+(.*)$")
_STATUS_LINE_RE = re.compile(
    r"^\s*(?:\*\*|__)?\s*(?:status|estado|stand|state)\s*(?:\*\*|__)?\s*[:=]\s*(.+)$",
    re.IGNORECASE,
)
_DATED_HEAD_RE = re.compile(r"^##\s+(\d{4}-\d{2}-\d{2})\s*(?:[—–-]\s*)?(.*)$")
_NOTE_LINE_RE = re.compile(r"^\s*[-*]\s*(?:nota|notas|note|notes|hinweis|anotaci[oó]n)\s*[:：]\s*(.+)$", re.IGNORECASE)
_NOTE_HEADINGS = ("nota", "notas", "notes", "contexto", "resumen", "descripci")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _clean(text: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    s = re.sub(r"`(.+?)`", r"\1", s)
    s = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _scope_for(display: str, rel: str, body: str, path: Path) -> str:
    low = f"{display} {rel}".lower()
    if "afam" in low or rel.startswith("HOMEOFFICE/office/AFAM"):
        return "afam"
    if "managementagency" in low or "bteb" in low:
        return "bteb"
    if "aperto" in low or "sonate" in low or "pedroalcacernewsletter" in low:
        return "aperto"
    parent_name = path.parent.name + ".md" if path.name.lower() in ("readme.md", "index.md") else path.name
    cat = _PROJECT_FILE_CATEGORY.get(path.name) or _PROJECT_FILE_CATEGORY.get(parent_name) or categorize_text(display)
    if cat in CATEGORY_SCOPE:
        return CATEGORY_SCOPE[cat]
    # Unknown / general projects stay visible as `other` instead of being
    # force-fitted into an agency where they do not belong.
    return "other"


def _title_of(body: str, stem: str) -> str:
    for ln in body.splitlines()[:8]:
        if ln.startswith("# "):
            return _clean(ln[2:]) or stem
    return stem.replace("-", " ").replace("_", " ").strip() or stem


def _parse_tasks(lines: list[str]) -> list[dict[str, Any]]:
    tasks: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, 1):
        m = _CHECKBOX_RE.match(raw)
        if not m:
            continue
        mark = m.group(1)
        text = _clean(m.group(2))
        if not text:
            continue
        tasks.append({
            "done": mark in ("x", "X"),
            "waiting": mark == "~",
            "text": text[:240],
            "line": idx,
        })
    return tasks


def _parse_status(lines: list[str], tasks: list[dict[str, Any]], logged: list[dict[str, Any]]) -> str:
    for raw in lines[:60]:
        m = _STATUS_LINE_RE.match(raw)
        if m:
            val = _clean(m.group(1)).strip("* ")
            if val:
                return val[:180]
    # Heading `## Status` followed by the next non-empty line.
    for i, raw in enumerate(lines):
        if raw.strip().lower() in ("## status", "## estado", "## stand", "### status", "### estado"):
            for nxt in lines[i + 1 : i + 4]:
                if nxt.strip():
                    return _clean(nxt) or "—"
    open_n = sum(1 for t in tasks if not t["done"])
    done_n = sum(1 for t in tasks if t["done"])
    if tasks:
        st = f"{open_n} abiertas · {done_n} hechas"
        if logged:
            st += f" · último cambio {logged[0]['date']}"
        return st
    if logged:
        return f"Activo · último cambio {logged[0]['date']}"
    return "Sin estado declarado"


def _parse_notes(lines: list[str], tasks: list[dict[str, Any]], status: str) -> list[str]:
    notes: list[str] = []
    in_notes = False
    for raw in lines:
        s = raw.strip()
        if s.startswith("#"):
            low = s.lstrip("# ").strip().lower()
            in_notes = any(low.startswith(h) for h in _NOTE_HEADINGS)
            continue
        if in_notes and s and not _CHECKBOX_RE.match(raw):
            cleaned = _clean(s.lstrip("-* ").strip())
            if cleaned and len(cleaned) > 3:
                notes.append(cleaned[:220])
            if len(notes) >= 8:
                break
        m = _NOTE_LINE_RE.match(raw)
        if m:
            cleaned = _clean(m.group(1))
            if cleaned:
                notes.append(cleaned[:220])
    if not notes:
        for raw in lines[1:40]:
            s = raw.strip()
            if not s or s.startswith(("#", "|", "---", ">", "```")):
                continue
            if _CHECKBOX_RE.match(raw) or _STATUS_LINE_RE.match(raw):
                continue
            if re.match(r"^\*\*[^*]+:?\*\*", s) and ":" in s[:40]:
                continue
            note = _clean(s.lstrip("-* ").strip())
            if len(note) >= 20 and note.lower() != status.lower():
                notes.append(note[:220])
            if len(notes) >= 4:
                break
    # de-duplicate preserving order
    seen: set[str] = set()
    out: list[str] = []
    for n in notes:
        if n.lower() not in seen:
            seen.add(n.lower())
            out.append(n)
    return out[:8]


def _parse_logged(lines: list[str]) -> list[dict[str, Any]]:
    logged: list[dict[str, Any]] = []
    for idx, raw in enumerate(lines, 1):
        m = _DATED_HEAD_RE.match(raw.strip())
        if not m:
            continue
        logged.append({"date": m.group(1), "headline": _clean(m.group(2))[:160] or "cambio", "line": idx})
    logged.sort(key=lambda x: x["date"], reverse=True)
    return logged


def parse_project_file(path: Path, shared_dir: Path) -> dict[str, Any] | None:
    body = _read(path)
    if not body:
        return None
    rel = ""
    try:
        rel = path.relative_to(shared_dir).as_posix()
    except ValueError:
        rel = path.as_posix()
    lines = body.splitlines()
    tasks = _parse_tasks(lines)
    logged = _parse_logged(lines)
    status = _parse_status(lines, tasks, logged)
    notes = _parse_notes(lines, tasks, status)
    stem = path.stem
    if stem.lower() in ("readme", "index") and path.parent.name:
        stem = path.parent.name
    scope = _scope_for(stem, rel, body, path)
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds")
    except OSError:
        mtime = ""
    open_lines = [t["line"] for t in tasks if not t["done"]]
    title = _title_of(body, stem)
    return {
        "id": rel or str(path),
        "_row_kind": "project",
        "scope": scope,
        "title": title,
        "name": stem,
        "path": str(path),
        "rel_path": rel,
        "status": status,
        "tasks": tasks,
        "notes": notes,
        "recent": logged[:4],
        "updated": mtime,
        "progress": {
            "open": sum(1 for t in tasks if not t["done"]),
            "done": sum(1 for t in tasks if t["done"]),
            "total": len(tasks),
        },
        "line": (open_lines[0] if open_lines else 1),
        "targets": [{"kind": "file", "value": str(path), "line": str(open_lines[0] if open_lines else 1)}],
    }


def _project_paths(shared_dir: Path) -> list[Path]:
    proj_dir = shared_dir / "PROJECTS"
    if not proj_dir.is_dir():
        return []
    paths: list[Path] = []
    for p in sorted(proj_dir.iterdir(), key=lambda x: x.name.lower()):
        if p.name.startswith("."):
            continue
        if p.is_file() and p.suffix.lower() in (".md", ".markdown"):
            low = p.name.lower()
            if any(part in low for part in _SKIP_NAME_PARTS):
                continue
            paths.append(p)
        elif p.is_dir():
            readme = p / "README.md"
            top_doc = proj_dir / f"{p.name}.md"
            if readme.is_file() and not top_doc.is_file():
                paths.append(readme)
    # AFAM live tracking docs in HOMEOFFICE/office.
    afam_dir = shared_dir / "HOMEOFFICE" / "office"
    if afam_dir.is_dir():
        for p in sorted(afam_dir.glob("AFAM-*.md")):
            paths.append(p)
    return paths


def recent_work_by_scope(overview: dict[str, Any] | None, shared_dir: Path) -> dict[str, list[dict[str, Any]]]:
    """Extract recent-work entries (yesterday + today) grouped by agency scope."""
    out: dict[str, list[dict[str, Any]]] = {"bteb": [], "aperto": [], "afam": [], "other": []}
    recent = overview or {}
    by_cat = recent.get("by_category") or {}
    for cat, entries in by_cat.items():
        scope = CATEGORY_SCOPE.get(cat, "other")
        for ent in entries or []:
            out.setdefault(scope, []).append({
                "_row_kind": "recent",
                "scope": scope,
                "badge": "RECIENTE",
                "title": str(ent.get("headline") or ""),
                "headline": str(ent.get("headline") or ""),
                "highlights": list(ent.get("highlights") or []),
                "source": str(ent.get("source") or ""),
                "when": str(ent.get("when") or ""),
                "area": cat,
                "targets": (
                    [{"kind": "file", "value": str((shared_dir / str(ent.get("source"))).resolve())}]
                    if str(ent.get("source") or "").endswith(".md")
                    else []
                ),
            })
    return out


def list_projects(shared_dir: Path, scope: str = "") -> list[dict[str, Any]]:
    """All parsed project cards, optionally filtered by agency scope."""
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for path in _project_paths(shared_dir):
        card = parse_project_file(path, shared_dir)
        if not card:
            continue
        if card["path"] in seen:
            continue
        seen.add(card["path"])
        if scope and card["scope"] != scope:
            continue
        cards.append(card)
    # Order: newest activity first, then open work.
    cards.sort(key=lambda c: (str(c.get("updated") or ""), c.get("progress", {}).get("open", 0)), reverse=True)
    return cards
