"""Interactive keyboard-driven terminal cockpit (`ho tui`) using pure stdlib curses.

Design goals:
- Zero external dependencies (works identically on NixOS Pi, macOS, CachyOS).
- Ghostty / TUIOS / SSH safe: never enables mouse reporting (zero sleep-leak risk),
  handles terminal resize cleanly, degrades to stacked layout on narrow panes (<95 cols).
- Self-teaching: always shows context-aware keybindings at the bottom + `?` help modal.
- OSC 52 clipboard copy (`c` / `o`) works transparently over SSH to Mac Ghostty.
- Search (`/`), sort (`t`), show-dismissed (`v`), undo (`U`).
- Non-blocking live update (`u`): collection + triage run in a worker thread with a
  spinner and Esc-to-cancel, so the cockpit never freezes.
- Session state (tab, filter, sort, search, selection) persists per machine.
"""

from __future__ import annotations

import base64
import curses
import json
import locale
import os
import queue
import re
import shutil
import socket
import subprocess
import sys
import textwrap
import threading
from datetime import date
from pathlib import Path
from typing import Any

from . import mail as mailmod
from . import office_db as odb
from . import panes
from . import projects as projmod
from . import tasks_md as brainmod
from . import today as todaymod
from .ai import check_muscle, triage_item
from .chat import ask as chat_ask, history as chat_history
from .contacts import load_summary as load_contacts_summary, render_status as render_contacts_status
from .db import Database, utc_now
from .desks.academic import collect_academic_desk
from .desks.agency import collect_agency_desk
from .desks.briefing import _days_until, _read_agency_todo_highlights, _read_open_brain_tasks, generate_briefing
from .dev import collect_dev_status, write_repo_snapshot
from .doc import rag_cfg, search_documents
from .doctor import run_doctor
from .newsletter import build_newsletter
from .spine import mirror_errors

# BTEB y Aperto son pestañas distintas, no una bandeja compartida: la pared de
# fuego del charter también se aplica a lo que ves.
TABS = ("today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain")
TAB_LABELS = {
    "today": "1:Hoy",
    "mail": "2:Correo",
    "academic": "3:AFAM",
    "bteb": "4:BTEB",
    "aperto": "5:Aperto",
    "tasks": "6:Tareas",
    "spine": "7:Espina",
    "dev": "8:Dev/Salud",
    "brain": "9:Brain",
}
TAB_SHORT_LABELS = {
    "today": "1:Hoy",
    "mail": "2:Correo",
    "academic": "3:AFAM",
    "bteb": "4:BTEB",
    "aperto": "5:Aperto",
    "tasks": "6:Tareas",
    "spine": "7:Espina",
    "dev": "8:Dev",
    "brain": "9:Brain",
}
PROJECT_TABS = ("bteb", "aperto")
DESK_TABS = ("mail", "academic", "bteb", "aperto")
# Bandeja del CRM: comparten las teclas de revisión (★ aprobar aplicar descartar)
AGENCY_TABS = ("bteb", "aperto")
DEV_FILTERS = ("all", "server", "repo", "news")
DEV_FILTER_LABELS = {
    "all": "Todo",
    "server": "Servidores",
    "repo": "Repos",
    "news": "Noticias",
}
BRAIN_FILTERS = ("all", "stale")
BRAIN_FILTER_LABELS = {"all": "Todo abierto", "stale": ">14 días"}
SPINE_FILTERS = ("active", "task", "lead", "title", "document")
SPINE_FILTER_LABELS = {
    "active": "Cola activa",
    "task": "Tareas",
    "lead": "Oportunidades",
    "title": "Títulos AFAM",
    "document": "Documentos",
}
SCOPE_LABELS = {None: "Todos", "": "Todos", "bteb": "BTEB", "aperto": "Aperto"}
FILTERS = ("top", "all", "starred")
FILTER_LABELS = {"top": "Top", "all": "Todos", "starred": "Marcados"}
SORTS = ("smart", "deadline", "newest", "score")
SORT_LABELS = {"smart": "Relevancia", "deadline": "Plazo", "newest": "Recientes", "score": "Puntuación"}
PRIO_RANK = {"urgent": 3, "high": 2, "normal": 1, "low": 0}


def _curs_set(visibility: int) -> None:
    """curses.curs_set raises on terminals without a cursor; never let that crash the UI."""
    try:
        curses.curs_set(visibility)
    except (curses.error, AttributeError):
        pass


def _osc52_copy(text: str) -> None:
    """Copy text to local clipboard over SSH via OSC 52 (Ghostty/TUIOS/tmux safe)."""
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    seq = f"\033]52;c;{b64}\a"
    if os.environ.get("TMUX"):
        seq = f"\033Ptmux;\033{seq}\033\\"
    try:
        with open("/dev/tty", "w", encoding="ascii", errors="ignore") as tty:
            tty.write(seq)
            tty.flush()
    except OSError:
        sys.stdout.write(seq)
        sys.stdout.flush()


def _try_open_url(url: str) -> str:
    """Copy URL via OSC 52 (works over SSH) and also open locally if on macOS."""
    _osc52_copy(url)
    if sys.platform == "darwin" and not os.environ.get("SSH_CONNECTION"):
        try:
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return "Opened in browser + copied URL"
        except OSError:
            pass
    return "URL copied to clipboard (Cmd+V in browser)"


# --------------------------------------------------------------- work targets
# A task/item in the cockpit is only useful if you can act on it from here.
# These helpers answer one question: what is the *thing* behind this row?
URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+[^\s.,;:)>\]\"'`]")
PATH_RE = re.compile(
    r"(?:~|/)[^\s)>\]\"'`]*\.(?:md|txt|json|ya?ml|pdf|gpx|py|sh|toml)(?![\w.])"
    r"|(?:SHARED|INBOX|HOMEOFFICE|NOTES|PROJECTS|ARCHIVE|ANTIGRAVITY|configs|pi)/[^\s)>\]\"'`]+"
)
STOP_WORDS = {
    "nachricht", "prüfen", "versenden", "vorbereiten", "senden", "sammeln", "starten",
    "eintragen", "abschließen", "pruefen", "the", "and", "for", "with", "from", "task",
    "dossier", "bando", "2026", "2027", "2028",
}


def _brain_dirs(cfg: dict[str, Any]) -> list[Path]:
    """`SHARED/` plus the brain root, most specific first."""
    shared_raw = str(cfg.get("brain_shared_dir") or "").strip()
    if not shared_raw:
        return []
    shared = Path(shared_raw).expanduser()
    dirs = [shared]
    if shared.name == "SHARED" and shared.parent.is_dir():
        dirs.append(shared.parent)
    return [d for d in dirs if d.is_dir()]


def _resolve_path(cfg: dict[str, Any], raw: str) -> Path | None:
    """Resolve a path written by any agent, never yielding `SHARED/SHARED/...`.

    The classic bug: a note says `SHARED/INBOX/x.md` while the cwd already ends
    in `SHARED`, so `open SHARED/INBOX/x.md` fails from a shell. We try the raw
    path, every brain root, and the brain root for `SHARED/`-prefixed paths,
    and return only paths that actually exist.
    """
    text = raw.strip().strip("\"'`").rstrip(".,;:)")
    # Quotes and trailing punctuation can be nested (`'/brain/x.md'.`), so peel
    # until stable instead of a single pass.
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
                continue  # would build SHARED/SHARED/...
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


def _task_keywords(task: dict[str, Any]) -> set[str]:
    """Distinctive words of a task title, date/prefix noise stripped."""
    title = re.sub(r"\[[^\]]*\]|\b\d{4}-\d{2}-\d{2}\b|#\d+", " ", task.get("title") or "")
    return {
        t.lower()
        for t in re.findall(r"[A-Za-zÀ-ÿ0-9]{4,}", title)
        if t.lower() not in STOP_WORDS and not t.isdigit()
    }


def _task_targets(cfg: dict[str, Any], task: dict[str, Any]) -> list[tuple[str, str]]:
    """Where this task actually lives: explicit notes first, then derived.

    Order matters — an explicit pointer in `notes` always wins, because that is
    the one a human or the office agent deliberately attached.
    """
    notes = task.get("notes") or ""
    found: list[tuple[str, str]] = []
    for url in URL_RE.findall(notes):
        found.append(("url", url))
    for raw in PATH_RE.findall(notes):
        resolved = _resolve_path(cfg, raw)
        if resolved and all(str(resolved) != v for _, v in found):
            found.append(("file", str(resolved)))
    if found:
        return found
    return _derived_targets(cfg, task)


def _derived_targets(cfg: dict[str, Any], task: dict[str, Any]) -> list[tuple[str, str]]:
    """Guess the target from the brain: INBOX handoff -> briefing URL -> office TODO.

    Deterministic token overlap, no LLM: the handoff that created the task shares
    distinctive words with its title (`Anna`, `Beispiel`, `AFAM034`, ...).
    """
    dirs = _brain_dirs(cfg)
    tokens = _task_keywords(task)
    if not dirs or len(tokens) < 2:
        return []
    shared = dirs[0]

    def score_file(path: Path, name_weight: int) -> tuple[int, float] | None:
        try:
            body = path.read_text(encoding="utf-8", errors="ignore").lower()
        except OSError:
            return None
        body_hits = sum(1 for t in tokens if t in body)
        name_hits = sum(1 for t in tokens if t in path.name.lower())
        # Two generic words in a body are cheap (`ziel`, `datei` appear in almost
        # every note); demand a filename match or a third corroborating word.
        if body_hits < 2 or (name_hits < 1 and body_hits < 3):
            return None
        return (body_hits + name_weight * name_hits, path.stat().st_mtime)

    inbox = shared / "INBOX"
    best: tuple[tuple[int, float], Path] | None = None
    if inbox.is_dir():
        for cand in sorted(inbox.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:60]:
            sc = score_file(cand, name_weight=3)
            if sc and (best is None or sc > best[0]):
                best = (sc, cand)
    if best:
        return [("file", str(best[1].resolve()))]

    # No handoff: borrow the live radar URL, matched on the same keywords.
    for name in ("BRIEFING.md", "RADAR_ACADEMIC.md", "LEADS_AGENCY.md"):
        doc = shared / "HOMEOFFICE" / name
        try:
            text = doc.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        best_line: tuple[int, str] | None = None
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            urls = URL_RE.findall(line)
            if not urls:
                continue
            # Briefings are 3-line blocks (title / URL / summary bullets), so a
            # URL line only makes sense together with the lines below it — but
            # never with the *next* entry, which is why the window stops at the
            # next URL-bearing line.
            block = [line]
            for nxt in lines[idx + 1 : idx + 4]:
                if URL_RE.search(nxt):
                    break
                block.append(nxt)
            window = " ".join(block).lower()
            hits = sum(1 for t in tokens if t in window)
            # A code-like token (`afam034`, `codi02`) is distinctive on its own;
            # plain words need corroboration because every bando shares them.
            code_hit = any(
                t in window for t in tokens if any(c.isdigit() for c in t) and any(c.isalpha() for c in t)
            )
            if (hits >= 2 or (hits >= 1 and code_hit)) and (best_line is None or hits > best_line[0]):
                best_line = (hits, urls[0])
        if best_line:
            return [("url", best_line[1])]

    office = shared / "HOMEOFFICE" / "office"
    if office.is_dir():
        best_todo: tuple[tuple[int, float], Path] | None = None
        for cand in sorted(office.glob("TODO-*.md"), key=lambda p: p.stat().st_mtime, reverse=True)[:5]:
            sc = score_file(cand, name_weight=0)
            if sc and (best_todo is None or sc > best_todo[0]):
                best_todo = (sc, cand)
        if best_todo:
            return [("file", str(best_todo[1].resolve()))]
    return []


def _agent_work_dir(cfg: dict[str, Any]) -> Path:
    """Where the in-TUI assistant runs: the brain, unless configured otherwise."""
    raw = str(cfg.get("agent", {}).get("work_dir") or "").strip()
    if raw and raw not in ("brain_shared", "brain", "auto"):
        cand = Path(raw).expanduser()
        if cand.is_dir():
            return cand
    dirs = _brain_dirs(cfg)
    if dirs:
        return dirs[0]
    return Path.cwd()


_AGENT_STATE = ("homeoffice", "agent")

OFFICE_AGENTS_MD = """# Asistente de oficina — HomeOffice cockpit

Contexto: cockpit de Alex (`ho tui`) sobre el HomeOffice del Pi (SQLite canónica).
Fuentes: `ho today`, `ho task list`, `ho brief`, `SHARED/HOMEOFFICE/`, `ho doctor`.

## Cómo trabajar aquí
- **Espera mis instrucciones**; no empieces por tu cuenta ni escribas un plan largo.
- Cuando te pida algo, responde en dos líneas qué entiendes y qué vas a tocar.
- Solo lectura por defecto: no envíes correos, no publiques, no modifiques tareas ni
  archivos sin mi go explícito.
- Reglas del brain: append-only, firma fecha + hostname + agente.
"""


def _agent_state_root() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base).joinpath(*_AGENT_STATE)


def _slug(text: str) -> str:
    out = "".join(c.lower() if c.isalnum() else "-" for c in text)
    while "--" in out:
        out = out.replace("--", "-")
    return out.strip("-")[:48] or "row"


def _write_context_dir(slug: str, text: str) -> Path:
    """One directory per topic; pi reads `AGENTS.md` from its cwd (no argv prompt)."""
    d = _agent_state_root() / slug
    d.mkdir(parents=True, exist_ok=True)
    (d / "AGENTS.md").write_text(text, encoding="utf-8")
    return d


def _write_office_context() -> Path:
    return _write_context_dir("office", OFFICE_AGENTS_MD)


def _write_agent_context(
    cfg: dict[str, Any], tab: str, item: dict[str, Any], targets: list[tuple[str, str]]
) -> Path:
    ident = item.get("uid") or item.get("id") or "row"
    return _write_context_dir(_slug(f"{tab}-{ident}"), build_work_prompt(cfg, tab, item, targets))


def build_work_prompt(
    cfg: dict[str, Any], tab: str, item: dict[str, Any], targets: list[tuple[str, str]]
) -> str:
    """The seed prompt for `pi` when you press `p` on a row.

    Kept pure and separate from the subprocess call: the cockpit's promise is
    that the assistant already knows the row, its deadline, its target and the
    guardrails (never send/publish without the human's go).
    """
    shared = str(cfg.get("brain_shared_dir") or "").strip()
    target_lines = [f"- {kind}: {value}" for kind, value in targets] or ["- (no target attached yet)"]

    if tab == "tasks":
        wait_info = f" (WAITING on {item.get('waiting_on') or 'reply'})" if item.get("status") == "waiting" else ""
        scope = (
            f"Office task T#{item['id']} [{item.get('project') or 'General'}]{wait_info} "
            f"due {item.get('due_date') or 'unspecified'}:\n{item['title']}"
        )
        if (item.get("notes") or "").strip():
            scope += f"\nNotes: {item['notes'].strip()}"
    elif tab == "today":
        flags = [f for f, v in (("MUST", item.get("must")), ("QUICK WIN", item.get("quick")), ("APROBACIÓN", item.get("approval"))) if v]
        flag_s = f" ({', '.join(flags)})" if flags else ""
        scope = (
            f"Today item [{item.get('project') or 'General'}]{flag_s} "
            f"due {item.get('due') or '—'} ({'done' if item.get('done') else 'open'}):\n"
            f"{item.get('title') or ''}"
        )
        if (item.get("who_waits") or "").strip():
            scope += f"\nDetail: {item['who_waits'].strip()}"
    elif tab == "brain":
        age = item.get("section_age")
        age_s = f"{age}d" if age is not None else "?"
        scope = (
            f"Brain TASKS.md line {item.get('line') or '?'} [{item.get('project') or 'General'}] "
            f"(age {age_s}, section: {item.get('section') or '—'}):\n"
            f"{item.get('plain') or item.get('text') or ''}"
        )
        if item.get("annotations"):
            scope += "\nAnnotations:\n" + "\n".join(f"- {a}" for a in list(item["annotations"])[-5:])
    elif tab == "spine":
        scope = (
            f"Office spine entity {item.get('uid')} [{item.get('project')}] "
            f"(kind={item.get('kind')}, status={item.get('status')}, due={item.get('due_date') or '—'}):\n"
            f"{item.get('title')}"
        )
        if (item.get("notes") or "").strip():
            scope += f"\nNotes: {item['notes'].strip()}"
    elif tab == "dev":
        scope = (
            f"Software Dev / Server Fleet item [{item.get('badge')}] ({item.get('section')}, "
            f"project={item.get('project') or 'Dev'}):\n{item.get('title')}\n"
            f"Summary: {item.get('summary') or '—'}"
        )
        if item.get("details"):
            scope += "\nDetails:\n" + "\n".join(f"- {d}" for d in list(item["details"])[:6])
    else:
        scope = (
            f"Desk item #{item.get('id', '?')} ({item.get('desk', tab)}, state {item.get('user_state', 'new')}, "
            f"score {item.get('ai_score') or '—'}):\n{item.get('title') or ''}\n"
            f"Institution: {item.get('institution') or '—'} · Location: {item.get('location') or '—'} · "
            f"Deadline: {item.get('ai_deadline') or item.get('deadline_at') or '—'}"
        )
        if item.get("ai_next_action"):
            scope += f"\nSuggested next action: {item['ai_next_action']}"

    return (
        "# Contexto de trabajo — HomeOffice cockpit\n\n"
        f"{scope}\n\n"
        "Destino:\n" + "\n".join(target_lines) + "\n\n"
        "## Cómo trabajar aquí\n"
        f"- Brain root: {shared or '(unknown)'}; trabaja desde este directorio.\n"
        "- Tengo el tema en contexto: **espera mis instrucciones** y no empieces por tu cuenta.\n"
        "- Cuando te pida algo, lee primero el destino y confirma en dos líneas qué entiendes.\n"
        "- Reglas del brain: append-only, firma con fecha + hostname + agente.\n"
        "- Never send, publish, pay or commit a date/fee; prepare and ask me for the go.\n"
        "- Al terminar, dime exactamente qué cambió y qué queda abierto."
    )


def _item_targets(item: dict[str, Any]) -> list[tuple[str, str]]:
    url = (item.get("url") or "").strip()
    return [("url", url)] if url else []


def _pane_where() -> str:
    """Human name of the place a viewer/agent pane opens (see panes.default_mode)."""
    return {
        "float": "una ventana flotante sobre la lista",
        "split": "el panel derecho",
        "window": "una ventana aparte",
    }.get(panes.default_mode(), "una ventana flotante sobre la lista")


def _editor_command(cfg: dict[str, Any] | None = None) -> list[str]:
    """Configured editor, else $VISUAL/$EDITOR, else a terminal editor that exists."""
    configured = str(((cfg or {}).get("agent") or {}).get("editor") or "").strip()
    if configured:
        return shlex_split(configured)
    for var in ("VISUAL", "EDITOR"):
        val = (os.environ.get(var) or "").strip()
        if val:
            return shlex_split(val)
    for name in ("nvim", "vim", "nano", "vi"):
        if shutil.which(name):
            return [name]
    return ["vi"]


def shlex_split(text: str) -> list[str]:
    import shlex

    return shlex.split(text) or [text]


def _system_open(path: Path) -> bool:
    """Open with the desktop handler (macOS/Linux) — only for non-terminal files."""
    if sys.platform == "darwin":
        cmd = ["open", str(path)]
    elif shutil.which("xdg-open"):
        cmd = ["xdg-open", str(path)]
    else:
        return False
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except OSError:
        return False


def _safe_add(win: Any, y: int, x: int, text: str, attr: int = 0) -> None:
    max_y, max_x = win.getmaxyx()
    if y < 0 or y >= max_y or x >= max_x:
        return
    avail = max_x - x - 1
    if avail <= 0:
        return
    clipped = text.replace("\n", " ").replace("\r", " ")[:avail]
    try:
        win.addstr(y, x, clipped, attr)
    except curses.error:
        pass


def _is_top_item(it: dict[str, Any]) -> bool:
    if it.get("ai_status") == "done" and it.get("ai_score") is not None:
        return int(it["ai_score"]) >= 60
    return it.get("rule_priority") in ("urgent", "high")


def _score_str(it: dict[str, Any]) -> str:
    if it.get("ai_score") is not None:
        return f"{int(it['ai_score']):3d}"
    return (it.get("rule_priority") or "norm")[:3].upper()


def _state_icon(state: str) -> str:
    return {"starred": "★", "approved": "✓", "applied": "✉", "dismissed": "✕"}.get(state, "·")


def _attr(pair: int, *, bold: bool = False, dim: bool = False) -> int:
    """Color pair + estilo; nunca revienta si el par no existe."""
    try:
        value = curses.color_pair(pair)
    except curses.error:
        value = 0
    if bold:
        value |= curses.A_BOLD
    if dim:
        value |= curses.A_DIM
    return value


def _project_attr(project: str, *, bold: bool = True) -> int:
    """Insignia de proyecto: BTEB ámbar, Aperto lila, sin clasificar gris."""
    pair = {"bteb": 9, "aperto": 10, projmod.BOTH: 11}.get(project, 8)
    return _attr(pair, bold=bold)


def _project_tag(project: str, width: int = 0) -> str:
    if project == projmod.UNCLASSIFIED:
        return "—" if not width else "—"[:width]
    label = projmod.badge(project)
    if width and len(label) > width:
        label = label[:width]
    return label


def _deadline_short(it: dict[str, Any]) -> str:
    d = it.get("ai_deadline") or it.get("deadline_at") or ""
    if not d:
        return ""
    days = _days_until(d)
    if days is None:
        return d[:10]
    if days < 0:
        return "exp"
    return f"{days}d"


def _deadline_key(it: dict[str, Any]) -> tuple[int, int]:
    """Sort key: upcoming soonest first, then expired (least stale first), then undated."""
    d = it.get("ai_deadline") or it.get("deadline_at") or ""
    days = _days_until(d) if d else None
    if days is None:
        return (2, 0)
    if days < 0:
        return (1, -days)
    return (0, days)


def _matches_query(it: dict[str, Any], query: str) -> bool:
    """Case-insensitive substring match across the fields a reviewer actually reads."""
    if not query:
        return True
    q = query.casefold()
    fields = (
        "title", "ai_summary", "ai_next_action", "institution", "location",
        "source", "project", "waiting_on", "notes", "kind", "status", "uid",
        "summary", "badge", "section", "key",
    )
    return any(q in str(it.get(f) or "").casefold() for f in fields)


def _sort_items(items: list[dict[str, Any]], mode: str) -> list[dict[str, Any]]:
    out = list(items)
    if mode == "deadline":
        out.sort(key=lambda it: (_deadline_key(it), -int(it.get("ai_score") or 0)))
    elif mode == "newest":
        out.sort(key=lambda it: (str(it.get("published_at") or ""), it["id"]), reverse=True)
    elif mode == "score":
        out.sort(
            key=lambda it: (
                it.get("ai_score") if it.get("ai_score") is not None else -1,
                PRIO_RANK.get(str(it.get("rule_priority") or ""), 0),
                it["id"],
            ),
            reverse=True,
        )
    return out


def _sort_tasks(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = list(tasks)
    out.sort(
        key=lambda t: (
            t.get("due_date") or "9999-12-31",
            PRIO_RANK.get(str(t.get("priority") or ""), 0) * -1,
            -int(t["id"]),
        )
    )
    return out


def _author() -> str:
    """Quién anota: `usuario@máquina`, para que una nota diga siempre de dónde viene."""
    import getpass

    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "homeoffice"
    host = (socket.gethostname() or "").split(".")[0]
    return f"{user}@{host}" if host else user


def _state_path(db_path: str | Path) -> Path | None:
    """Per-machine UI state (never inside the DB dir: the Pi's DB is shared by many clients)."""
    if os.environ.get("HOMEOFFICE_TUI_NO_STATE"):
        return None
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    host = (socket.gethostname() or "host").split(".")[0]
    return Path(base) / "homeoffice" / f"tui-{host}.json"


def _live_update_worker(
    cfg: dict[str, Any],
    db_path: str,
    events: "queue.Queue[tuple[str, Any]]",
    cancel: threading.Event,
    triage_batch: int,
) -> None:
    """Collect + triage in a worker thread (own SQLite connection; WAL keeps readers safe)."""
    db = Database(db_path)
    try:
        started = utc_now()
        events.put(("status", "Collecting academic sources…"))
        acad = collect_academic_desk(cfg, db)
        if cancel.is_set():
            events.put(("cancelled", {"added": acad.get("added", 0), "triaged": 0, "errors": 0}))
            return
        events.put(("status", f"Academic +{acad.get('added', 0)} new · collecting agency sources…"))
        agency = collect_agency_desk(cfg, db)
        added = acad.get("added", 0) + agency.get("added", 0)
        events.put(("status", "Collecting agency sources… · refreshing mail…"))
        mail_res = {}
        try:
            from . import mail as mailmod
            mcfg = cfg.get("mail") or {}
            mail_res = mailmod.refresh(
                cfg, db, days=int(mcfg.get("days") or 14),
                cap=int(mcfg.get("cap") or 600),
            )
            added += int(mail_res.get("new") or 0)
        except Exception as exc:  # noqa: BLE001 — mail must not abort the desks update
            mail_res = {"error": f"{type(exc).__name__}: {exc}"}
        db.log_run("collect", started, "none",
                   {"academic": acad, "agency": agency, "mail": mail_res, "total_added": added})
        if cancel.is_set():
            events.put(("cancelled", {"added": added, "triaged": 0, "errors": 0}))
            return

        muscle = check_muscle(cfg)
        triaged = 0
        errors = 0
        if muscle.get("muscle_online"):
            pending = db.fetch_pending_ai(limit=max(1, triage_batch))
            label = ",".join(muscle.get("preferred_chat") or muscle.get("active_chat") or [])
            for idx, it in enumerate(pending, start=1):
                if cancel.is_set():
                    events.put(("cancelled", {"added": added, "triaged": triaged, "errors": errors}))
                    return
                events.put(("progress", (idx, len(pending), label, added, triaged)))
                try:
                    db.save_ai_result(it["id"], triage_item(cfg, it))
                    triaged += 1
                except Exception as exc:  # one bad item must not abort the batch
                    db.mark_ai_error(it["id"], str(exc))
                    errors += 1
        else:
            events.put(("status", "AI muscle asleep · queued items stay pending. Writing briefings…"))

        generate_briefing(cfg, db, muscle)
        events.put(("done", {"added": added, "triaged": triaged, "errors": errors,
                             "mail_error": (mail_res or {}).get("error", ""),
                             "online": bool(muscle.get("muscle_online"))}))
    except Exception as exc:  # network / parse blowups surface in the status line, not as a crash
        events.put(("error", f"{type(exc).__name__}: {exc}"))
    finally:
        db.close()


class HomeOfficeTUI:
    def __init__(self, cfg: dict[str, Any], db: Database) -> None:
        self.cfg = cfg
        self.db = db
        self.tab_idx = 0
        self.filter_idx = 0
        self.spine_filter_idx = 0
        self.dev_filter_idx = 0
        self.brain_filter_idx = 0
        self.sort_idx = 0
        self.show_dismissed = False
        self.show_waiting = False
        self.query = ""
        self.selected = {t: 0 for t in TABS}
        self.selected_ids: dict[str, int | None] = {t: None for t in TABS}
        self.scroll = {t: 0 for t in TABS}
        self.preview_scroll = 0
        self.preview_scrolls: dict[str, int] = {}
        self.undo_stack: list[tuple[str, int, Any]] = []
        self.status_msg = "¡Bienvenido! ↑/↓ navegar · Tab/1-9 vistas · M:funciones · P:proyecto · ? ayuda"
        self.show_help = False
        self.modal_title = ""
        self.modal_lines: list[tuple[str, int]] = []
        self.modal_scroll = 0
        self.modal_urls: list[str] = []
        self.modal_copy_text = ""
        self.modal_kind = ""
        self.modal_actions: list[dict[str, Any]] = []
        self.modal_idx = 0
        self._stdscr: Any = None
        self.muscle: dict[str, Any] = {"muscle_online": False, "probing": True}
        self.counts: dict[str, Any] = {}
        self.item_projects: dict[int, str] = {}
        self.task_targets_cache: dict[int, list[tuple[str, str]]] = {}
        self.pending_proposals_count = 0
        self.agency_offsplit = 0
        self.project_scope: str | None = None
        self.items_by_desk: dict[str, list[dict[str, Any]]] = {
            "mail": [], "academic": [], "bteb": [], "aperto": [],
        }
        self.today_page: dict[str, Any] = {}
        self.today_entries: list[dict[str, Any]] = []
        self.tasks: list[dict[str, Any]] = []
        self.parked_waiting_count = 0
        self.brain_page: dict[str, Any] = {}
        self.brain_entries: list[dict[str, Any]] = []
        self.spine_entities: list[dict[str, Any]] = []
        self.spine_projects: dict[str, dict[str, Any]] = {}
        self.dev_report: dict[str, Any] = {}
        self.dev_entries: list[dict[str, Any]] = []
        self.anna_todos: list[str] = []
        self.brain_tasks: list[str] = []
        self.state_path = _state_path(cfg.get("db_path") or "")
        self._load_state()
        self.refresh_data(check_gw=False)
        threading.Thread(target=self._probe_muscle_bg, name="ho-muscle-probe", daemon=True).start()

    @property
    def tab(self) -> str:
        return TABS[self.tab_idx]

    @property
    def filt(self) -> str:
        return FILTERS[self.filter_idx]

    @property
    def sort_mode(self) -> str:
        return SORTS[self.sort_idx]

    @property
    def spine_filt(self) -> str:
        return SPINE_FILTERS[self.spine_filter_idx % len(SPINE_FILTERS)]

    @property
    def brain_filt(self) -> str:
        return BRAIN_FILTERS[self.brain_filter_idx % len(BRAIN_FILTERS)]

    @property
    def dev_filt(self) -> str:
        return DEV_FILTERS[self.dev_filter_idx % len(DEV_FILTERS)]

    # ------------------------------------------------------------------ state
    def _load_state(self) -> None:
        if not self.state_path:
            return
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        tab = data.get("tab")
        if tab in TABS:
            self.tab_idx = TABS.index(tab)
        filt = data.get("filter")
        if filt in FILTERS:
            self.filter_idx = FILTERS.index(filt)
        sort_mode = data.get("sort")
        if sort_mode in SORTS:
            self.sort_idx = SORTS.index(sort_mode)
        self.show_dismissed = bool(data.get("show_dismissed"))
        self.show_waiting = bool(data.get("show_waiting"))
        scope = data.get("project_scope")
        self.project_scope = scope if scope in projmod.PROJECT_KEYS else None
        query = data.get("query")
        if isinstance(query, str):
            self.query = query[:60]
        sel = data.get("selected_ids")
        if isinstance(sel, dict):
            for desk in TABS:
                value = sel.get(desk)
                if isinstance(value, int):
                    self.selected_ids[desk] = value

    def _persist_state(self) -> None:
        if not self.state_path:
            return
        payload = {
            "tab": self.tab,
            "filter": self.filt,
            "sort": self.sort_mode,
            "show_dismissed": self.show_dismissed,
            "show_waiting": self.show_waiting,
            "project_scope": self.project_scope or "",
            "query": self.query,
            "selected_ids": {k: v for k, v in self.selected_ids.items() if v is not None},
        }
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    @staticmethod
    def _row_key(item: dict[str, Any]) -> Any:
        """Identidad de una fila: `id` en las bandejas/tareas, `line` en TASKS.md."""
        return item.get("id", item.get("line"))

    def _restore_selection(self, desk: str, lst: list[dict[str, Any]]) -> None:
        if not lst:
            self.selected[desk] = 0
            return
        target = self.selected_ids.get(desk)
        idx = 0
        if target is not None:
            for i, it in enumerate(lst):
                if self._row_key(it) == target:
                    idx = i
                    break
        self.selected[desk] = max(0, min(idx, len(lst) - 1))

    def _probe_muscle_bg(self) -> None:
        try:
            self.muscle = check_muscle(self.cfg)
        except Exception:  # noqa: BLE001
            self.muscle = {"muscle_online": False}

    def _count_pending_proposals(self) -> int:
        p = self._office_db_file()
        if not p.is_file():
            return 0
        try:
            conn = odb.connect(str(p))
            try:
                row = conn.execute("SELECT COUNT(*) FROM proposals WHERE verdict = 'pending'").fetchone()
                return int(row[0]) if row else 0
            finally:
                conn.close()
        except Exception:  # noqa: BLE001
            return 0

    def _targets_for_task(self, task: dict[str, Any]) -> list[tuple[str, str]]:
        tid = task.get("id")
        if isinstance(tid, int) and tid in self.task_targets_cache:
            return self.task_targets_cache[tid]
        res = _task_targets(self.cfg, task) or []
        if isinstance(tid, int):
            self.task_targets_cache[tid] = res
        return res

    def refresh_data(self, check_gw: bool = False, *, force_dev: bool = False) -> None:
        if check_gw:
            self.muscle = check_muscle(self.cfg)
        self.counts = self.db.summary_counts()
        self.item_projects = {}
        self.task_targets_cache = {}
        for desk in DESK_TABS:
            source_desk = "agency" if desk in PROJECT_TABS else desk
            raw = self.db.list_items(desk=source_desk, include_dismissed=self.show_dismissed, limit=400)
            if desk in PROJECT_TABS:
                self.agency_offsplit = sum(
                    1 for x in raw if self.item_project(x) == projmod.NONE_OF
                )
                raw = [x for x in raw if self.item_in_project(x, desk)]
            elif desk == "mail" and self.project_scope:
                raw = [x for x in raw if self.scope_allows(x.get("location") or x.get("title"))]
            if self.filt == "top":
                filtered = [x for x in raw if _is_top_item(x) or x["user_state"] in ("starred", "approved", "applied")]
            elif self.filt == "starred":
                filtered = [x for x in raw if x["user_state"] in ("starred", "approved", "applied")]
            else:
                filtered = raw
            if self.query:
                filtered = [x for x in filtered if _matches_query(x, self.query)]
            filtered = _sort_items(filtered, self.sort_mode)
            if desk in PROJECT_TABS:
                # Lo clasificado primero; lo que aún no tiene proyecto, al final
                # (sigue visible: esconderlo sería peor que verlo marcado).
                filtered.sort(key=lambda it: 1 if self.item_project(it) == projmod.UNCLASSIFIED else 0)
            self.items_by_desk[desk] = filtered
            self._restore_selection(desk, filtered)
        today_iso = date.today().isoformat()
        all_waiting = self.db.list_waiting_tasks()
        due_waiting = self.db.list_waiting_tasks(due_on_or_before=today_iso)
        self.parked_waiting_count = max(0, len(all_waiting) - len(due_waiting))
        if self.show_waiting:
            tasks = self.db.list_tasks(status="active")
        else:
            tasks = self.db.list_tasks(status="open") + due_waiting
        if self.query:
            tasks = [t for t in tasks if _matches_query(t, self.query)]
        tasks = [t for t in tasks if self.scope_allows(t.get("project"))]
        self.tasks = _sort_tasks(tasks)
        self._restore_selection("tasks", self.tasks)
        self._load_today()
        self._load_brain_tasks()
        self._load_spine_entities()
        if force_dev or self.tab == "dev":
            self._load_dev_entries()
        self.pending_proposals_count = self._count_pending_proposals()
        self.anna_todos = _read_agency_todo_highlights(self.cfg.get("brain_shared_dir", ""), max_items=8)
        self.brain_tasks = _read_open_brain_tasks(self.cfg.get("brain_shared_dir", ""), max_items=8)

    def _load_today(self) -> None:
        """Read the office agent's TODO-<date>.md (read-mostly; never invented here)."""
        try:
            self.today_page = todaymod.load(self.cfg.get("brain_shared_dir", ""))
        except Exception:  # noqa: BLE001 — a broken page must not take the cockpit down
            self.today_page = {"day": date.today().isoformat(), "path": "", "items": [],
                               "waiting": [], "decisions": [], "verlauf": [], "open": 0}
        rows = list(self.today_page.get("items") or [])
        if self.filt == "top":
            rows = [r for r in rows if not r["done"]]
        elif self.filt == "starred":
            rows = [r for r in rows if r["must"] or r["approval"]]
        if self.query:
            rows = [r for r in rows if _matches_query(r, self.query) or
                    self.query.lower() in (r.get("project", "") + " " + r.get("title", "")).lower()]
        rows = [r for r in rows if self.scope_allows(r.get("project"))]
        self.today_entries = todaymod.ordered(rows)
        self._restore_selection("today", self.today_entries)

    def _load_brain_tasks(self) -> None:
        """TASKS.md del brain: lo que los agentes dejaron abierto, con su edad."""
        try:
            self.brain_page = brainmod.load(self.cfg.get("brain_shared_dir", ""))
        except Exception as exc:  # noqa: BLE001 — un markdown roto no tumba el cockpit
            self.brain_page = {"items": [], "sections": [], "error": f"{type(exc).__name__}: {exc}"}
        rows = brainmod.ordered(
            self.brain_page,
            stale_only=self.brain_filt == "stale",
            query=self.query,
        )
        if self.project_scope:
            rows = [r for r in rows if self.scope_allows(r.get("project") or r.get("section"))]
        self.brain_entries = rows
        self._restore_selection("brain", self.brain_entries)

    def _load_dev_entries(self) -> None:
        try:
            self.dev_report = collect_dev_status(self.cfg, self.db, muscle=self.muscle)
            rows = list(self.dev_report.get("entries") or [])
        except Exception:
            self.dev_report = {}
            rows = []
        df = self.dev_filt
        if df != "all":
            rows = [r for r in rows if r.get("section") == df]
        if self.query:
            rows = [r for r in rows if _matches_query(r, self.query)]
        self.dev_entries = rows
        self._restore_selection("dev", self.dev_entries)

    def _office_db_file(self) -> Path:
        explicit = (self.cfg.get("office") or {}).get("db_path")
        if explicit:
            return Path(str(explicit)).expanduser()
        return Path(self.db.office_db_path)

    def _load_spine_entities(self) -> None:
        p = self._office_db_file()
        if not p.is_file():
            self.spine_entities = []
            self.spine_projects = {}
            self.selected["spine"] = 0
            return
        try:
            conn = odb.connect(str(p))
            try:
                self.spine_projects = {
                    r["key"]: dict(r) for r in conn.execute("SELECT * FROM projects").fetchall()
                }
                sf = self.spine_filt
                if sf == "active":
                    sql = (
                        "SELECT * FROM entities "
                        "WHERE status NOT IN ('done','dropped','excluded','dismissed','applied') "
                        "ORDER BY (due_date IS NULL OR due_date = ''), due_date ASC, kind ASC, id DESC LIMIT 200"
                    )
                    rows = [dict(r) for r in conn.execute(sql).fetchall()]
                else:
                    sql = (
                        "SELECT * FROM entities WHERE kind = ? AND status NOT IN ('done','dropped','excluded','dismissed') "
                        "ORDER BY (due_date IS NULL OR due_date = ''), due_date ASC, COALESCE(score, -1) DESC, id DESC LIMIT 200"
                    )
                    rows = [dict(r) for r in conn.execute(sql, (sf,)).fetchall()]
            finally:
                conn.close()
        except Exception:
            rows = []
        if self.query:
            rows = [r for r in rows if _matches_query(r, self.query)]
        rows = [r for r in rows if self.scope_allows(r.get("project"))]
        self.spine_entities = rows
        self._restore_selection("spine", self.spine_entities)

    def item_project(self, item: dict[str, Any]) -> str:
        """Proyecto efectivo de un ítem, cacheado por id durante el refresco."""
        key = item.get("id")
        if isinstance(key, int):
            cached = self.item_projects.get(key)
            if cached is not None:
                return cached
        project = projmod.classify(self.cfg, item)
        if isinstance(key, int):
            self.item_projects[key] = project
        return project

    def item_in_project(self, item: dict[str, Any], tab: str) -> bool:
        project = self.item_project(item)
        if project == projmod.NONE_OF:
            # Prensa de sector: no es de BTEB ni de Aperto. Se queda fuera del
            # split y solo aparece con `v` (igual que los descartados).
            return self.show_dismissed
        if project == projmod.BOTH:
            return True
        if project == projmod.UNCLASSIFIED:
            # Sin clasificar no se esconde: sale en las dos pestañas, marcado.
            return True
        return project == tab

    def scope_allows(self, raw_project: Any) -> bool:
        """Foco global de proyecto (`P`): hoy, tareas y espina."""
        if not self.project_scope:
            return True
        return projmod.in_scope(projmod.normalize_name(raw_project), self.project_scope)

    def _cycle_project_scope(self) -> None:
        order: list[str | None] = [None, "bteb", "aperto"]
        idx = order.index(self.project_scope) if self.project_scope in order else 0
        self.project_scope = order[(idx + 1) % len(order)]
        self.refresh_data()
        self._persist_state()
        if self.project_scope is None:
            self.status_msg = "Foco de proyecto: todo (BTEB + Aperto) — P cambia."
        else:
            label = projmod.PROJECT_LABELS[self.project_scope]
            self.status_msg = (
                f"Foco de proyecto: {label} — Hoy, Tareas y Espina solo muestran {label} "
                "(las pestañas 4/5 siguen separadas). P cambia."
            )

    def current_list(self) -> list[dict[str, Any]]:
        if self.tab == "today":
            return self.today_entries
        if self.tab == "tasks":
            return self.tasks
        if self.tab == "spine":
            return self.spine_entities
        if self.tab == "dev":
            return self.dev_entries
        if self.tab == "brain":
            return self.brain_entries
        return self.items_by_desk[self.tab]

    def current_item(self) -> dict[str, Any] | None:
        lst = self.current_list()
        if not lst:
            return None
        idx = max(0, min(self.selected[self.tab], len(lst) - 1))
        return lst[idx]

    # ------------------------------------------------------------- navigation
    def _preview_key(self) -> str:
        it = self.current_item()
        return f"{self.tab}:{self._row_key(it)}" if it else f"{self.tab}:none"

    def _save_preview_scroll(self) -> None:
        self.preview_scrolls[self._preview_key()] = self.preview_scroll

    def _restore_preview_scroll(self) -> None:
        self.preview_scroll = self.preview_scrolls.get(self._preview_key(), 0)

    def switch_tab(self, idx: int) -> None:
        self._save_preview_scroll()
        self.tab_idx = idx % len(TABS)
        if self.tab == "dev" and not self.dev_report:
            self._load_dev_entries()
        self._restore_preview_scroll()

    def move_selection(self, delta: int) -> None:
        lst = self.current_list()
        if not lst:
            return
        self._save_preview_scroll()
        self.selected[self.tab] = max(0, min(len(lst) - 1, self.selected[self.tab] + delta))
        self.selected_ids[self.tab] = self._row_key(lst[self.selected[self.tab]])
        self._restore_preview_scroll()

    def undo_last(self) -> None:
        if not self.undo_stack:
            self.status_msg = "Nada que deshacer."
            return
        kind, oid, prev = self.undo_stack.pop()
        if kind == "item":
            if self.db.set_user_state(oid, str(prev)):
                self.status_msg = f"Deshecho: ítem #{oid} -> {prev}"
        elif kind == "task":
            if self.db.reopen_task(oid):
                self.status_msg = f"Deshecho: tarea T#{oid} reabierta"
        elif kind == "task_wait":
            if self.db.reopen_task(oid):
                self.db.update_task(oid, due_date=str(prev or ""))
                self.status_msg = f"Deshecho: tarea T#{oid} abierta de nuevo"
        elif kind == "brain":
            self.status_msg = (
                f"Marcada [x] en TASKS.md (línea {oid}). Para reabrirla, edita el fichero: "
                "el cockpit nunca reescribe texto de otros agentes."
            )
        elif kind == "task_unwait":
            who, until = prev if isinstance(prev, tuple) else ("", "")
            if self.db.wait_task(oid, waiting_on=who, until_date=until):
                self.status_msg = f"Deshecho: tarea T#{oid} de vuelta a En espera"
        self.refresh_data()

    def init_colors(self) -> None:
        curses.start_color()
        curses.use_default_colors()
        # Paleta "ember night" del terminal, en índices 256-color con caída limpia
        # a los 8 colores ANSI si el terminal es modesto (móvil, tmux viejo).
        def c(idx: int, fallback: int) -> int:
            try:
                return idx if curses.COLORS >= 256 else fallback
            except curses.error:
                return fallback

        pairs = {
            1: (c(80, curses.COLOR_CYAN), -1),      # acento / cabeceras
            2: (c(77, curses.COLOR_GREEN), -1),     # ok / en línea / acción
            3: (c(215, curses.COLOR_YELLOW), -1),   # aviso / plazo / estrella
            4: (c(203, curses.COLOR_RED), -1),      # urgente / error
            5: (c(183, curses.COLOR_MAGENTA), -1),  # proyecto Aperto / política
            6: (c(233, curses.COLOR_BLACK), c(80, curses.COLOR_CYAN)),   # fila seleccionada
            7: (c(253, curses.COLOR_WHITE), c(236, curses.COLOR_BLUE)),  # barras
            8: (c(245, curses.COLOR_WHITE), -1),                          # secundario
            9: (c(236, curses.COLOR_BLACK), c(215, curses.COLOR_YELLOW)),  # insignia BTEB
            10: (c(236, curses.COLOR_BLACK), c(183, curses.COLOR_MAGENTA)),  # insignia Aperto
            11: (c(236, curses.COLOR_BLACK), c(203, curses.COLOR_RED)),      # sin clasificar
            12: (c(236, curses.COLOR_BLACK), c(80, curses.COLOR_CYAN)),      # pestaña activa
        }
        for number, (fg, bg) in pairs.items():
            try:
                curses.init_pair(number, fg, bg)
            except curses.error:
                pass

    def prompt_input(self, stdscr: Any, prompt: str, default: str = "") -> str | None:
        max_y, max_x = stdscr.getmaxyx()
        _curs_set(1)
        buf = list(default)
        pos = len(buf)
        try:
            while True:
                stdscr.move(max_y - 1, 0)
                stdscr.clrtoeol()
                room = max_x - len(prompt) - 4
                start = max(0, pos - room) if room > 2 else 0
                text = f"{prompt}: {''.join(buf[start:])}"
                _safe_add(stdscr, max_y - 1, 0, text, curses.color_pair(7) | curses.A_BOLD)
                try:
                    stdscr.move(max_y - 1, min(max_x - 2, len(prompt) + 2 + (pos - start)))
                except curses.error:
                    pass
                stdscr.refresh()
                ch = stdscr.get_wch()
                if ch in ("\n", "\r", curses.KEY_ENTER):
                    return "".join(buf).strip()
                if ch == "\x1b":
                    return None
                if ch in (curses.KEY_BACKSPACE, "\x7f", "\b"):
                    if pos > 0:
                        del buf[pos - 1]
                        pos -= 1
                elif ch == curses.KEY_DC:
                    if pos < len(buf):
                        del buf[pos]
                elif ch in (curses.KEY_LEFT, "\x02"):
                    pos = max(0, pos - 1)
                elif ch in (curses.KEY_RIGHT, "\x06"):
                    pos = min(len(buf), pos + 1)
                elif ch in (curses.KEY_HOME, "\x01"):
                    pos = 0
                elif ch in (curses.KEY_END, "\x05"):
                    pos = len(buf)
                elif ch == "\x15":  # ctrl-u
                    del buf[:pos]
                    pos = 0
                elif ch == "\x0b":  # ctrl-k
                    del buf[pos:]
                elif isinstance(ch, str) and ch.isprintable():
                    buf.insert(pos, ch)
                    pos += 1
        finally:
            _curs_set(0)

    def _meta_label(self, width: int = 0) -> str:
        """Barra derecha de filtros/estado; compacta si falta espacio."""
        parts: list[str] = []
        if self.project_scope:
            parts.append(f"Proyecto:{projmod.PROJECT_LABELS[self.project_scope]}")
        if self.query:
            parts.append(f"/{self.query}")
        if self.tab == "tasks":
            if self.show_waiting:
                parts.append("incl.espera")
        elif self.tab == "today":
            open_n = self.today_page.get("open", 0)
            parts.append(f"{self.today_page.get('day', '?')} · {open_n} abiertas")
            parts.append(f"Filtro:{FILTER_LABELS[self.filt]}")
        elif self.tab == "mail":
            if self.show_dismissed:
                parts.append("incl.desc")
            parts.append(f"Filtro:{FILTER_LABELS[self.filt]}")
            parts.append(f"Orden:{SORT_LABELS[self.sort_mode]}")
        elif self.tab in PROJECT_TABS:
            if self.show_dismissed:
                parts.append("incl.desc")
            parts.append(f"Filtro:{FILTER_LABELS[self.filt]}")
            pend = sum(
                1 for it in self.items_by_desk[self.tab]
                if self.item_project(it) == projmod.UNCLASSIFIED
            )
            if pend:
                parts.append(f"⚠ {pend} sin proyecto")
            if self.agency_offsplit and not self.show_dismissed:
                parts.append(f"sector:{self.agency_offsplit} (v)")
        elif self.tab == "spine":
            parts.append(f"Vista:{SPINE_FILTER_LABELS[self.spine_filt]}")
        elif self.tab == "dev":
            parts.append(f"Vista:{DEV_FILTER_LABELS[self.dev_filt]}")
        elif self.tab == "brain":
            parts.append(f"Vista:{BRAIN_FILTER_LABELS[self.brain_filt]}")
            stale = int(self.brain_page.get("stale") or 0)
            if stale:
                parts.append(f"⚠ {stale} >14d")
        else:
            if self.show_dismissed:
                parts.append("incl.desc")
            parts.append(f"Filtro:{FILTER_LABELS[self.filt]}")
            parts.append(f"Orden:{SORT_LABELS[self.sort_mode]}")
        label = "[" + " · ".join(parts) + "]" if parts else ""
        if width and len(label) > width:
            short = {
                "Filtro:Top": "Top",
                "Filtro:Todos": "Todos",
                "Filtro:Marcados": "Marc",
                "Orden:Relevancia": "Ord:Rel",
                "Orden:Plazo": "Ord:Plazo",
                "Orden:Recientes": "Ord:Rec",
                "Orden:Puntuación": "Ord:Ptos",
                "Proyecto:BTEB": "P:BTEB",
                "Proyecto:Aperto": "P:Aperto",
            }
            parts = [short.get(p, p) for p in parts]
            label = "[" + " · ".join(parts) + "]" if parts else ""
        while width and len(label) > width and parts:
            parts.pop()
            label = "[" + " · ".join(parts) + "]" if parts else ""
        return label

    def draw(self, stdscr: Any) -> None:
        stdscr.erase()
        # A pane is opened on a worker thread; if it failed, say so here instead of
        # leaving the human staring at a cockpit that promised a window nobody opened.
        pane_error = panes.pop_error()
        if pane_error:
            self.status_msg = f"No se pudo abrir el panel: {pane_error[:90]}"
        max_y, max_x = stdscr.getmaxyx()
        if max_y < 12 or max_x < 50:
            _safe_add(stdscr, 0, 0, "Terminal too small (need >= 50x12). Press q to quit.", curses.A_BOLD)
            stdscr.refresh()
            return

        # 1. Barra superior
        bar_attr = _attr(7, bold=True)
        _safe_add(stdscr, 0, 0, " " * (max_x - 1), bar_attr)
        title = f" ▎HOMEOFFICE · {date.today().isoformat()} "
        _safe_add(stdscr, 0, 0, title, bar_attr)

        scope = self.project_scope
        if scope:
            chip = f" {projmod.PROJECT_LABELS[scope]} "
            right_scope = chip
            scope_attr = _project_attr(scope)
        else:
            right_scope = ""
            scope_attr = bar_attr
        prop_txt = f" · Prop:{self.pending_proposals_count}" if self.pending_proposals_count else ""
        if self.muscle.get("probing"):
            right = f" IA:comprobando… · Pend:{self.counts.get('pending_ai', 0)}{prop_txt} "
            r_attr = _attr(8)
        elif self.muscle.get("muscle_online"):
            up = ",".join(self.muscle.get("preferred_chat") or self.muscle.get("active_chat") or [])
            right = f" IA:{up} · Pend:{self.counts.get('pending_ai', 0)}{prop_txt} "
            r_attr = _attr(2, bold=True)
        else:
            right = f" IA:durmiendo · Pend:{self.counts.get('pending_ai', 0)}{prop_txt} "
            r_attr = _attr(3, bold=True)
        right_x = max_x - len(right) - 1
        if right_x > len(title):
            _safe_add(stdscr, 0, right_x, right, r_attr)
        if right_scope:
            sx = max(len(title) + 1, right_x - len(right_scope) - 1)
            if sx > len(title):
                _safe_add(stdscr, 0, sx, right_scope, scope_attr)

        # 2. Pestañas (BTEB y Aperto con su propio color, siempre)
        x = 1
        use_compact_inactive = max_x < 156
        for idx, tname in enumerate(TABS):
            if tname == "tasks":
                cnt = len(self.tasks)
            elif tname == "spine":
                cnt = len(self.spine_entities)
            elif tname == "dev":
                cnt = len(self.dev_entries)
            elif tname == "brain":
                cnt = len(self.brain_entries)
            else:
                cnt = len(self.today_entries) if tname == "today" else len(self.items_by_desk[tname])
            is_active = idx == self.tab_idx
            label = TAB_LABELS[tname] if (is_active or not use_compact_inactive) else TAB_SHORT_LABELS[tname]
            show_count = is_active or tname in PROJECT_TABS
            lbl = f" {label} {cnt} " if show_count else f" {label} "
            if is_active:
                attr = _attr(12, bold=True)
            elif tname in PROJECT_TABS:
                attr = _project_attr(tname)
            else:
                attr = _attr(8)
            if x + len(lbl) >= max_x - 2:
                break
            _safe_add(stdscr, 1, x, lbl, attr)
            x += len(lbl) + 1
        flbl = self._meta_label(max_x - (x + 2))
        if flbl:
            start_x = max(x + 1, max_x - len(flbl) - 2)
            if max_x - start_x - 1 >= 8:
                _safe_add(stdscr, 1, start_x, flbl, _attr(3))

        # Divisor (y=2)
        try:
            _safe_add(stdscr, 2, 0, "─" * (max_x - 1), _attr(8, dim=True))
        except curses.error:
            pass

        # 3. Cabeceras de panel (y=3), reglas (y=4) y cuerpo (y=5 .. max_y-3)
        view_name = TAB_LABELS[self.tab].split(":", 1)[-1]
        rows_now = len(self.current_list())
        body_top = 5
        body_h = max_y - 7
        if max_x >= 96:
            left_w = max(38, int(max_x * 0.47))
            right_x = left_w + 1
            right_w = max_x - right_x - 1
            _safe_add(stdscr, 3, 1, f"▎{view_name.upper()} · {rows_now} fila(s)", _attr(8, bold=True))
            _safe_add(stdscr, 3, right_x + 1, "DETALLE", _attr(8, bold=True))
            rule = "─" * (max_x - 1)
            _safe_add(stdscr, 4, 0, rule, _attr(8, dim=True))
            _safe_add(stdscr, 4, left_w, "┬", _attr(8, dim=True))
            for row in range(body_top, body_top + body_h):
                _safe_add(stdscr, row, left_w, "│", _attr(8, dim=True))
            self._draw_list(stdscr, body_top, 0, body_h, left_w)
            self._draw_preview(stdscr, body_top, right_x, body_h, right_w)
        else:
            # Stacked layout for narrow panes
            _safe_add(stdscr, 3, 1, f"▎{view_name.upper()} · {rows_now}", _attr(8, bold=True))
            _safe_add(stdscr, 4, 0, "─" * (max_x - 1), _attr(8, dim=True))
            list_h = max(5, body_h // 2)
            prev_top = body_top + list_h + 1
            prev_h = body_h - list_h - 1
            self._draw_list(stdscr, body_top, 0, list_h, max_x - 1)
            _safe_add(stdscr, body_top + list_h, 0, "─" * (max_x - 1), _attr(8, dim=True))
            _safe_add(stdscr, body_top + list_h, 1, "DETALLE", _attr(8, bold=True))
            self._draw_preview(stdscr, prev_top, 0, prev_h, max_x - 1)

        # 4. Estado + barra contextual
        _safe_add(stdscr, max_y - 2, 0, " " * (max_x - 1), 0)
        _safe_add(stdscr, max_y - 2, 1, self.status_msg, _attr(1))
        self._draw_keybar(stdscr, max_y - 1, max_x)

        # El modal se pinta DESPUÉS del refresco: si se pinta antes, el
        # stdscr.refresh() final reescribe esas filas y el modal desaparece.
        stdscr.refresh()
        if self.modal_title:
            if self.modal_kind == "menu":
                self.modal_lines = self._menu_lines()
            elif self.modal_kind == "proposals":
                self.modal_lines = self._proposals_lines()
            self._draw_modal_overlay(stdscr)

    def _draw_list(self, stdscr: Any, top: int, left: int, height: int, width: int) -> None:
        lst = self.current_list()
        if not lst:
            if self.query:
                hint = f"Sin resultados para '{self.query}'. Pulsa / para cambiar o ctrl-u para limpiar."
            elif self.tab == "today":
                hint = "Aún no hay página TODO para hoy — el turno de mañana (07:40) la genera. Pulsa 'r'."
            elif self.tab == "tasks":
                if self.parked_waiting_count and not self.show_waiting:
                    hint = f"Sin tareas abiertas ({self.parked_waiting_count} en En espera — pulsa 'v' para verlas o 'n' para añadir)."
                else:
                    hint = "Sin tareas abiertas. Pulsa 'n' para crear una."
            elif self.tab == "spine":
                hint = "Espina vacía para este filtro. Pulsa 'f' para cambiar tipo o 'S' para sincronizar."
            elif self.tab == "brain":
                hint = ("Sin tareas del brain para este filtro. 'f' muestra todo · 'r' relee TASKS.md."
                        if self.brain_filt == "stale" else
                        "TASKS.md no tiene ítems abiertos. 'r' relee el fichero.")
            elif self.tab == "dev":
                hint = "Sin filas de Dev/Salud para este filtro. Pulsa 'f' o 'r' para refrescar."
            elif self.show_dismissed:
                hint = "Nada por aquí. Pulsa 'f' para Todos o 'u' para actualizar."
            else:
                hint = "Sin ítems en esta vista. 'f' cambia filtro · 'v' muestra descartados · 'u' actualiza."
            _safe_add(stdscr, top + 1, left + 2, hint, curses.A_DIM)
            return

        sel = self.selected[self.tab]
        scr = self.scroll[self.tab]
        if sel < scr:
            scr = sel
        elif sel >= scr + height:
            scr = sel - height + 1
        self.scroll[self.tab] = scr

        for i in range(height):
            idx = scr + i
            if idx >= len(lst):
                break
            row_y = top + i
            it = lst[idx]
            is_sel = idx == sel
            badge_text = ""
            badge_pos = -1
            if self.tab == "tasks":
                is_wait = it.get("status") == "waiting"
                due = f"[{it['due_date']}] " if it.get("due_date") else ""
                who = f" (on {it['waiting_on']})" if (is_wait and (it.get("waiting_on") or "").strip()) else ""
                mark = "⏳" if is_wait else " "
                has_target = "→" if self._targets_for_task(it) else " "
                pkey = projmod.normalize_name(it.get("project"))
                badge_lbl = f"{_project_tag(pkey, 7):<7s}"
                head = f"{mark}T#{it['id']:<3d}"
                badge_pos = len(head) + 1
                badge_text = badge_lbl.strip() if pkey in projmod.PROJECT_KEYS else ""
                line = f"{head} {badge_lbl} {due}{it['title']}{who} {has_target}"
                if is_sel:
                    attr = _attr(6, bold=True)
                elif is_wait:
                    attr = _attr(3, bold=True)
                else:
                    attr = 0
            elif self.tab == "spine":
                due = f" ({it['due_date'][:10]})" if it.get("due_date") else ""
                pkey = projmod.normalize_name(it.get("project"))
                badge_lbl = f"{_project_tag(pkey, 7):<7s}"
                head = " "
                badge_pos = 1
                badge_text = badge_lbl.strip() if pkey in projmod.PROJECT_KEYS else ""
                prefix = f"{head}{badge_lbl}"
                kind_s = f"{str(it.get('kind') or '')[:6]:6s} "
                title_avail = max(8, width - len(prefix) - len(kind_s) - len(due) - 1)
                line = f"{prefix}{kind_s}{str(it.get('title') or '')[:title_avail]}{due}"
                if is_sel:
                    attr = curses.color_pair(6) | curses.A_BOLD
                elif it.get("status") == "waiting":
                    attr = curses.color_pair(3)
                elif it.get("kind") == "task":
                    attr = curses.A_BOLD
                else:
                    attr = 0
            elif self.tab == "dev":
                badge = str(it.get("badge") or "INFO")[:8]
                sec_lbl = {"server": "SRV", "repo": "GIT", "news": "NWS"}.get(str(it.get("section")), "DEV")
                prefix = f" [{badge:^8s}] {sec_lbl} "
                title_avail = max(8, width - len(prefix) - 1)
                line = f"{prefix}{str(it.get('title') or '')[:title_avail]}"
                if is_sel:
                    attr = curses.color_pair(6) | curses.A_BOLD
                elif it.get("status") == "error":
                    attr = curses.color_pair(4) | curses.A_BOLD
                elif it.get("status") == "warn":
                    attr = curses.color_pair(3) | curses.A_BOLD
                elif it.get("status") == "ok":
                    attr = curses.color_pair(2)
                else:
                    attr = 0
            elif self.tab == "brain":
                age = it.get("section_age")
                age_s = f"{age:3d}d" if age is not None else "  ?"
                proj = it.get("project") or ""
                proj_s = f"[{proj[:7]:7s}] " if proj else ""
                prefix = f" {age_s}  {proj_s}"
                title_avail = max(10, width - len(prefix) - 1)
                line = f"{prefix}{it.get('plain', it['text'])[:title_avail]}"
                if is_sel:
                    attr = _attr(6, bold=True)
                elif (age or 0) > 60:
                    attr = _attr(4, bold=True)
                elif (age or 0) > 14:
                    attr = _attr(3)
                else:
                    attr = 0
            elif self.tab == "today":
                box = "✓" if it["done"] else "•"
                pkey = projmod.normalize_name(it.get("project"))
                tags = []
                if it.get("must"):
                    tags.append("MUST")
                if it.get("quick"):
                    tags.append("QUICK")
                if it.get("approval"):
                    tags.append("APPR")
                tag_s = (" " + "/".join(tags)) if tags else ""
                due = f"{it['due'][5:]}" if (it.get("due") or "") else "--"
                head = f" {box} "
                badge_lbl = f"{_project_tag(pkey, 7):<7s}"
                badge_pos = len(head)
                badge_text = badge_lbl.strip() if pkey in projmod.PROJECT_KEYS else ""
                prefix = f"{head}{badge_lbl}{due} "
                title_avail = max(8, width - len(prefix) - len(tag_s) - 1)
                line = f"{prefix}{str(it.get('title') or '')[:title_avail]}{tag_s}"
                if is_sel:
                    attr = curses.color_pair(6) | curses.A_BOLD
                elif it["done"]:
                    attr = curses.A_DIM
                elif it.get("must"):
                    attr = curses.color_pair(4) | curses.A_BOLD
                elif it.get("approval"):
                    attr = curses.color_pair(3) | curses.A_BOLD
                else:
                    attr = 0
            elif self.tab == "mail":
                icon = _state_icon(it["user_state"])
                bucket = it["rule_priority"]
                mark = {"urgent": "!", "high": "*", "normal": " ", "low": "~"}.get(bucket, " ")
                dl = _deadline_short(it)
                dl_str = f" ({dl})" if dl else ""
                prefix = f" {icon}{mark}#{it['id']:<3d} "
                title_avail = max(8, width - len(prefix) - len(dl_str) - 1)
                line = f"{prefix}{it['title'][:title_avail]}{dl_str}"
                if is_sel:
                    attr = curses.color_pair(6) | curses.A_BOLD
                elif it["user_state"] == "starred":
                    attr = curses.color_pair(3) | curses.A_BOLD
                elif bucket == "urgent":
                    attr = curses.color_pair(4) | curses.A_BOLD
                elif bucket == "high":
                    attr = curses.A_BOLD
                else:
                    attr = 0
            else:
                icon = _state_icon(it["user_state"])
                sc = _score_str(it)
                dl = _deadline_short(it)
                dl_str = f" ({dl})" if dl else ""
                pkey = self.item_project(it)
                badge_lbl = f"{_project_tag(pkey, 7):<7s}"
                head = f" {icon}#{it['id']:<3d} "
                score_txt = f"[{sc}] "
                badge_pos = len(head) + len(score_txt)
                badge_text = badge_lbl.strip()
                prefix = f"{head}{score_txt}{badge_lbl}"
                title_avail = max(8, width - len(prefix) - len(dl_str) - 1)
                line = f"{prefix}{it['title'][:title_avail]}{dl_str}"
                if is_sel:
                    attr = _attr(6, bold=True)
                elif pkey == projmod.UNCLASSIFIED:
                    attr = _attr(3)
                elif it["user_state"] == "starred":
                    attr = _attr(3, bold=True)
                elif it["user_state"] == "approved":
                    attr = _attr(2)
                elif it.get("ai_score") is not None and int(it["ai_score"]) >= 80:
                    attr = curses.A_BOLD
                else:
                    attr = 0
            padded = line.ljust(width - 1)[: width - 1]
            _safe_add(stdscr, row_y, left, padded, attr)
            if not is_sel and badge_text and badge_pos >= 0:
                _safe_add(stdscr, row_y, left + badge_pos, badge_text, _project_attr(badge_text.lower()))

    def _draw_preview(self, stdscr: Any, top: int, left: int, height: int, width: int) -> None:
        if width < 15 or height < 3:
            return
        lines: list[tuple[str, int]] = []

        if self.tab == "tasks":
            it = self.current_item()
            if it:
                is_wait = it.get("status") == "waiting"
                owner = str(it.get("owner") or "").strip()
                hdr = (
                    f"TAREA T#{it['id']} · [{it['project']}]"
                    + (" · ⏳ EN ESPERA" if is_wait else "")
                    + (f" · la tiene {owner}" if owner else "")
                )
                lines.append((hdr, curses.color_pair(3 if is_wait else 1) | curses.A_BOLD))
                for ln in textwrap.wrap(it["title"], width - 2):
                    lines.append((ln, curses.A_BOLD))
                if is_wait:
                    who = it.get("waiting_on") or "respuesta externa"
                    lines.append((f"Esperando a: {who}   Seguimiento: {it.get('due_date') or '—'}", curses.color_pair(3) | curses.A_BOLD))
                    lines.append(("Pulsa 'w' (o 'r') para reabrir · 'x' al completar.", curses.A_DIM))
                else:
                    lines.append((f"Vence: {it.get('due_date') or '—'}   Prioridad: {it.get('priority', 'normal')}   ('w' aparca en En espera)", curses.color_pair(3)))
                targets = self.selected_targets()
                if targets:
                    lines.append(("Destino (enter/o abre, p pasa a pi):", curses.color_pair(2) | curses.A_BOLD))
                    for kind, value in targets[:3]:
                        for ln in textwrap.wrap(f"  {value}", width - 2, break_long_words=True):
                            lines.append((ln, curses.color_pair(2)))
                else:
                    lines.append(("Sin destino adjunto — pulsa 'e' para añadir ruta de handoff o URL.", curses.A_DIM))
                if (it.get("notes") or "").strip():
                    for ln in textwrap.wrap(it["notes"].strip(), width - 2):
                        lines.append((ln, curses.A_DIM))
                notes = self.db.list_task_notes(int(it["id"]), limit=8)
                if notes:
                    lines.append(("", 0))
                    lines.append((f"Anotaciones ({len(notes)}) · 'a' añade otra:", curses.color_pair(2) | curses.A_BOLD))
                    for n in notes[-6:]:
                        stamp = str(n.get("created_at") or "")[:16].replace("T", " ")
                        who = str(n.get("author") or "—")
                        for k, ln in enumerate(textwrap.wrap(str(n.get("body") or ""), width - 4)):
                            prefix = f"· {stamp} {who}: " if k == 0 else "    "
                            lines.append((prefix + ln, curses.A_DIM if k else 0))
                else:
                    lines.append(("Sin anotaciones — 'a' comenta esta tarea sin reescribirla.", curses.A_DIM))
                lines.append(("", 0))
            if self.parked_waiting_count and not self.show_waiting:
                lines.append((f"⏳ En espera: {self.parked_waiting_count} tarea(s) aparcada(s) — pulsa 'v' para ver todas.", curses.color_pair(3)))
                lines.append(("", 0))
            if self.anna_todos:
                lines.append(("BTEB / Pendientes Anna (solo lectura):", curses.color_pair(5) | curses.A_BOLD))
                for j in self.anna_todos:
                    for ln in textwrap.wrap(f"• {j}", width - 2):
                        lines.append((ln, 0))
                lines.append(("", 0))
            if self.brain_tasks:
                lines.append(("Tareas abiertas del Brain (SHARED/TASKS.md):", curses.color_pair(1) | curses.A_BOLD))
                for bt in self.brain_tasks:
                    for ln in textwrap.wrap(f"• {bt}", width - 2):
                        lines.append((ln, curses.A_DIM))
        elif self.tab == "brain":
            page = self.brain_page or {}
            it = self.current_item()
            total = len(page.get("items") or [])
            open_n = sum(1 for x in page.get("items") or [] if not x["done"])
            lines.append((f"BRAIN · TASKS.md · {open_n} abiertas / {total} ítems"
                          + (f" · {page.get('error')}" if page.get("error") else ""),
                          _attr(1, bold=True)))
            lines.append(("", 0))
            if not it:
                lines.append(("Sin ítems abiertos para esta vista. 'f' cambia el filtro.", _attr(8)))
            else:
                age = it.get("section_age")
                lines.append((f"SECCIÓN · [{age}d] {it['section']}", _attr(8, bold=True)))
                if it.get("section_agent"):
                    lines.append((f"Firmada por: {it['section_agent']}", _attr(8)))
                lines.append(("", 0))
                for ln in textwrap.wrap(str(it.get("plain") or it.get("text") or ""), width - 2):
                    lines.append((ln, curses.A_BOLD))
                lines.append(("", 0))
                lines.append((f"Línea {it['line']} de {page.get('path', 'TASKS.md')}", _attr(8)))
                notes = it.get("annotations") or []
                if notes:
                    lines.append(("", 0))
                    lines.append((f"Anotaciones ({len(notes)}):", _attr(2, bold=True)))
                    for n in notes[-8:]:
                        for ln in textwrap.wrap(f"· {n}", width - 2):
                            lines.append((ln, _attr(8)))
                lines.append(("", 0))
                lines.append(("'x' la da por hecha (marca [x] en el fichero) · 'a' le añade una nota ·", _attr(2)))
                lines.append(("'o' abre el fichero · '/' busca · 'f' filtra por antigüedad · 'r' relee.", _attr(2)))
        elif self.tab == "spine":
            it = self.current_item()
            m_errs, m_last = mirror_errors(self.db.mirror_log_path)
            if m_errs:
                lines.append((f"⚠ Errores write-through: {m_errs} ({m_last[:60]})", curses.color_pair(4) | curses.A_BOLD))
            else:
                lines.append(("Espina write-through: OK (fuente única sincronizada)", curses.color_pair(2)))
            lines.append(("", 0))
            if not it:
                lines.append(("Sin entidad seleccionada. Pulsa 'f' para cambiar tipo o 'S' para sincronizar.", curses.A_DIM))
            else:
                lines.append((f"ESPINA {it.get('uid')} · [{it.get('project')}] · {it.get('kind')}/{it.get('status')}", curses.color_pair(1) | curses.A_BOLD))
                for ln in textwrap.wrap(str(it.get("title") or ""), width - 2):
                    lines.append((ln, curses.A_BOLD))
                meta_bits = [f"Plazo: {it.get('due_date') or '—'}"]
                if it.get("score") is not None:
                    meta_bits.append(f"Puntos: {it['score']}")
                if it.get("counted") is not None:
                    meta_bits.append(f"Contado: {'SÍ' if it['counted'] else 'no'}")
                lines.append(("   ".join(meta_bits), curses.color_pair(3)))
                pinfo = self.spine_projects.get(str(it.get("project") or ""))
                if pinfo:
                    try:
                        pol = json.loads(pinfo.get("policy_json") or "{}")
                    except json.JSONDecodeError:
                        pol = {}
                    pol_bits = []
                    if pol.get("isolated_from"):
                        pol_bits.append("aislado_de=" + ",".join(pol["isolated_from"]))
                    if pol.get("approval_required"):
                        pol_bits.append("aprobación=" + ",".join(pol["approval_required"]))
                    if pol_bits:
                        lines.append((f"Política: {' · '.join(pol_bits)}", curses.color_pair(5)))
                if (it.get("notes") or "").strip():
                    lines.append(("", 0))
                    for ln in textwrap.wrap(str(it["notes"]).strip(), width - 2):
                        lines.append((ln, 0))
                targets = self.selected_targets()
                if targets:
                    lines.append(("", 0))
                    lines.append(("Destino (enter/o abre, p pasa a pi):", curses.color_pair(2) | curses.A_BOLD))
                    for _, val in targets[:2]:
                        for ln in textwrap.wrap(f"  {val}", width - 2, break_long_words=True):
                            lines.append((ln, curses.color_pair(2)))
        elif self.tab == "dev":
            rep = self.dev_report or {}
            errs = int(rep.get("errors") or 0)
            warns = int(rep.get("warnings") or 0)
            dirty = int(rep.get("dirty_repos") or 0)
            host_lbl = rep.get("host") or "local"
            if errs:
                lines.append((f"✗ SALUD FLOTA ({host_lbl}): {errs} error(es) · {warns} aviso(s) · {dirty} repo(s) sucios", curses.color_pair(4) | curses.A_BOLD))
            elif warns:
                lines.append((f"⚠ SALUD FLOTA ({host_lbl}): {warns} aviso(s) · {dirty} repo(s) sucios", curses.color_pair(3) | curses.A_BOLD))
            else:
                lines.append((f"✓ SALUD FLOTA ({host_lbl}): TODO EN VERDE · 0 repos sucios", curses.color_pair(2) | curses.A_BOLD))
            lines.append(("", 0))
            it = self.current_item()
            if not it:
                lines.append(("Selecciona un servidor, repositorio o nota de salud.", curses.A_DIM))
            else:
                lines.append((f"DEV Y FLOTA · {str(it.get('section') or '').upper()} · [{it.get('badge')}]", curses.color_pair(1) | curses.A_BOLD))
                for ln in textwrap.wrap(str(it.get("title") or ""), width - 2):
                    lines.append((ln, curses.A_BOLD))
                if it.get("summary"):
                    for ln in textwrap.wrap(str(it["summary"]), width - 2):
                        lines.append((ln, curses.color_pair(3)))
                lines.append(("", 0))
                for det in it.get("details") or []:
                    for ln in textwrap.wrap(f"• {det}", width - 2):
                        lines.append((ln, 0))
                targets = self.selected_targets()
                if targets:
                    lines.append(("", 0))
                    lines.append(("Documento destino (enter/o abre, p pasa a pi):", curses.color_pair(2) | curses.A_BOLD))
                    for _, val in targets[:2]:
                        for ln in textwrap.wrap(f"  {val}", width - 2, break_long_words=True):
                            lines.append((ln, curses.color_pair(2)))
                lines.append(("", 0))
                lines.append(("Teclas: 'r' refresca telemetría · 'Y' captura snapshot git · 'f' filtra sección.", curses.A_DIM))
        elif self.tab == "today":
            page = self.today_page or {}
            it = self.current_item()
            n_open = page.get("open", 0)
            hdr = f"HOY {page.get('day') or '?'} · {n_open} abiertas / {len(page.get('items') or [])} total"
            if page.get("path"):
                hdr += f" · {Path(page['path']).name}"
            lines.append((hdr, curses.color_pair(1) | curses.A_BOLD))
            lines.append(("", 0))
            if not it:
                lines.append(("Aún no hay página TODO. El turno de mañana (07:40) la escribe.", curses.A_DIM))
            else:
                flags = []
                if it.get("must"):
                    flags.append("MUST")
                if it.get("quick"):
                    flags.append("QUICK WIN")
                if it.get("approval"):
                    flags.append("APROBACIÓN")
                flag_s = (" · " + " · ".join(flags)) if flags else ""
                hdr2 = f"[{it.get('project')}] {'HECHO' if it['done'] else 'PENDIENTE'}{flag_s}"
                lines.append((hdr2, curses.color_pair(5) | curses.A_BOLD))
                for ln in textwrap.wrap(str(it.get("title") or ""), width - 2):
                    lines.append((ln, curses.A_BOLD))
                lines.append(("", 0))
                if it.get("due"):
                    days = _days_until(it["due"])
                    dtxt = f"Plazo:       {it['due']}" + (f"  ({days}d)" if days is not None else "")
                    attr = curses.color_pair(4) | curses.A_BOLD if (days is not None and days <= 2) else curses.color_pair(3)
                    lines.append((dtxt, attr))
                if it.get("minutes"):
                    lines.append((f"Estimación:  ~{it['minutes']} min", 0))
                if it.get("score") is not None:
                    lines.append((f"Puntuación:  {it['score']}/100", 0))
                if it.get("who_waits"):
                    for ln in textwrap.wrap(f"Detalle:     {it['who_waits']}", width - 2):
                        lines.append((ln, 0))
                if it.get("source"):
                    lines.append(("Fuente:", curses.A_DIM))
                    for ln in textwrap.wrap(f"  {it['source']}", width - 2, break_long_words=True):
                        lines.append((ln, curses.color_pair(1)))
                lines.append(("", 0))
                lines.append(("Teclas: 'x' marca casilla (anota en ## Registro) · 'o' abre la fuente · 'N' boletín.", curses.A_DIM))

            decisions = page.get("decisions") or []
            if decisions:
                lines.append(("", 0))
                lines.append((f"DECISIONES PARA PEDRO ({len(decisions)}):", curses.color_pair(4) | curses.A_BOLD))
                for d in decisions[:6]:
                    for ln in textwrap.wrap(d, width - 4):
                        lines.append((f"  {ln}", curses.color_pair(3)))
            waiting = page.get("waiting") or []
            if waiting:
                lines.append(("", 0))
                lines.append((f"EN ESPERA ({len(waiting)}):", curses.color_pair(1) | curses.A_BOLD))
                for w in waiting[:5]:
                    for ln in textwrap.wrap(w, width - 4):
                        lines.append((f"  {ln}", 0))
        else:
            it = self.current_item()
            if not it:
                _safe_add(stdscr, top + 1, left + 1, "Selecciona un ítem para ver la vista previa.", curses.A_DIM)
                return

            score_txt = f"{it['ai_score']}/100" if it.get("ai_score") is not None else it["rule_priority"].upper()
            project = self.item_project(it)
            lines.append((f"ÍTEM #{it['id']} · {it['desk'].upper()} · [{score_txt}] · Estado: {it['user_state']}", _attr(1, bold=True)))
            if project == projmod.UNCLASSIFIED:
                hint = " · pulsa 'c' para asignarlo" if self.tab in AGENCY_TABS else ""
                lines.append((f"Proyecto:    ¿SIN CLASIFICAR?{hint}", _attr(3, bold=True)))
            else:
                lines.append((f"Proyecto:    {projmod.badge(project)}", _project_attr(project)))
            for ln in textwrap.wrap(it["title"], width - 2):
                lines.append((ln, curses.A_BOLD))
            # "puntual:tablatura" = docencia suelta que sí encaja, aunque no sea cátedra.
            hits = it.get("matched_keywords") or "[]"
            if isinstance(hits, str):
                try:
                    hits = json.loads(hits)
                except (ValueError, TypeError):
                    hits = []
            puntual = [str(h).split(":", 1)[1] for h in hits if str(h).startswith("puntual:")]
            if puntual:
                lines.append((f"Puntual:     {', '.join(puntual)}  (encargo corto, no cátedra)", _attr(3, bold=True)))
            lines.append(("", 0))

            if it.get("institution"):
                lbl_inst = "Remitente:   " if self.tab == "mail" else "Institución: "
                lines.append((f"{lbl_inst}{it['institution']}", 0))
            if it.get("location"):
                lbl_loc = "Proyecto:    " if self.tab == "mail" else "Ubicación:   "
                lines.append((f"{lbl_loc}{it['location']}", 0))
            lines.append((f"Fuente:      {it['source']}   Fecha: {it.get('published_at') or '—'}", curses.A_DIM))

            dl = it.get("ai_deadline") or it.get("deadline_at") or ""
            if dl:
                days = _days_until(dl)
                if days is not None and 0 <= days <= 7:
                    dl_attr = curses.color_pair(4) | curses.A_BOLD
                    dl_txt = f"Plazo:       {dl} (¡quedan {days}d!)"
                elif days is not None and days < 0:
                    dl_attr = curses.A_DIM
                    dl_txt = f"Plazo:       {dl} (vencido)"
                else:
                    dl_attr = curses.color_pair(3) | curses.A_BOLD
                    dl_txt = f"Plazo:       {dl}" + (f" ({days}d)" if days is not None else "")
                lines.append((dl_txt, dl_attr))

            try:
                projects = json.loads(it.get("ai_matched_projects") or "[]")
            except json.JSONDecodeError:
                projects = []
            if projects:
                for ln in textwrap.wrap(f"Encaje:      {', '.join(projects)}", width - 2):
                    lines.append((ln, curses.color_pair(5) | curses.A_BOLD))

            lines.append(("", 0))
            if it.get("ai_summary"):
                lines.append(("Resumen IA:", curses.color_pair(1) | curses.A_BOLD))
                for ln in textwrap.wrap(it["ai_summary"], width - 2):
                    lines.append((ln, 0))
                lines.append(("", 0))

            if it.get("ai_next_action"):
                lines.append(("Siguiente acción:", curses.color_pair(2) | curses.A_BOLD))
                for ln in textwrap.wrap(it["ai_next_action"], width - 2):
                    lines.append((ln, curses.color_pair(2)))
                lines.append(("", 0))

            lines.append(("URL ('y' la copia al portapapeles · o/enter la abre):", curses.A_DIM))
            for ln in textwrap.wrap(it["url"], width - 2, break_long_words=True, break_on_hyphens=False):
                lines.append((ln, curses.color_pair(1)))

            if it.get("raw_text"):
                lines.append(("", 0))
                lines.append(("Extracto:", curses.A_DIM))
                for ln in textwrap.wrap(it["raw_text"][:1000], width - 2):
                    lines.append((ln, curses.A_DIM))

        max_scroll = max(0, len(lines) - height)
        self.preview_scroll = max(0, min(self.preview_scroll, max_scroll))
        for i in range(height):
            idx = self.preview_scroll + i
            if idx >= len(lines):
                break
            text, attr = lines[idx]
            _safe_add(stdscr, top + i, left + 1, text, attr)

    def _open_help_modal(self) -> None:
        """`?`: the complete key reference, scrollable, in one place."""
        lines: list[tuple[str, int]] = []
        bold = curses.color_pair(7) | curses.A_BOLD
        sect = curses.color_pair(3) | curses.A_BOLD

        def sec(title: str) -> None:
            lines.append(("", 0))
            lines.append((title, sect))

        def row(keys: str, what: str) -> None:
            lines.append((f"  {keys:<20} {what}", 0))

        lines.append(("HOMEOFFICE COCKPIT — ATAJOS DE TECLADO", bold))
        sec("Vistas")
        row("1 .. 9 / Tab", "Hoy · Correo · AFAM · BTEB · Aperto · Tareas · Espina · Dev · Brain")
        row("M", "Menú de funciones de la vista actual (enter ejecuta)")
        row("P", "Foco de proyecto: todos → BTEB → Aperto (Hoy, Tareas, Espina)")
        sec("Navegación (siempre)")
        row("j k / ↑ ↓", "Mover selección")
        row("[ ] / PgUp PgDn", "Desplazar la vista previa")
        row("/", "Buscar en la vista (vacío limpia · Ctrl-U limpia)")
        row("f", "Filtro de la vista (Correo/Desks/Espina/Dev)")
        row("t", "Orden (relevancia · plazo · recientes · puntos)")
        row("v", "Descartados · en Tareas: mostrar En espera")
        row("U", "Deshacer el último cambio")
        row("Ctrl-L / q", "Repintar · salir")
        sec("Hoy")
        row("x / espacio", "Marcar casilla (anota en ## Registro y cierra tarea si coincide)")
        row("a", "Anotar en ## Registro")
        row("r", "Recargar la página TODO")
        row("n", "Nueva tarea")
        sec("Tareas")
        row("enter / o", "Abrir destino (URL · archivo)")
        row("p", "pi en el panel con el tema (espera tu orden)")
        row("e", "Editar título · proyecto · plazo · destino")
        row("n", "Nueva tarea")
        row("w / r", "Aparcar en En espera / reabrir")
        row("c", "Proyecto de la tarea: BTEB · Aperto · ambos")
        row("a", "Anotar: comentario con autor y fecha (append-only)")
        row("x / espacio", "Completar")
        sec("Correo · AFAM · BTEB · Aperto")
        row("o / enter", "Abrir URL o destino")
        row("y", "Copiar URL al portapapeles (OSC 52)")
        row("s a e d", "★ · aprobar · aplicado/respondido · descartar")
        row("r", "Reiniciar a nuevo")
        row("c", "Clasificar proyecto (BTEB · Aperto · ambos · sector · automático)")
        sec("Brain (TASKS.md del brain)")
        row("x / espacio", "Dar por hecha: marca [x] en TASKS.md (no borra texto)")
        row("f", "Filtro: todo abierto · solo >14 días")
        row("o / enter", "Abrir TASKS.md en el panel (solo lectura)")
        row("a", "Anotar bajo el ítem (append-only, sin tocar su texto)")
        row("r", "Releer el fichero")
        sec("Espina · Dev")
        row("S", "Sincronizar la espina (Espina)")
        row("c", "Mover la entidad de proyecto (lo decide el cortafuegos)")
        row("Y", "Snapshot git de los repos (Dev)")
        row("r", "Refrescar salud de repos y servidores (Dev)")
        sec("Paneles (Rex) — ventana flotante sobre el cockpit, movible")
        row("o / enter", "Documento en el panel: ho view (solo lectura, reutiliza visor)")
        row("O", "Abrir en un segundo panel flotante")
        row("T", "Crear tarea pre-rellenada desde la fila (Correo/Desks/Brain/Hoy)")
        row("L", "Revisar propuestas pendientes del agente (aprobar / rechazar)")
        row("p", "pi con la tarea en contexto (AGENTS.md, sin prompt)")
        row("C", "Asistente de oficina en el panel (idle)")
        row("HO_PANE_MODE", "float (por defecto) · split · window")
        row("(en el visor)", "al cerrar queda una shell en el dir del documento · `ho pi-doc` lo pasa a pi")
        row("(sin Rex)", "Cae a $EDITOR y al modal de chat")
        sec("Sistema")
        row("N · K · D", "Boletín · contactos 15 años · doctor")
        row("F · A", "Buscar documentos (Paperless) · navegador AFAM")
        row("u", "Colectar + triaje IA (Esc cancela)")
        row("? / Esc", "Esta ayuda · cerrar")
        self.modal_kind = "help"
        self.modal_title = "AYUDA · ATAJOS DE TECLADO"
        self.modal_lines = lines
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = "\n".join(txt for txt, _ in lines)

    def _draw_modal_overlay(self, stdscr: Any) -> None:
        max_y, max_x = stdscr.getmaxyx()
        box_w = min(max_x - 4, 92)
        box_h = min(max_y - 4, max(10, min(len(self.modal_lines) + 4, max_y - 4)))
        y0 = max(0, (max_y - box_h) // 2)
        x0 = max(0, (max_x - box_w) // 2)
        win = curses.newwin(box_h, box_w, y0, x0)
        # Relleno + borde Unicode: opaco (los modales flotan sobre el cockpit) y
        # del mismo lenguaje gráfico que el resto de la interfaz.
        blank = _attr(7)
        for row in range(box_h):
            _safe_add(win, row, 0, " " * (box_w - 1), blank)
        _safe_add(win, 0, 0, "┌" + "─" * (box_w - 3) + "┐", _attr(8, bold=True))
        _safe_add(win, box_h - 1, 0, "└" + "─" * (box_w - 3) + "┘", _attr(8, bold=True))
        for row in range(1, box_h - 1):
            _safe_add(win, row, 0, "│", _attr(8, bold=True))
            _safe_add(win, row, box_w - 2, "│", _attr(8, bold=True))
        hdr = f" {self.modal_title} "
        _safe_add(win, 1, 1, hdr.ljust(box_w - 3), _attr(12, bold=True))
        inner_h = max(1, box_h - 4)
        if self.modal_kind in ("menu", "proposals"):
            sel_line = getattr(self, "modal_sel_line", 0)
            if sel_line < self.modal_scroll:
                self.modal_scroll = sel_line
            elif sel_line >= self.modal_scroll + inner_h:
                self.modal_scroll = sel_line - inner_h + 1
        max_scr = max(0, len(self.modal_lines) - inner_h)
        self.modal_scroll = max(0, min(self.modal_scroll, max_scr))
        for i in range(inner_h):
            idx = self.modal_scroll + i
            if idx >= len(self.modal_lines):
                break
            txt, attr = self.modal_lines[idx]
            _safe_add(win, 2 + i, 2, txt[: box_w - 4], attr)
        foot = " j/k:Desplazar "
        if self.modal_urls:
            foot += "· o/1-9:Abrir URL "
        if self.modal_kind == "newsletter":
            foot += "· r:Regenerar · o:Editor "
        if self.modal_copy_text:
            foot += "· c:Copiar "
        if self.modal_kind == "chat":
            foot += "· C:Responder "
        if self.modal_kind == "docs":
            foot += "· F:Nueva búsqueda "
        if self.modal_kind == "menu":
            foot = " j/k:Mover · enter:Ejecutar · Esc:Cerrar "
        elif self.modal_kind == "proposals":
            foot = " j/k:Mover · a/enter:Aprobar · d:Rechazar · Esc:Cerrar "
        foot += "· Esc/Espacio:Cerrar "
        _safe_add(win, box_h - 2, 1, ("─" * (box_w - 3)), _attr(8, dim=True))
        _safe_add(win, box_h - 2, 1, f" {foot}".ljust(box_w - 3), _attr(8))
        win.refresh()

    def _close_modal(self) -> None:
        self.modal_title = ""
        self.modal_lines = []
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = ""
        self.modal_kind = ""
        self.modal_actions = []
        self.modal_idx = 0

    def _run_live_update(self, stdscr: Any) -> None:
        """Non-blocking collect + triage with spinner, progress and Esc-to-cancel."""
        events: queue.Queue[tuple[str, Any]] = queue.Queue()
        cancel = threading.Event()
        batch = int(self.cfg.get("ai_gateway", {}).get("ui_triage_batch", 10) or 10)
        thread = threading.Thread(
            target=_live_update_worker,
            args=(self.cfg, str(self.db.path), events, cancel, batch),
            name="ho-live-update",
            daemon=True,
        )
        thread.start()
        frames = "|/-\\"
        frame_i = 0
        base = "Starting live update…"
        done: dict[str, Any] | None = None
        failure: str | None = None
        cancelled = False
        try:
            stdscr.timeout(120)
            while done is None and failure is None:
                while True:
                    try:
                        kind, payload = events.get_nowait()
                    except queue.Empty:
                        break
                    if kind == "status":
                        base = str(payload)
                    elif kind == "progress":
                        i, total, label, added, triaged = payload
                        base = f"Triaging {i}/{total} via {label} · +{added} new · {triaged} done"
                    elif kind == "done":
                        done = payload
                    elif kind == "cancelled":
                        done = payload
                        cancelled = True
                    elif kind == "error":
                        failure = str(payload)
                if done is not None or failure is not None:
                    break
                self.status_msg = f"{frames[frame_i % 4]} {base}   (Esc cancels)"
                frame_i += 1
                self.draw(stdscr)
                try:
                    ch = stdscr.get_wch()
                except curses.error:
                    continue
                if ch in ("\x1b", "q", "Q"):
                    cancel.set()
                    base = "Cancelling after the current network call…"
        finally:
            try:
                stdscr.timeout(-1)
            except curses.error:
                pass

        if failure is not None:
            self.status_msg = f"Update failed: {failure}"
            self.refresh_data(check_gw=True)
            return

        payload = done or {}
        self.refresh_data(check_gw=True)
        if cancelled:
            self.status_msg = f"Update cancelled · +{payload.get('added', 0)} new · {payload.get('triaged', 0)} AI-triaged so far."
        else:
            msg = f"Updated! +{payload.get('added', 0)} new · {payload.get('triaged', 0)} AI-triaged"
            if payload.get("errors"):
                msg += f" · {payload['errors']} errors"
            if payload.get("mail_error"):
                msg += " · mail refresh failed"
            if not payload.get("online"):
                msg += " · AI asleep (items queued)"
            self.status_msg = msg + " · BRIEFING.md refreshed."

    def _prompt_search(self, stdscr: Any) -> None:
        value = self.prompt_input(stdscr, "Buscar (vacío limpia)", self.query)
        if value is None:
            self.status_msg = f"Búsqueda mantenida: '{self.query}'" if self.query else "Búsqueda cancelada."
            return
        self.query = value
        self.selected_ids = {t: None for t in TABS}
        self.refresh_data()
        self.status_msg = f"Buscar: '{self.query}'" if self.query else "Búsqueda limpia."
        self._persist_state()

    def _cycle_sort(self) -> None:
        if self.tab in ("tasks", "spine", "dev"):
            self.status_msg = f"{TAB_LABELS[self.tab]} usa orden fijo por sección y prioridad."
            return
        self.sort_idx = (self.sort_idx + 1) % len(SORTS)
        self.refresh_data()
        self.status_msg = f"Orden: {SORT_LABELS[self.sort_mode]}"
        self._persist_state()

    # ------------------------------------------------------------- work actions
    def _with_terminal(self, stdscr: Any, fn: Any) -> Any:
        """Hand the real terminal to a child process, then take it back cleanly.

        Without this the TUI would repaint over the child, or leave the terminal
        in cbreak mode so `pi`/`$EDITOR` see no arrow keys. curses.deinit-like
        dance: endwin -> run -> clear/redrawwin -> keypad back on.
        """
        _curs_set(1)
        curses.endwin()
        try:
            return fn()
        finally:
            stdscr.clear()
            stdscr.redrawwin()
            stdscr.refresh()
            stdscr.keypad(True)
            curses.mousemask(0)
            self.init_colors()
            _curs_set(0)

    def selected_targets(self) -> list[tuple[str, str]]:
        it = self.current_item()
        if not it:
            return []
        if self.tab == "tasks":
            return self._targets_for_task(it)
        if self.tab == "spine":
            try:
                payload = json.loads(it.get("payload_json") or "{}")
            except json.JSONDecodeError:
                payload = {}
            out: list[tuple[str, str]] = []
            if payload.get("url"):
                out.append(("url", str(payload["url"])))
            for t in _task_targets(self.cfg, {"title": it.get("title") or "", "notes": it.get("notes") or ""}):
                if t not in out:
                    out.append(t)
            return out
        if self.tab == "brain":
            path = Path((self.brain_page or {}).get("path") or "")
            return [("file", str(path))] if path.is_file() else []
        if self.tab == "dev":
            tp = (it.get("target_path") or "").strip()
            return [("file", tp)] if tp and Path(tp).is_file() else []
        if self.tab == "today":
            src = (it.get("source") or "").strip()
            if not src:
                return [("file", self.today_page.get("path") or "")] if self.today_page.get("path") else []
            if src.startswith("http"):
                return [("url", src)]
            cand = _resolve_path(self.cfg, src)
            return [("file", str(cand))] if cand else []
        return _item_targets(it)

    def _open_agent_pane(self, stdscr: Any) -> None:
        """`C`: a persistent office-assistant window (pi), idle until you type.

        Same contract as `p`: context lives in `AGENTS.md` (topic + guardrails),
        the process starts with no prompt, so it costs nothing until the human
        asks something. Without Rex it degrades to the in-TUI chat modal.
        """
        pi_bin = (self.cfg.get("agent", {}).get("pi_bin") or "").strip() or shutil.which("pi") or "pi"
        work_dir = _write_office_context()
        cmd = [pi_bin]
        model = (self.cfg.get("agent", {}).get("model") or "").strip()
        if model:
            cmd += ["--model", model]
        cmd += list(self.cfg.get("agent", {}).get("extra_args") or [])
        if panes.request(cmd, cwd=str(work_dir), label="asistente", keep_open=True, focus=True):
            self.status_msg = f"Asistente en {_pane_where()} · contexto en AGENTS.md · espera tu instrucción."
            return
        self._open_chat_modal(stdscr, ask_now=True)

    def _open_newsletter_modal(self, *, regenerate: bool = False) -> None:
        """`N`: abre el Boletín Matutino en un modal navegable dentro del TUI."""
        path = Path(self.cfg["output_dir"]) / "newsletter" / f"{date.today().isoformat()}.md"
        if regenerate or not path.is_file():
            try:
                res = build_newsletter(self.cfg, self.db, write=True)
                path = Path(res["newsletter_path"])
                md = res["markdown"]
            except Exception as exc:  # noqa: BLE001
                self.status_msg = f"Boletín no disponible: {exc}"
                return
        else:
            md = path.read_text(encoding="utf-8", errors="replace")

        lines: list[tuple[str, int]] = []
        for raw in md.splitlines():
            s = raw.strip()
            if s.startswith("# "):
                lines.append((s[2:], curses.color_pair(1) | curses.A_BOLD))
            elif s.startswith("## "):
                lines.append(("", 0))
                lines.append((s[3:], curses.color_pair(3) | curses.A_BOLD))
            elif s.startswith("### "):
                lines.append((s[4:], curses.color_pair(5) | curses.A_BOLD))
            else:
                for wln in textwrap.wrap(raw, 84) or [""]:
                    lines.append((wln, 0))
        self.modal_kind = "newsletter"
        self.modal_title = f"BOLETÍN MATUTINO · {path.name}"
        self.modal_lines = lines
        self.modal_scroll = 0
        self.modal_urls = [str(path)]
        self.modal_copy_text = md
        self.status_msg = f"Boletín {path.name} (r regenera · o abre en editor)"

    def _open_contacts_modal(self) -> None:
        """`K`: resumen por categorías de la bóveda Gmail 15 años (0% PII)."""
        summary = load_contacts_summary(self.cfg)
        lines: list[tuple[str, int]] = []
        if not summary:
            lines.append(("Aún no se ha exportado el resumen sin PII.", curses.color_pair(3)))
            lines.append(("Ejecuta en el Mac: ho contacts export-summary", curses.A_DIM))
            raw_txt = ""
        else:
            raw_txt = render_contacts_status(summary)
            for ln in raw_txt.splitlines():
                attr = (curses.color_pair(1) | curses.A_BOLD) if ln.startswith("━━━") else 0
                for wln in textwrap.wrap(ln, 84) or [""]:
                    lines.append((wln, attr))
            lines.append(("", 0))
            lines.append(("PLAN DE ACTIVACIÓN:", curses.color_pair(2) | curses.A_BOLD))
            for idx, g in enumerate(summary.get("action_guide") or [], 1):
                lines.append((f"{idx}. {g['category']} ({g['count']})", curses.color_pair(3) | curses.A_BOLD))
                for wln in textwrap.wrap(f"   {g['purpose']} · {g['next_step']}", 84):
                    lines.append((wln, 0))
        self.modal_kind = "contacts"
        self.modal_title = "BÓVEDA GMAIL 15 AÑOS (0% PII)"
        self.modal_lines = lines
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = raw_txt
        self.status_msg = "Bóveda de contactos 15 años cargada."

    def _open_selected(self, stdscr: Any, *, slot: str = "viewer") -> None:
        """`enter` / `o`: abre destino — URL en navegador o archivo en $EDITOR."""
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        targets = self.selected_targets()
        if not targets:
            hint = "sin destino"
            if self.tab == "tasks":
                hint += " — pulsa 'e' para adjuntar ruta o URL"
            ident = f"T#{it['id']}" if self.tab == "tasks" and "id" in it else str(it.get("id") or it.get("line") or it.get("uid") or "fila")
            self.status_msg = f"{ident} {hint}."
            return
        kind, value = targets[0]
        if kind == "url":
            self.status_msg = f"{_try_open_url(value)}"
            return
        path = Path(value)
        line_no = int(it["line"]) if self.tab == "brain" and it.get("line") else 0
        view_argv = ["ho", "view", str(path)] + (["--line", str(line_no)] if line_no > 0 else [])
        # Window management belongs to the multiplexer: ask for a viewer pane
        # first (Rex), and only fall back to the inline $EDITOR when no
        # launcher is listening. `ho view` is read-only on purpose.
        if path.is_file() and panes.request(
            view_argv,
            cwd=str(path.parent),
            label=path.name,
            keep_open=True,
            focus=False,
            slot=slot,
        ):
            self.status_msg = f"{path.name} → visor en {_pane_where()} (solo lectura)."
            return
        if path.suffix.lower() not in (".md", ".txt", ".json", ".yaml", ".yml", ".py", ".sh", ".toml"):
            if _system_open(path):
                self.status_msg = f"Abierto {path.name} en el sistema."
                return
        self.status_msg = f"Editando {path.name} — sal del editor para volver al cockpit."
        self.draw(stdscr)
        ed = _editor_command(self.cfg)
        ed_cmd = [*ed, f"+{line_no}", str(path)] if (line_no > 0 and Path(ed[0]).name in ("vim", "nvim", "vi", "nano")) else [*ed, str(path)]
        self._with_terminal(stdscr, lambda: subprocess.call(ed_cmd))
        self.refresh_data()
        self.status_msg = f"De vuelta en el cockpit · {path.name}"

    def _task_brief(self, stdscr: Any, task: dict[str, Any]) -> str:
        """Editor rápido en línea para tareas."""
        title = self.prompt_input(stdscr, "Título", task.get("title") or "")
        if title is None:
            self.status_msg = "Edición cancelada."
            return ""
        project = self.prompt_input(stdscr, "Proyecto", task.get("project") or "General") or "General"
        due = self.prompt_input(stdscr, "Fecha límite YYYY-MM-DD (vacío limpia)", task.get("due_date") or "") or ""
        notes = self.prompt_input(
            stdscr, "Destino: ruta handoff / URL / paso (vacío mantiene)", self._first_note_line(task)
        )
        patch: dict[str, str] = {"title": title, "project": project, "due_date": due}
        if notes is not None:
            patch["notes"] = notes
        changed = self.db.update_task(int(task["id"]), **patch)
        self.refresh_data()
        self.status_msg = f"T#{task['id']} {'actualizada' if changed else 'sin cambios'}."
        return notes or ""

    def _toggle_wait_task(self, stdscr: Any) -> None:
        """`w` en Tareas: aparca en En espera o reabre una tarea aparcada."""
        it = self.current_item()
        if not it:
            self.status_msg = "Ninguna tarea seleccionada."
            return
        tid = int(it["id"])
        if it.get("status") == "waiting":
            prev_info = (it.get("waiting_on") or "", it.get("due_date") or "")
            if self.db.reopen_task(tid):
                self.undo_stack.append(("task_unwait", tid, prev_info))
                self.undo_stack = self.undo_stack[-20:]
                self.refresh_data()
                self.status_msg = f"Reabierta T#{tid} desde En espera   (U deshace)"
            return
        who = self.prompt_input(stdscr, "Esperando a (persona/entidad, ESC cancela)", it.get("waiting_on") or "")
        if who is None:
            self.status_msg = "Espera cancelada."
            return
        until = self.prompt_input(
            stdscr, "Seguimiento YYYY-MM-DD (Enter mantiene fecha actual)", it.get("due_date") or ""
        )
        if until is None:
            self.status_msg = "Espera cancelada."
            return
        prev_due = it.get("due_date") or ""
        if self.db.wait_task(tid, waiting_on=who, until_date=until):
            self.undo_stack.append(("task_wait", tid, prev_due))
            self.undo_stack = self.undo_stack[-20:]
            self.refresh_data()
            who_lbl = f" a {who}" if who else ""
            until_lbl = f" hasta {until}" if until else ""
            self.status_msg = f"T#{tid} en En espera{who_lbl}{until_lbl}   (U deshace · v muestra todas)"

    def _open_doctor_modal(self) -> None:
        """`D`: run self-audit directly inside the cockpit."""
        rep = run_doctor(self.cfg, self.db)
        badge = "ALL GREEN" if (rep["ok"] and rep["warnings"] == 0) else f"{rep['errors']} ERR · {rep['warnings']} WARN"
        lines: list[tuple[str, int]] = []
        for chk in rep["checks"]:
            st = chk["status"]
            icon = "✓" if st == "ok" else ("⚠" if st == "warn" else "✗")
            attr = curses.color_pair(2) if st == "ok" else (curses.color_pair(3) | curses.A_BOLD if st == "warn" else curses.color_pair(4) | curses.A_BOLD)
            lines.append((f"{icon} {chk['name']:18s} {chk['summary']}", attr))
            if chk.get("fix"):
                lines.append((f"    → {chk['fix']}", curses.A_DIM))
        self.modal_kind = "doctor"
        self.modal_title = f"HOMEOFFICE DOCTOR · {badge}"
        self.modal_lines = lines
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = "\n".join(t for t, _ in lines)
        self.status_msg = f"Doctor: {badge}"

    def _run_bg_call(self, stdscr: Any, label: str, fn: Any) -> tuple[bool, Any]:
        """Run a blocking call (SSH RAG search or office chat) with spinner + Esc-to-abandon."""
        res_q: queue.Queue[tuple[bool, Any]] = queue.Queue()
        threading.Thread(target=lambda: res_q.put((True, fn())), daemon=True).start()
        frames = "|/-\\"
        i = 0
        try:
            stdscr.timeout(120)
            while True:
                try:
                    return res_q.get_nowait()
                except queue.Empty:
                    pass
                self.status_msg = f"{frames[i % 4]} {label}   (Esc cancels wait)"
                i += 1
                self.draw(stdscr)
                try:
                    ch = stdscr.get_wch()
                except curses.error:
                    continue
                if ch == "\x1b":
                    return False, None
        finally:
            try:
                stdscr.timeout(-1)
            except curses.error:
                pass

    def _open_doc_search_modal(self, stdscr: Any) -> None:
        """`F`: busca en corpus Paperless/AFAM del Ryzen sin salir del cockpit."""
        q = self.prompt_input(stdscr, "Buscar documento en Ryzen (ESC cancela)", "")
        if not q:
            self.status_msg = "Búsqueda de documentos cancelada."
            return
        completed, payload = self._run_bg_call(
            stdscr, f"Buscando en Ryzen '{q}'…", lambda: search_documents(self.cfg, q, top=6)
        )
        if not completed:
            self.status_msg = "Búsqueda de documentos cancelada."
            return
        ok, hits, err = payload
        rag = rag_cfg(self.cfg)
        lines: list[tuple[str, int]] = []
        urls: list[str] = []
        if not ok:
            for ln in err.splitlines():
                lines.append((ln, curses.color_pair(4) | curses.A_BOLD))
            self.status_msg = "Corpus inalcanzable (¿Ryzen dormido?)."
        elif not hits:
            lines.append((f"Sin coincidencias para '{q}' en {rag['db']}.", curses.color_pair(3)))
            lines.append(("Nota: solo índice de búsqueda — revisa archivos directos si hace falta.", curses.A_DIM))
            self.status_msg = f"0 resultados para '{q}'."
        else:
            for idx, r in enumerate(hits, 1):
                pid = r.get("paperless_id")
                url = f"{rag['paperless_url']}/documents/{pid}/details" if pid else ""
                if url:
                    urls.append(url)
                lines.append((f"{idx}. {r.get('title') or '(sin título)'}", curses.color_pair(1) | curses.A_BOLD))
                meta = f"   {r.get('created_date') or r.get('year') or '—'} · {r.get('correspondent') or '—'} · score {r.get('score', 0):.3f} · p.{r.get('best_page') or '—'}"
                lines.append((meta, curses.color_pair(3)))
                if url:
                    lines.append((f"   {url}", curses.color_pair(2)))
                excerpt = (r.get("excerpt") or "").replace("\n", " ").strip()
                if excerpt:
                    for wln in textwrap.wrap(excerpt[:200], 82):
                        lines.append((f"   {wln}", curses.A_DIM))
                lines.append(("", 0))
            self.status_msg = f"Encontrados {len(hits)} documento(s) para '{q}'."
        self.modal_kind = "docs"
        self.modal_title = f"CORPUS DOCUMENTOS ({rag['ssh_host']}) · '{q}'"
        self.modal_lines = lines
        self.modal_scroll = 0
        self.modal_urls = urls
        self.modal_copy_text = urls[0] if urls else ""

    def _open_chat_modal(self, stdscr: Any, ask_now: bool = True) -> None:
        """`C`: conversar con el Asistente de Oficina (mismo hilo que la web)."""
        cfg_for_chat = dict(self.cfg)
        cfg_for_chat.setdefault("office", {})["db_path"] = str(self._office_db_file())
        if ask_now:
            msg = self.prompt_input(stdscr, "Preguntar al Asistente (vacío muestra historial, ESC cancela)", "")
            if msg is None:
                self.status_msg = "Chat cancelado."
                return
            if msg.strip():
                completed, res = self._run_bg_call(
                    stdscr, "Asistente pensando…", lambda: chat_ask(cfg_for_chat, msg.strip(), thread="office")
                )
                if not completed:
                    self.status_msg = "Espera cancelada (la respuesta se guardará al terminar)."
                    return
                if not res.get("ok"):
                    self.status_msg = f"Error chat oficina ({res.get('model')} · {res.get('seconds')}s)"
        rows = chat_history(cfg_for_chat, thread="office", limit=16)
        lines: list[tuple[str, int]] = []
        last_reply = ""
        if not rows:
            lines.append(("(Sin mensajes aún — pulsa 'C' para enviar uno.)", curses.A_DIM))
        for r in rows:
            who = "TÚ" if r["role"] == "user" else "OFICINA"
            attr = (curses.color_pair(3) | curses.A_BOLD) if r["role"] == "user" else (curses.color_pair(2) | curses.A_BOLD)
            lines.append((f"▸ {who}:", attr))
            for para in (r.get("text") or "").splitlines() or [""]:
                for wln in textwrap.wrap(para, 84) or [""]:
                    lines.append((f"  {wln}", 0))
            lines.append(("", 0))
            if r["role"] == "assistant":
                last_reply = r.get("text") or ""
        self.modal_kind = "chat"
        self.modal_title = "CHAT ASISTENTE DE OFICINA (solo lectura + handoffs INBOX)"
        self.modal_lines = lines
        self.modal_scroll = max(0, len(lines) - 16)
        self.modal_urls = []
        self.modal_copy_text = last_reply

    def _open_afam_browser(self, stdscr: Any) -> None:
        """`A`: launch the AFAM titles & evidence browser and return cleanly to the cockpit."""
        from .afam_tui import run as run_afam_tui

        self.status_msg = "Opening AFAM Titles & Evidence browser — press q there to return here."
        self.draw(stdscr)
        rc = self._with_terminal(stdscr, lambda: run_afam_tui(self.cfg))
        self.refresh_data()
        self.status_msg = f"Back from AFAM Titles browser (exit {rc})."

    def _migrate_spine_inline(self) -> None:
        """`M` on Spine tab: converge projects + tasks + leads into office.db without leaving TUI."""
        from .office import migrate_leads, migrate_projects, migrate_tasks

        conn = odb.connect(str(self._office_db_file()))
        try:
            migrate_projects(conn)
            st_t = migrate_tasks(conn, str(self.db.path))
            st_l = migrate_leads(conn, str(self.db.path))
            conn.commit()
        finally:
            conn.close()
        self.refresh_data()
        self.status_msg = f"Spine synced: {st_t['rows']} tasks, {st_l['rows']} leads converged."

    @staticmethod
    def _first_note_line(task: dict[str, Any]) -> str:
        notes = (task.get("notes") or "").strip()
        return notes.splitlines()[0] if notes else ""

    def _work_with_pi(self, stdscr: Any) -> None:
        """`p`: a pi window that already knows the row — but waits for you.

        The task, deadline, target and guardrails go into the window's
        `AGENTS.md`, so pi starts with the subject in context and no argv
        prompt. It stays idle until the human types: no giant seed prompt, no
        tokens burnt guessing what to do first.
        """
        it = self.current_item()
        if not it:
            self.status_msg = "Nothing selected."
            return
        pi_bin = (self.cfg.get("agent", {}).get("pi_bin") or "").strip() or shutil.which("pi") or "pi"
        work_dir = _write_agent_context(self.cfg, self.tab, it, self.selected_targets())
        cmd = [pi_bin]
        model = (self.cfg.get("agent", {}).get("model") or "").strip()
        if model:
            cmd += ["--model", model]
        cmd += list(self.cfg.get("agent", {}).get("extra_args") or [])

        label = f"pi · {str(it.get('title') or 'fila')[:40]}"
        if panes.request(cmd, cwd=str(work_dir), label=label, keep_open=True, focus=True):
            self.status_msg = f"pi en {_pane_where()} · contexto en AGENTS.md · espera tu instrucción."
            return

        self.status_msg = "Handing the terminal to pi — exit pi to return to the cockpit."
        self.draw(stdscr)

        def run_pi() -> int:
            try:
                return subprocess.call(cmd, cwd=str(work_dir))
            except FileNotFoundError:
                return 127

        rc = self._with_terminal(stdscr, run_pi)
        self.refresh_data(check_gw=True)
        if rc == 127:
            self.status_msg = f"pi not found (looked for '{pi_bin}'). Set agent.pi_bin / HOMEOFFICE_PI_BIN."
        else:
            self.status_msg = f"pi session ended (exit {rc}) · cockpit refreshed."

    # -------------------------------------------------- acciones (una tabla)
    def _actions(self) -> list[dict[str, Any]]:
        """Una sola tabla de acciones: barra contextual, menú `M` y teclas.

        Cada acción declara sus pestañas. El despacho busca la primera que
        encaje, así que la misma tecla puede significar cosas distintas por
        vista sin una cadena de `elif` de doscientas líneas.
        """
        stdscr = self._stdscr
        out: list[dict[str, Any]] = []

        def act(
            keys: tuple[Any, ...],
            label: str,
            tabs: tuple[str, ...],
            fn: Any,
            group: str,
            *,
            bar: bool = True,
            bar_tabs: tuple[str, ...] | None = None,
            hint: str = "",
        ) -> None:
            out.append(
                {
                    "keys": keys,
                    "key": next(
                        (k for k in keys if isinstance(k, str) and k.isprintable() and k not in ("\n", "\r")),
                        "enter",
                    ),
                    "label": label,
                    "tabs": tabs,
                    "bar_tabs": bar_tabs or tabs,
                    "fn": fn,
                    "group": group,
                    "bar": bar,
                    "hint": hint,
                }
            )

        ALL = TABS
        AG = AGENCY_TABS
        enter_keys: tuple[Any, ...] = ("\n", "\r", curses.KEY_ENTER, "o")

        act(enter_keys, "Abrir", ALL, lambda: self._open_selected(stdscr), "Siempre", hint="URL, archivo o panel (reutiliza visor)")
        act(("O",), "Panel nuevo", ALL, lambda: self._open_selected(stdscr, slot=""), "Siempre", bar=False, hint="abrir en un segundo panel flotante")
        act(("n",), "Nueva tarea", ALL, self._new_task_dialog, "Tareas", bar_tabs=("tasks", "today"), hint="título · proyecto · plazo · destino")
        act(("T",), "Crear tarea", ("mail", "academic", "bteb", "aperto", "brain", "today"), self._promote_to_task, "Tareas", bar=False, hint="crear tarea pre-rellenada desde esta fila")
        act(("P",), "Proyecto", ALL, self._cycle_project_scope, "Siempre", hint="foco global: todos → BTEB → Aperto")
        act(("/",), "Buscar", ALL, lambda: self._prompt_search(stdscr), "Siempre", hint="filtrar la vista · ctrl-u limpia")
        act(("p",), "pi", ALL, lambda: self._work_with_pi(stdscr), "Siempre", hint="panel con la fila en contexto")
        act(("C",), "Asistente", ALL, lambda: self._open_agent_pane(stdscr), "Siempre", hint="asistente de oficina (idle)")
        act(("U",), "Deshacer", ALL, self.undo_last, "Siempre", hint="último cambio")
        act(("u",), "Actualizar", ALL, lambda: self._run_live_update(stdscr), "Siempre", hint="colectar + correo + triaje IA (Esc cancela)")
        act(("M",), "Menú de funciones", ALL, self._open_menu_modal, "Siempre", bar=False, hint="esta lista")
        act(("L",), "Propuestas", ALL, self._open_proposals_modal, "Sistema", bar=False, hint="aprobar o rechazar propuestas del agente")
        act(("N",), "Boletín", ALL, lambda: self._open_newsletter_modal(), "Sistema", bar=False)
        act(("K",), "Contactos", ALL, self._open_contacts_modal, "Sistema", bar=False)
        act(("D",), "Doctor", ALL, self._open_doctor_modal, "Sistema", bar=False)
        act(("F",), "Documentos", ALL, lambda: self._open_doc_search_modal(stdscr), "Sistema", bar=False)
        act(("A",), "AFAM", ALL, lambda: self._open_afam_browser(stdscr), "Sistema", bar=False)
        act(("?",), "Ayuda", ALL, self._open_help_modal, "Sistema", bar=False)

        # Bandejas (correo, AFAM, BTEB, Aperto) — el orden manda en la barra
        act(("s",), "★", DESK_TABS, lambda: self._set_item_state("starred"), "Revisar", hint="marcar para volver")
        act(("x",), "Respondido", ("mail",), lambda: self._set_item_state("applied"), "Revisar")
        act(("c",), "Clasificar", AGENCY_TABS, self._assign_project, "Revisar", hint="BTEB · Aperto · ambos · automático")
        act(("d",), "Descartar", DESK_TABS, lambda: self._set_item_state("dismissed"), "Revisar", hint="ocultar del radar")
        act(("f",), "Filtro", DESK_TABS, self._cycle_filter, "Vista", hint="Top · Todos · Marcados")
        act(("t",), "Orden", DESK_TABS, self._cycle_sort, "Vista", hint="relevancia · plazo · recientes · puntos")
        act(("v",), "Descartados", DESK_TABS, self._toggle_dismissed, "Vista", hint="mostrar u ocultar")
        act(("a",), "Aprobar", DESK_TABS, lambda: self._set_item_state("approved"), "Revisar", bar=False)
        act(("e",), "Aplicado", DESK_TABS, lambda: self._set_item_state("applied"), "Revisar", bar=False)
        act(("r",), "Reiniciar", DESK_TABS, lambda: self._set_item_state("new"), "Revisar", bar=False)
        act(("y",), "Copiar URL", DESK_TABS, self._copy_url, "Revisar", bar=False)

        # Hoy
        act(("x", " "), "Marcar", ("today",), self._tick_today, "Hoy")
        act(("a",), "Anotar", ("today",), self._annotate_today, "Hoy", hint="añadir nota en ## Registro")
        act(("r",), "Recargar", ("today",), self._reload_today, "Hoy")
        act(("f",), "Filtro", ("today",), self._cycle_filter, "Hoy")
        act(("t",), "Orden", ("today",), self._cycle_sort, "Hoy", bar=False)

        # Tareas
        act(("e",), "Editar", ("tasks",), self._edit_selected_task, "Tareas")
        act(("w",), "En espera", ("tasks",), self._park_task, "Tareas")
        act(("x", " "), "Hecho", ("tasks",), self._complete_task, "Tareas")
        act(("v",), "Todas", ("tasks",), self._toggle_waiting, "Tareas")
        act(("r",), "Reabrir", ("tasks",), self._reopen_task, "Tareas", bar=False)
        act(("c",), "Proyecto", ("tasks",), self._assign_task_project, "Tareas", hint="BTEB · Aperto · ambos")
        act(("a",), "Anotar", ("tasks",), self._annotate_task, "Tareas",
            hint="comentario append-only con autor y fecha")

        # Brain (TASKS.md)
        act(("x", " "), "Hecha", ("brain",), self._complete_brain_task, "Tareas del brain",
            hint="marca [x] en TASKS.md, no borra nada")
        act(("f",), "Antigüedad", ("brain",), self._cycle_brain_filter, "Vista",
            hint="todo abierto · solo >14 días")
        act(("r",), "Releer", ("brain",), self._reload_brain_tasks, "Vista",
            hint="vuelve a leer TASKS.md del brain")
        act(("a",), "Anotar", ("brain",), self._annotate_brain_task, "Tareas del brain",
            hint="añade una nota bajo el ítem, sin tocar su texto")

        # Espina / Dev
        act(("c",), "Proyecto", ("spine",), self._assign_spine_project, "Sistema", hint="mover la entidad (cortafuegos)")
        act(("f",), "Tipo", ("spine",), self._cycle_spine_filter, "Vista")
        act(("S",), "Sync espina", ("spine",), self._migrate_spine_inline, "Sistema")
        act(("Y",), "Snapshot git", ("dev",), self._snapshot_repos, "Sistema")
        act(("f",), "Sección", ("dev",), self._cycle_dev_filter, "Vista")
        act(("r",), "Refrescar", ("dev",), self._refresh_dev, "Sistema")
        return out

    def _action_for(self, key: Any) -> dict[str, Any] | None:
        for action in self._actions():
            if self.tab in action["tabs"] and key in action["keys"]:
                return action
        return None

    # ------------------------------------------------------------- handlers
    def _cycle_filter(self) -> None:
        self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
        self.refresh_data()
        self.status_msg = f"Filtro: {FILTER_LABELS[self.filt]}"
        self._persist_state()

    def _cycle_spine_filter(self) -> None:
        self.spine_filter_idx = (self.spine_filter_idx + 1) % len(SPINE_FILTERS)
        self.refresh_data()
        self.status_msg = f"Vista Espina: {SPINE_FILTER_LABELS[self.spine_filt]}"

    def _cycle_dev_filter(self) -> None:
        self.dev_filter_idx = (self.dev_filter_idx + 1) % len(DEV_FILTERS)
        self.refresh_data()
        self.status_msg = f"Vista Dev: {DEV_FILTER_LABELS[self.dev_filt]}"

    def _toggle_dismissed(self) -> None:
        self.show_dismissed = not self.show_dismissed
        self.refresh_data()
        self._persist_state()
        self.status_msg = (
            "Mostrando descartados también (v los oculta)."
            if self.show_dismissed
            else "Descartados ocultos."
        )

    def _toggle_waiting(self) -> None:
        self.show_waiting = not self.show_waiting
        self.refresh_data()
        self._persist_state()
        self.status_msg = (
            "Mostrando también tareas En espera (v oculta las futuras)."
            if self.show_waiting
            else "Tareas En espera futuras ocultas (seguimientos vencidos visibles)."
        )

    def _set_item_state(self, state: str) -> None:
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        if self.db.set_user_state(it["id"], state):
            self.undo_stack.append(("item", it["id"], it["user_state"]))
            self.undo_stack = self.undo_stack[-20:]
            verb = {
                "starred": "marcado ★",
                "approved": "aprobado",
                "applied": "aplicado/respondido",
                "dismissed": "descartado",
                "new": "de vuelta a nuevo",
            }.get(state, state)
            self.status_msg = f"#{it['id']} {verb}   (U deshace)"
        self.refresh_data()

    def _copy_url(self) -> None:
        it = self.current_item()
        if it and it.get("url"):
            self.status_msg = _try_open_url(it["url"])
        else:
            self.status_msg = "Esta fila no tiene URL."

    def _assign_project(self) -> None:
        """`c`: fija a mano el proyecto de un ítem del CRM (pared de fuego)."""
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        current = self.item_project(it)
        prompt = (
            f"Proyecto de #{it['id']} [b=bteb · a=aperto · m=ambos · s=sector · x=auto] "
            f"(ahora: {projmod.badge(current)})"
        )
        choice = self.prompt_input(self._stdscr, prompt)
        if choice is None:
            self.status_msg = "Clasificación cancelada."
            return
        mapping = {"b": "bteb", "a": "aperto", "m": "both", "s": projmod.NONE_OF, "x": ""}
        key = choice.strip().lower()[:1]
        if key not in mapping:
            self.status_msg = "Sin cambios (usa b, a, m, s o x)."
            return
        self.db.set_item_project(int(it["id"]), mapping[key])
        self.item_projects.pop(int(it["id"]), None)
        self.refresh_data()
        self.status_msg = f"#{it['id']} → {projmod.badge(self.item_project(it))} (marca manual)."

    def _tick_today(self) -> None:
        it = self.current_item()
        path = (self.today_page or {}).get("path") or ""
        if not it or not path:
            self.status_msg = "No hay página TODO para marcar."
            return
        res = todaymod.toggle(path, int(it["id"]))
        if res.get("ok"):
            extra = ""
            if res.get("done"):
                src = str(it.get("source") or "").strip()
                kw = _task_keywords({"title": it.get("title") or ""})
                matches = []
                for t in self.db.list_tasks(status="open"):
                    tkw = _task_keywords(t)
                    notes_s = t.get("notes") or ""
                    if len(src) >= 12 and src in notes_s and (src.startswith("http") or (kw & tkw)):
                        matches.append(t)
                    elif len(kw) >= 2 and len(kw & tkw) >= min(3, len(kw)):
                        matches.append(t)
                if len(matches) == 1 and self.db.complete_task(int(matches[0]["id"])):
                    tid = int(matches[0]["id"])
                    self.undo_stack.append(("task", tid, "open"))
                    self.undo_stack = self.undo_stack[-20:]
                    self.refresh_data()
                    extra = f" · T#{tid} cerrada"
            self.status_msg = (
                f"{'Marcada' if res['done'] else 'Reabierta'}: {res['title'][:60]}"
                f"   (anotado en ## Registro{extra})"
            )
            self._load_today()
        else:
            self.status_msg = f"Error al marcar: {res.get('error')}"

    def _annotate_today(self) -> None:
        path = (self.today_page or {}).get("path") or ""
        if not path:
            self.status_msg = "No hay página TODO para anotar."
            return
        text = self.prompt_input(self._stdscr, "Anotar en Hoy (Enter guarda · ESC cancela)", "")
        if text is None:
            self.status_msg = "Anotación cancelada."
            return
        res = todaymod.add_note(path, text, author=_author())
        if res.get("ok"):
            self._load_today()
            self.status_msg = "Nota añadida en ## Registro."
        else:
            self.status_msg = f"No se pudo anotar: {res.get('error')}"

    def _reload_today(self) -> None:
        self._load_today()
        self.status_msg = f"Página TODO recargada ({len(self.today_entries)} filas)."

    def _new_task_dialog(self, prefill: tuple[str, str, str, str] | None = None) -> None:
        stdscr = self._stdscr
        def_title, def_proj, def_due, def_notes = prefill or (
            "",
            projmod.PROJECT_LABELS.get(self.project_scope or "", "Aperto"),
            "",
            "",
        )
        title = self.prompt_input(stdscr, "Título nueva tarea", def_title)
        if not title:
            self.status_msg = "Cancelado."
            return
        project = self.prompt_input(stdscr, "Proyecto (BTEB · Aperto · AFAM · General)", def_proj) or "General"
        due = self.prompt_input(stdscr, "Fecha límite YYYY-MM-DD (opcional)", def_due) or ""
        notes = self.prompt_input(stdscr, "Destino: ruta handoff / URL (opcional, enter omite)", def_notes) or ""
        tid = self.db.add_task(title, project=project, due_date=due, notes=notes)
        self.refresh_data()
        self.switch_tab(TABS.index("tasks"))
        self.status_msg = f"Añadida tarea T#{tid}: {title}"

    def _promote_to_task(self) -> None:
        """`T`: crear una tarea en 6:Tareas pre-rellenada con la fila actual."""
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        if self.tab == "mail":
            proj = str(it.get("location") or "General")
            prefill = (str(it.get("title") or ""), proj, str(it.get("deadline_at") or ""), str(it.get("url") or ""))
        elif self.tab == "academic":
            due = str(it.get("ai_deadline") or it.get("deadline_at") or "")
            prefill = (str(it.get("title") or ""), "AFAM", due, str(it.get("url") or ""))
        elif self.tab in AGENCY_TABS:
            proj = "BTEB" if self.tab == "bteb" else "Aperto"
            due = str(it.get("ai_deadline") or it.get("deadline_at") or "")
            prefill = (str(it.get("title") or ""), proj, due, str(it.get("url") or ""))
        elif self.tab == "brain":
            path = str((self.brain_page or {}).get("path") or "TASKS.md")
            prefill = (
                str(it.get("plain") or it.get("text") or ""),
                str(it.get("project") or "General"),
                "",
                f"{path}:{it.get('line') or ''}",
            )
        elif self.tab == "today":
            prefill = (
                str(it.get("title") or ""),
                str(it.get("project") or "General"),
                str(it.get("due") or ""),
                str(it.get("source") or ""),
            )
        else:
            prefill = (str(it.get("title") or ""), "General", "", "")
        self._new_task_dialog(prefill=prefill)

    def _edit_selected_task(self) -> None:
        it = self.current_item()
        if it:
            self._task_brief(self._stdscr, it)

    def _park_task(self) -> None:
        self._toggle_wait_task(self._stdscr)

    def _reopen_task(self) -> None:
        it = self.current_item()
        if it and it.get("status") == "waiting":
            self._toggle_wait_task(self._stdscr)

    def _complete_task(self) -> None:
        it = self.current_item()
        if it and self.db.complete_task(it["id"]):
            self.undo_stack.append(("task", it["id"], "open"))
            self.undo_stack = self.undo_stack[-20:]
            self.status_msg = f"Completada T#{it['id']}   (U deshace)"
            self.refresh_data()

    def _cycle_brain_filter(self) -> None:
        self.brain_filter_idx = (self.brain_filter_idx + 1) % len(BRAIN_FILTERS)
        self._load_brain_tasks()
        self.status_msg = f"TASKS.md: {BRAIN_FILTER_LABELS[self.brain_filt]} ({len(self.brain_entries)} ítem(s))."

    def _reload_brain_tasks(self) -> None:
        self._load_brain_tasks()
        self.status_msg = f"TASKS.md releído: {len(self.brain_entries)} ítem(s) abiertos."

    def _complete_brain_task(self) -> None:
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        res = brainmod.complete(self.cfg.get("brain_shared_dir", ""), int(it["line"]))
        if res.get("ok"):
            self.undo_stack.append(("brain", int(it["line"]), str(it.get("text") or "")))
            self._load_brain_tasks()
            self.status_msg = f"Hecha (línea {res['line']}): {res['text'][:60]} … marcada [x] en TASKS.md"
        else:
            self.status_msg = f"No se pudo marcar: {res.get('error')}"

    def _annotate_task(self) -> None:
        """`a` en Tareas: comentar sin reescribir la tarea.

        `notes` guarda el destino (una ruta/URL) y se sobreescribe al editar; una
        anotación va a `task_notes`, es append-only y lleva autor y fecha.
        """
        it = self.current_item()
        if not it:
            self.status_msg = "Ninguna tarea seleccionada."
            return
        tid = int(it["id"])
        text = self.prompt_input(
            self._stdscr, f"Anotar T#{tid} (Enter guarda · ESC cancela)", ""
        )
        if text is None:
            self.status_msg = "Anotación cancelada."
            return
        if not text.strip():
            self.status_msg = "Anotación vacía: no se guardó nada."
            return
        nid = self.db.add_task_note(tid, text, author=_author())
        if nid:
            self.status_msg = f"Anotado en T#{tid} (#{nid}) · queda en el historial, no borra nada."
            self.refresh_data()
        else:
            self.status_msg = "No se pudo guardar la anotación."

    def _annotate_brain_task(self) -> None:
        """`a` en Brain: deja una nota bajo el ítem de TASKS.md.

        Escribe una línea indentada y nada más: el texto del ítem, su marca y las
        líneas de otros agentes quedan intactas.
        """
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        text = self.prompt_input(
            self._stdscr,
            f"Nota bajo la línea {it['line']} (Enter guarda · ESC cancela)",
            "",
        )
        if text is None:
            self.status_msg = "Anotación cancelada."
            return
        res = brainmod.annotate(
            self.cfg.get("brain_shared_dir", ""),
            int(it["line"]),
            text,
            author=f"ho tui · {_author()}",
        )
        if res.get("ok"):
            self._load_brain_tasks()
            self.status_msg = f"Nota añadida en la línea {res['at']} de TASKS.md: {res['text'][:50]} …"
        else:
            self.status_msg = f"No se pudo anotar: {res.get('error')}"

    def _assign_task_project(self) -> None:
        """`c` en Tareas: la tarea pasa a BTEB / Aperto / ambos."""
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        current = str(it.get("project") or "General")
        choice = self.prompt_input(
            self._stdscr,
            f"Proyecto de T#{it['id']} [b=BTEB · a=Aperto · m=ambos] (ahora: {current})",
        )
        if choice is None:
            self.status_msg = "Sin cambios."
            return
        target = {"b": "BTEB", "a": "Aperto", "m": "BTEB+Aperto"}.get(choice.strip().lower()[:1])
        if not target:
            self.status_msg = "Sin cambios (usa b, a o m)."
            return
        if self.db.update_task(int(it["id"]), project=target):
            self.refresh_data()
            self.status_msg = f"T#{it['id']} → {target}."
        else:
            self.status_msg = "No se pudo actualizar la tarea."

    def _assign_spine_project(self) -> None:
        """`c` en Espina: mover la entidad de proyecto (pasa por el cortafuegos)."""
        it = self.current_item()
        if not it:
            self.status_msg = "Nada seleccionado."
            return
        current = str(it.get("project") or "")
        choice = self.prompt_input(
            self._stdscr,
            f"Proyecto de {it.get('uid')} [b=BTEB · a=Aperto · f=AFAM] (ahora: {current})",
        )
        if choice is None:
            self.status_msg = "Sin cambios."
            return
        target = {"b": "bteb", "a": "aperto", "f": "afam"}.get(choice.strip().lower()[:1])
        if not target or target == current:
            self.status_msg = "Sin cambios."
            return
        path = self._office_db_file()
        if not path.is_file():
            self.status_msg = "No hay espina (office.db) en esta máquina."
            return
        try:
            conn = odb.connect(str(path))
            try:
                odb.enqueue_op(
                    conn,
                    project=current or target,
                    action="set_project",
                    target_uid=str(it.get("uid") or ""),
                    args={"target_project": target},
                )
                result = odb.apply_pending_ops(conn)
            finally:
                conn.close()
        except Exception as exc:  # noqa: BLE001 — el cortafuegos y el escritor nunca deben tumbar el cockpit
            self.status_msg = f"Espina: {type(exc).__name__}: {exc}"
            return
        self.refresh_data()
        if result.get("rejected"):
            self.status_msg = (
                f"Cortafuegos: BTEB ↔ Aperto están aislados — la entidad sigue en {current}."
            )
        elif result.get("applied"):
            self.status_msg = f"{it.get('uid')} → {target}."
        else:
            self.status_msg = f"Espina: sin cambios ({result})."

    def _snapshot_repos(self) -> None:
        snap = write_repo_snapshot(self.cfg)
        self.refresh_data()
        self.status_msg = f"Snapshot guardado: {snap['captured']} repo(s) → {Path(snap['snapshot_path']).name}"

    def _refresh_dev(self) -> None:
        self.refresh_data(check_gw=True, force_dev=True)
        self.status_msg = "Refrescado estado de servidor, repos git y noticias."

    # --------------------------------------------------------- propuestas `L`
    def _open_proposals_modal(self) -> None:
        """`L`: revisar propuestas pendientes del libro de aprendizaje."""
        path = self._office_db_file()
        rows: list[dict[str, Any]] = []
        if path.is_file():
            try:
                conn = odb.connect(str(path))
                try:
                    rows = [
                        dict(r)
                        for r in conn.execute(
                            "SELECT * FROM proposals WHERE verdict = 'pending' ORDER BY id DESC LIMIT 50"
                        ).fetchall()
                    ]
                finally:
                    conn.close()
            except Exception as exc:  # noqa: BLE001
                self.status_msg = f"Propuestas: {exc}"
                return
        self.modal_kind = "proposals"
        self.modal_title = f"PROPUESTAS PENDIENTES ({len(rows)})"
        self.modal_actions = rows
        self.modal_idx = 0
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = ""
        self.modal_lines = self._proposals_lines()
        self.status_msg = f"{len(rows)} propuesta(s) pendiente(s)."

    def _proposals_lines(self) -> list[tuple[str, int]]:
        lines: list[tuple[str, int]] = []
        if not self.modal_actions:
            lines.append(("No hay propuestas pendientes en el libro de aprendizaje.", _attr(2, bold=True)))
            self.modal_sel_line = 0
            return lines
        selected_line = 0
        for idx, prop in enumerate(self.modal_actions):
            selected = idx == self.modal_idx
            if selected:
                selected_line = len(lines)
            marker = "▸" if selected else " "
            proj = str(prop.get("project") or "personal")
            kind = str(prop.get("kind") or "")
            subj = str(prop.get("subject") or "")[:54]
            head = f" {marker} [{proj}] {kind:<8s} {subj}"
            attr = _attr(6, bold=True) if selected else 0
            lines.append((head, attr))
            detail = str(prop.get("notes") or prop.get("original") or "").splitlines()[0][:80]
            if detail:
                lines.append((f"     {detail}", _attr(8)))
        self.modal_sel_line = selected_line
        return lines

    def _approve_proposal(self, prop: dict[str, Any]) -> None:
        from . import learn as learnmod
        from . import project_cmd as pcmd

        path = self._office_db_file()
        conn = odb.connect(str(path))
        try:
            who = _author()
            if prop.get("kind") == "classify":
                meta = pcmd._classification_of(prop)
                if meta:
                    self.db.set_item_project(int(meta["item_id"]), meta["project"])
                    learnmod.review(
                        conn,
                        ref=prop["uid"],
                        verdict="edited",
                        final=f"proyecto: {projmod.badge(meta['project'])}",
                        reason=meta.get("reason", ""),
                        reviewer=who,
                    )
                else:
                    learnmod.review(conn, ref=prop["uid"], verdict="approved", reviewer=who)
            else:
                learnmod.review(conn, ref=prop["uid"], verdict="approved", reviewer=who)
        finally:
            conn.close()
        self.refresh_data()
        self._open_proposals_modal()
        self.status_msg = f"Aprobada propuesta {prop['uid']}."

    def _reject_proposal(self, stdscr: Any, prop: dict[str, Any]) -> None:
        from . import learn as learnmod

        reason = self.prompt_input(stdscr, f"Motivo rechazo {prop['uid']} (opcional)", "")
        if reason is None:
            self.status_msg = "Rechazo cancelado."
            return
        path = self._office_db_file()
        conn = odb.connect(str(path))
        try:
            learnmod.review(
                conn,
                ref=prop["uid"],
                verdict="rejected",
                reason=reason or "rechazada en cockpit",
                reviewer=_author(),
            )
        finally:
            conn.close()
        self.refresh_data()
        self._open_proposals_modal()
        self.status_msg = f"Rechazada propuesta {prop['uid']}."

    # ------------------------------------------------------------- menú `M`
    def _open_menu_modal(self) -> None:
        """`M`: todas las funciones disponibles en esta vista, agrupadas."""
        order = {"Siempre": 0, "Vista": 1, "Revisar": 2, "Hoy": 3, "Tareas": 4, "Sistema": 5}
        actions = sorted(
            (a for a in self._actions() if self.tab in a["tabs"]),
            key=lambda a: (order.get(a["group"], 9), a["label"]),
        )
        if not actions:
            self.status_msg = "Sin funciones para esta vista."
            return
        self.modal_kind = "menu"
        self.modal_title = f"FUNCIONES · {TAB_LABELS[self.tab]}"
        self.modal_actions = actions
        self.modal_idx = 0
        self.modal_scroll = 0
        self.modal_urls = []
        self.modal_copy_text = ""
        self.modal_lines = []

    def _menu_lines(self) -> list[tuple[str, int]]:
        lines: list[tuple[str, int]] = []
        group = ""
        selected_line = 0
        for idx, action in enumerate(self.modal_actions):
            if action["group"] != group:
                group = action["group"]
                if lines:
                    lines.append(("", 0))
                lines.append((f"── {group.upper()} ", _attr(3, bold=True)))
            selected = idx == self.modal_idx
            if selected:
                selected_line = len(lines)
            key = str(action["key"])
            marker = "▸" if selected else " "
            body = f" {marker} {key:<5s} {action['label']:<22s}"
            hint = action.get("hint") or ""
            attr = _attr(6, bold=True) if selected else 0
            lines.append((f"{body}{'· ' + hint if hint else ''}", attr))
        lines.append(("", 0))
        lines.append(("  j/k mover · enter ejecuta · esc cierra", _attr(8)))
        self.modal_sel_line = selected_line
        return lines

    def _draw_keybar(self, stdscr: Any, y: int, width: int) -> None:
        """Barra contextual: primero lo que vale solo en esta vista, luego lo global.

        Los modales (M, q) se reservan a la derecha para que nunca se corten.
        """
        _safe_add(stdscr, y, 0, " " * (width - 1), _attr(7))
        actions = self._actions()
        tab_specific = [
            a for a in actions
            if a["bar"] and self.tab in a["bar_tabs"] and a["tabs"] != TABS
        ]
        universal = [
            a for a in actions
            if a["bar"] and self.tab in a["bar_tabs"] and a["tabs"] == TABS
        ]
        segments: list[tuple[str, str]] = []
        segments += [(str(a["key"]), str(a["label"])) for a in tab_specific[:5]]
        segments += [(str(a["key"]), str(a["label"])) for a in universal[:4]]
        tail = [("M", "Todas"), ("q", "Salir")]
        reserve = sum(len(f" {k}:{lbl} " ) + 1 for k, lbl in tail)
        x = 1
        for key, label in segments:
            pair = f" {key}:{label} "
            if x + len(pair) + reserve >= width - 1:
                break
            _safe_add(stdscr, y, x, f" {key}:", _attr(12, bold=True))
            x += len(key) + 2
            _safe_add(stdscr, y, x, f"{label} ", _attr(7))
            x += len(label) + 1
            if x < width - 4:
                _safe_add(stdscr, y, x, "·", _attr(8, dim=True))
                x += 2
        for key, label in tail:
            pair = f" {key}:{label} "
            if x + len(pair) >= width:
                break
            _safe_add(stdscr, y, x, f" {key}:", _attr(12, bold=True))
            x += len(key) + 2
            _safe_add(stdscr, y, x, f"{label} ", _attr(7))
            x += len(label) + 1

    def _handle_modal_key(self, ch: Any, stdscr: Any) -> None:
        if self.modal_kind == "proposals":
            if ch in (curses.KEY_DOWN, "j"):
                if self.modal_actions:
                    self.modal_idx = min(len(self.modal_actions) - 1, self.modal_idx + 1)
            elif ch in (curses.KEY_UP, "k"):
                self.modal_idx = max(0, self.modal_idx - 1)
            elif ch in ("a", "\n", "\r", curses.KEY_ENTER) and self.modal_actions:
                self._approve_proposal(self.modal_actions[self.modal_idx])
            elif ch == "d" and self.modal_actions:
                self._reject_proposal(stdscr, self.modal_actions[self.modal_idx])
            elif ch in ("\x1b", "q", "Q", "L"):
                self._close_modal()
            return

        if self.modal_kind == "menu":
            if ch in (curses.KEY_DOWN, "j"):
                self.modal_idx = min(len(self.modal_actions) - 1, self.modal_idx + 1)
            elif ch in (curses.KEY_UP, "k"):
                self.modal_idx = max(0, self.modal_idx - 1)
            elif ch in ("\n", "\r", curses.KEY_ENTER, " "):
                action = self.modal_actions[self.modal_idx] if self.modal_actions else None
                self._close_modal()
                if action:
                    action["fn"]()
            elif ch in ("\x1b", "q", "Q", "M"):
                self._close_modal()
            return

        if ch in (curses.KEY_DOWN, "j"):
            self.modal_scroll += 1
        elif ch in (curses.KEY_UP, "k"):
            self.modal_scroll = max(0, self.modal_scroll - 1)
        elif ch in ("]", curses.KEY_NPAGE):
            self.modal_scroll += 8
        elif ch in ("[", curses.KEY_PPAGE):
            self.modal_scroll = max(0, self.modal_scroll - 8)
        elif ch == "c" and self.modal_copy_text:
            _osc52_copy(self.modal_copy_text)
            self.status_msg = "Contenido copiado al portapapeles."
        elif ch == "o" and self.modal_urls:
            target = self.modal_urls[0]
            if self.modal_kind == "newsletter":
                self._close_modal()
                self.draw(stdscr)
                self._with_terminal(stdscr, lambda: subprocess.call([*_editor_command(self.cfg), target]))
                self.status_msg = "De vuelta en el cockpit"
            else:
                self.status_msg = _try_open_url(target)
        elif ch == "r" and self.modal_kind == "newsletter":
            self._open_newsletter_modal(regenerate=True)
        elif isinstance(ch, str) and ch in "123456789" and self.modal_urls:
            idx_u = int(ch) - 1
            if idx_u < len(self.modal_urls):
                self.status_msg = _try_open_url(self.modal_urls[idx_u])
        elif ch == "C" and self.modal_kind == "chat":
            self._open_chat_modal(stdscr, ask_now=True)
        elif ch == "F" and self.modal_kind == "docs":
            self._open_doc_search_modal(stdscr)
        elif ch in ("\x1b", " ", "\n", "\r", "q", "Q", "D", "K", "N"):
            self._close_modal()

    def run(self, stdscr: Any) -> None:
        _curs_set(0)
        curses.mousemask(0)  # Never enable mouse reporting (Ghostty sleep-leak safety)
        stdscr.keypad(True)
        self.init_colors()
        self._stdscr = stdscr
        try:
            while True:
                self._stdscr = stdscr
                self.draw(stdscr)
                try:
                    ch = stdscr.get_wch()
                except KeyboardInterrupt:
                    break
                except curses.error:
                    continue

                if ch == curses.KEY_RESIZE:
                    try:
                        curses.update_lines_cols()
                    except (curses.error, AttributeError):
                        pass
                    continue
                if ch == "\x0c":  # Ctrl-L: force a full repaint (recovers a mangled screen)
                    stdscr.clear()
                    stdscr.redrawwin()
                    continue

                if self.modal_title:
                    self._handle_modal_key(ch, stdscr)
                    continue

                if ch in ("q", "Q"):
                    break
                if ch == "\t":
                    self.switch_tab(self.tab_idx + 1)
                    continue
                if isinstance(ch, str) and len(ch) == 1 and ch in "123456789":
                    self.switch_tab(int(ch) - 1)
                    continue
                if ch in (curses.KEY_DOWN, "j"):
                    self.move_selection(1)
                    continue
                if ch in (curses.KEY_UP, "k"):
                    self.move_selection(-1)
                    continue
                if ch in ("]", curses.KEY_NPAGE):
                    self.preview_scroll += 5
                    continue
                if ch in ("[", curses.KEY_PPAGE):
                    self.preview_scroll = max(0, self.preview_scroll - 5)
                    continue
                if ch == "\x15":  # Ctrl-U limpia la búsqueda
                    if self.query:
                        self.query = ""
                        self.refresh_data()
                        self._persist_state()
                        self.status_msg = "Búsqueda limpia."
                    continue
                action = self._action_for(ch)
                if action is not None:
                    action["fn"]()
                    continue
                if self.tab == "tasks" and ch == "d":
                    self.status_msg = "En Tareas pulsa x para completar o w para aparcar en En espera."
        finally:
            self._persist_state()


def launch_tui(cfg: dict[str, Any], db: Database) -> int:
    locale.setlocale(locale.LC_ALL, "")
    app = HomeOfficeTUI(cfg, db)
    curses.wrapper(app.run)
    return 0
