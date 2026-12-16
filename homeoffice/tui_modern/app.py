"""TUIOS-style Textual cockpit application for HomeOffice Assistant."""

from __future__ import annotations

import asyncio
import base64
import getpass
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from datetime import date, datetime
from pathlib import Path
from typing import Any, Callable

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import DataTable, Input, Markdown, Static, TextArea

from .. import mail as mailmod
from .. import agency_projects as agproj
from .. import panes
from .. import projects as projmod
from .client import APIError, HomeOfficeAPI, local_brain_shared, map_remote_brain_path
from .commands import HomeOfficeCommandProvider
from .modals import (
    ChatModal,
    PiConsoleModal,
    QuickModal,
    ClassifyModal,
    ContactsModal,
    DocSearchModal,
    DoctorModal,
    FileViewerModal,
    HelpModal,
    NewsletterModal,
    NoteModal,
    TaskFormModal,
    WaitModal,
    WorkspacesModal,
)
from .terminal import PiTerminal
from .widgets import ActionChip, CompactTab, RailItem, WidgetClicked

TABS = ("news", "today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain")
TAB_LABELS = {
    "news": "0:Noticias",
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
TAB_SHORT = {
    "news": "0 Noticias",
    "today": "1 Hoy",
    "mail": "2 Correo",
    "academic": "3 AFAM",
    "bteb": "4 BTEB",
    "aperto": "5 Aperto",
    "tasks": "6 Tareas",
    "spine": "7 Espina",
    "dev": "8 Dev",
    "brain": "9 Brain",
}
PROJECT_TABS = ("bteb", "aperto")
DESK_TABS = ("mail", "academic", "bteb", "aperto")
AGENCY_TABS = ("bteb", "aperto")
FILTERS = ("top", "all", "starred")
FILTER_LABELS = {"top": "Top", "all": "Todos", "starred": "Marcados"}
NEWS_FILTERS = ("all", "yesterday", "projects", "mail", "ragu")
NEWS_FILTER_LABELS = {
    "all": "Todo",
    "yesterday": "Ayer",
    "projects": "Proyectos",
    "mail": "Correo",
    "ragu": "ragu",
}
MAIL_FILTERS = ("all", "top", "starred")
MAIL_FILTER_LABELS = {"all": "Todos", "top": "Prioritarios", "starred": "Marcados"}
BTEB_WS_FILTERS = ("projects", "recent", "tasks", "mail", "shared", "radar", "all")
AP_AFAM_WS_FILTERS = ("projects", "recent", "tasks", "mail", "radar", "all")
WS_FILTER_LABELS = {
    "projects": "Proyectos",
    "recent": "Trabajo reciente",
    "all": "Todo",
    "tasks": "Tareas",
    "mail": "Correo",
    "shared": "Johann",
    "radar": "Radar",
}
SORTS = ("smart", "deadline", "newest", "score")
SORT_LABELS = {"smart": "Relevancia", "deadline": "Plazo", "newest": "Recientes", "score": "Puntuación"}
# Compact labels for the narrow sidebar rail (hotkey + 15 cols max).
SORT_SHORT = {"smart": "Smart", "deadline": "Plazo", "newest": "Nuevo", "score": "Score"}
NEWS_FILTER_SHORT = {"all": "Todo", "yesterday": "Ayer", "projects": "Proy", "mail": "Correo", "ragu": "ragu"}
MAIL_FILTER_SHORT = {"all": "Todos", "top": "Prio", "starred": "★"}
WS_FILTER_SHORT = {
    "projects": "Proy",
    "recent": "Reciente",
    "all": "Todo",
    "tasks": "Tareas",
    "mail": "Correo",
    "shared": "Johann",
    "radar": "Radar",
}
SPINE_FILTER_SHORT = {"active": "Activa", "task": "Tareas", "lead": "Leads", "title": "Títulos", "document": "Docs"}
DEV_FILTER_SHORT = {"all": "Todo", "server": "Serv", "repo": "Repos", "news": "News"}
BRAIN_FILTER_SHORT = {"all": "Abierto", "stale": ">14d"}
FILTER_SHORT = {"top": "Top", "all": "Todos", "starred": "★"}
RAIL_CONTEXT_ACTIONS = (
    "open",
    "star",
    "read",
    "done",
    "dismiss",
    "wait",
    "note",
    "proj",
    "edit",
    "pi",
    "search",
    "filter",
    "sort",
    "hidden",
    "reload",
)
SCOPE_TAB = {"bteb": "bteb", "aperto": "aperto", "academic": "afam"}
SPINE_FILTERS = ("active", "task", "lead", "title", "document")
SPINE_FILTER_LABELS = {
    "active": "Cola activa",
    "task": "Tareas",
    "lead": "Oportunidades",
    "title": "Títulos AFAM",
    "document": "Documentos",
}
DEV_FILTERS = ("all", "server", "repo", "news")
DEV_FILTER_LABELS = {"all": "Todo", "server": "Servidores", "repo": "Repos", "news": "Noticias"}
BRAIN_FILTERS = ("all", "stale")
BRAIN_FILTER_LABELS = {"all": "Todo abierto", "stale": ">14 días"}
PRIO_RANK = {"urgent": 3, "high": 2, "normal": 1, "low": 0}


def _rail_label(hotkey: str, label: str) -> Text:
    return Text.assemble((f"{hotkey}  ", "bold #5eead4"), label)


def _author() -> str:
    try:
        user = getpass.getuser()
    except Exception:  # noqa: BLE001
        user = "homeoffice"
    host = (socket.gethostname() or "").split(".")[0]
    return f"{user}@{host}" if host else user


def _copy_clipboard(text: str) -> None:
    if not text:
        return
    if sys.platform == "darwin" and shutil.which("pbcopy"):
        try:
            subprocess.run(["pbcopy"], input=text, text=True, check=False, timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass
    b64 = base64.b64encode(text.encode("utf-8")).decode("ascii")
    seq = f"\033]52;c;{b64}\a"
    try:
        with open("/dev/tty", "w", encoding="ascii", errors="ignore") as tty:
            tty.write(seq)
            tty.flush()
    except OSError:
        pass


def _state_file() -> Path | None:
    if os.environ.get("HOMEOFFICE_TUI_NO_STATE"):
        return None
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    host = (socket.gethostname() or "host").split(".")[0]
    return Path(base) / "homeoffice" / f"tui-modern-{host}.json"


def _days_until(date_str: str) -> int | None:
    if not date_str or len(date_str) < 10:
        return None
    try:
        return (date.fromisoformat(date_str[:10]) - date.today()).days
    except ValueError:
        return None


def _deadline_short(item: dict[str, Any]) -> str:
    d = str(item.get("ai_deadline") or item.get("deadline_at") or "").strip()
    if not d:
        return ""
    days = _days_until(d)
    if days is None:
        return d[:10]
    if days < 0:
        return f"exp{-days}d"
    if days == 0:
        return "HOY"
    return f"{days}d"


def _trunc(text: Any, width: int) -> str:
    s = " ".join(str(text or "").split())
    if width <= 1:
        return s[: max(0, width)]
    if len(s) <= width:
        return s
    return s[: width - 1].rstrip() + "…"


def _clean_bullet(raw: Any) -> str:
    s = str(raw or "").strip()
    while s.startswith(("- ", "* ", "• ", "▪ ")):
        s = s[2:].strip()
    return s


def _short_proj(raw: Any) -> str:
    s = str(raw or "").strip()
    low = s.lower()
    if not low:
        return "—"
    if "bteb" in low and "aperto" in low:
        return "Ambos"
    if "bteb" in low:
        return "BTEB"
    if "aperto" in low:
        return "Aperto"
    if "afam" in low:
        return "AFAM"
    if "correo" in low or "mail" in low:
        return "Correo"
    if "personal" in low or "privat" in low:
        return "Pers."
    if "homeoffice" in low:
        return "Office"
    if "homecloud" in low:
        return "Cloud"
    if "newsletter" in low:
        return "News"
    if "sonate" in low:
        return "Sonate"
    if "general" in low:
        return "Gen."
    return _trunc(s, 6)


def _proj_cell(raw: Any) -> Text:
    label = _short_proj(raw)
    low = label.lower()
    if low == "bteb":
        return Text(label, style="bold #f9e2af")
    if low == "aperto":
        return Text(label, style="bold #cba6f7")
    if low == "afam":
        return Text(label, style="bold #89dceb")
    if low == "ambos":
        return Text(label, style="bold #5eead4")
    if low == "correo":
        return Text(label, style="#94e2d5")
    return Text(label, style="#a6adc8")


def _is_top_item(it: dict[str, Any]) -> bool:
    if it.get("ai_status") == "done" and it.get("ai_score") is not None:
        return int(it["ai_score"]) >= 60
    return it.get("rule_priority") in ("urgent", "high")


def _kind_cell(kind: str) -> Text:
    k = kind.upper()
    if k == "TAREA":
        return Text("TAREA", style="bold #5eead4")
    if k == "CORREO":
        return Text("CORREO", style="bold #f9e2af")
    if k == "JOHANN":
        return Text("JOHANN", style="bold #fab387")
    if k == "ESTADO":
        return Text("ESTADO", style="bold #89dceb")
    if k == "PROYECTO":
        return Text("PROY", style="bold #89dceb")
    if k == "RECIENTE":
        return Text("RECIEN", style="bold #94e2d5")
    if k == "RADAR":
        return Text("RADAR", style="#a6adc8")
    return Text(k[:6], style="#bac2de")


def _sort_mail_items(items: list[dict[str, Any]], sort_mode: str) -> list[dict[str, Any]]:
    if sort_mode != "smart":
        return _sort_items(items, sort_mode)

    def _is_unread(it: dict[str, Any]) -> bool:
        kws = it.get("matched_keywords") or []
        if isinstance(kws, str):
            kws = [kws]
        return "unread" in kws or str(it.get("title") or "").startswith("RESPONDER")

    return sorted(
        items,
        key=lambda x: (
            0 if _is_unread(x) else 1,
            0 if x.get("user_state") == "starred" else 1,
            -PRIO_RANK.get(str(x.get("rule_priority") or ""), 0),
            -(int(str(x.get("published_at") or "0000-00-00")[:10].replace("-", "") or 0)),
            -int(x.get("id") or 0),
        ),
    )


def _sort_items(items: list[dict[str, Any]], sort_mode: str) -> list[dict[str, Any]]:
    if sort_mode == "deadline":
        return sorted(
            items,
            key=lambda x: (
                0 if (x.get("ai_deadline") or x.get("deadline_at")) else 1,
                str(x.get("ai_deadline") or x.get("deadline_at") or "9999-99-99"),
                -(int(x["ai_score"]) if x.get("ai_score") is not None else -1),
            ),
        )
    if sort_mode == "newest":
        return sorted(items, key=lambda x: (-int(x.get("id") or 0),))
    if sort_mode == "score":
        return sorted(
            items,
            key=lambda x: (
                -(int(x["ai_score"]) if x.get("ai_score") is not None else -1),
                -PRIO_RANK.get(str(x.get("rule_priority") or ""), 0),
                -int(x.get("id") or 0),
            ),
        )
    return sorted(
        items,
        key=lambda x: (
            0 if x.get("user_state") == "starred" else (1 if x.get("user_state") == "approved" else 2),
            -PRIO_RANK.get(str(x.get("rule_priority") or ""), 0),
            -(int(x["ai_score"]) if x.get("ai_score") is not None else -1),
            -int(x.get("id") or 0),
        ),
    )


def _matches_query(row: dict[str, Any], query: str) -> bool:
    q = query.strip().lower()
    if not q:
        return True
    blob = " ".join(
        str(row.get(k) or "")
        for k in (
            "title",
            "institution",
            "location",
            "source",
            "ai_summary",
            "ai_next_action",
            "project",
            "notes",
            "waiting_on",
            "uid",
            "kind",
            "summary",
            "badge",
            "section",
            "plain",
            "text",
        )
    ).lower()
    return q in blob


def _agent_context_dir(
    tab: str,
    item: dict[str, Any],
    targets: list[dict[str, str]],
    *,
    view: dict[str, Any] | None = None,
) -> Path:
    """Write the complete screen+row context pi will read in its pane."""
    base = Path(os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state"))
    ident = str(item.get("uid") or item.get("id") or item.get("line") or "row")
    slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", f"{tab}-{ident}")[:64]
    work_dir = base / "homeoffice" / "agent" / slug
    work_dir.mkdir(parents=True, exist_ok=True)
    title = str(item.get("title") or item.get("plain") or item.get("text") or item.get("subject") or "Fila")
    proj = str(item.get("project") or item.get("classified_project") or "")
    due = str(item.get("due_date") or item.get("due") or item.get("ai_deadline") or item.get("deadline_at") or "—")
    target_lines = "\n".join(f"- [{t.get('kind')}] {t.get('value')}" for t in targets) or "- (sin destino adjunto)"
    note_rows = item.get("task_notes") or item.get("notes_full") or []
    if isinstance(note_rows, list) and note_rows:
        notes_lines = "\n".join(
            f"- `{str(n.get('created_at') or '')[:16].replace('T', ' ')}` "
            f"**{n.get('author') or '—'}**: {n.get('body') or ''}"
            for n in note_rows
        )
    else:
        notes_lines = "- (sin anotaciones todavía)"
    plan_text = str(item.get("work_plan") or item.get("plan") or "").strip()
    plan_block = plan_text if plan_text else "- (sin plan escrito todavía)"
    tab_label = TAB_LABELS.get(tab, tab)
    view = view or {}
    visible_rows = view.get("visible_rows") or []
    visible_summary = "\n".join(
        f"- {i + 1}. {r}" for i, r in enumerate(visible_rows[:60])
    ) or "- (lista vacía)"
    api_url = os.environ.get("HOMEOFFICE_API_URL", "http://127.0.0.1:4003")
    brain = Path(os.environ.get("ANTIGRAVITY_BRAIN", "")) if os.environ.get("ANTIGRAVITY_BRAIN") else None
    if brain is None:
        for cand in (
            Path.home() / "Antigravity_Brain",
            Path.home() / "Desktop" / "Antigravity_Brain",
        ):
            if (cand / "SHARED").is_dir():
                brain = cand
                break
    brain_hint = str(brain / "SHARED") if brain else "SHARED/ del Antigravity Brain"
    raw_json = json.dumps(item, ensure_ascii=False, indent=2, default=str)
    view_json = json.dumps(
        {
            "tab": tab,
            "tab_label": tab_label,
            "selected_index": view.get("selected_index"),
            "visible_count": view.get("visible_count"),
            "filter": view.get("filter"),
            "sort": view.get("sort"),
            "scope": view.get("scope"),
            "query": view.get("query"),
            "focused_window": view.get("focused_window"),
            "targets": targets,
            "selected_item": item,
            "visible_rows": visible_rows,
        },
        ensure_ascii=False,
        indent=2,
        default=str,
    )
    content = f"""# Contexto de trabajo — {title}

Generado por `ho tui` el {datetime.now().strftime('%Y-%m-%d %H:%M')}.
Estás en un panel de trabajo sobre la fila seleccionada en el cockpit.

## Qué está viendo el humano ahora
- **Pestaña:** {tab_label} (`{tab}`)
- **Filtro / orden / scope / búsqueda:** {view.get('filter') or '—'} / {view.get('sort') or '—'} / {view.get('scope') or 'todos'} / {view.get('query') or '—'}
- **Fila seleccionada:** {view.get('selected_index') or '?'} de {view.get('visible_count') or '?'}
- **Ventana con foco:** {view.get('focused_window') or '—'}
- **Título:** {title}
- **Proyecto:** {proj or '—'}
- **Plazo:** {due}
- **Destinos adjuntos:**
{target_lines}

### Notas de la tarea (instrucciones/decisones de Pedro — leer antes de actuar)
{notes_lines}

### Plan de trabajo / qué hacer (escrito ahora mismo en el panel PLAN)
{plan_block}

### Lista visible (resumen)
{visible_summary}

## Fila seleccionada (JSON completo)
```json
{raw_json}
```

## Cómo actuar sobre esto
- **Verdad canónica:** servidor HomeOffice en el Pi, API JSON `{api_url}` (BD SQLite en el Pi).
- **CLI:** `ho --help`, `ho show <id>`, `ho task ...`, `ho mail ...`, `ho brain ...`, `ho project ...` (el wrapper local habla por SSH con el Pi). Inspecciona antes de tocar.
- **Brain compartido:** `{brain_hint}` — solo `SHARED/` es escribible; sigue `AGENTS.md` y `rules/security-rules.md`.
- **Endpoints útiles:** `GET /api/status`, `/api/items?tab=...`, `/api/tasks`, `/api/spine`, `/api/brain`, `/api/dev`, `/api/doctor`; `POST /api/items/<id>/state` {{"state":"star|dismiss|applied|open"}}, `POST /api/items/<id>/project` {{"project":"..."}}, `POST /api/tasks`, `/api/tasks/<id>/done|reopen|edit|note|wait`.
- **Correo:** cualquier lectura/triaje de buzón va por la skill `professional-secretary`; nunca `gws` ad hoc.
- **Puedes actuar:** ejecutar comandos, leer y editar archivos, consultar/cambiar la tarea o fila por CLI/API. Pide confirmación explícita antes de enviar correos, publicar, tocar calendarios o borrar algo.
- **Notas de la tarea:** son memoria append-only y decisiones de Pedro. Revísalas siempre antes de trabajar; si una nota pide comprobar una web, preparar un tema de newsletter o seguir una pista, conviértela en una propuesta/acción concreta y verifica la fuente antes de darla por hecha.
- **Cortafuegos:** nunca mezcles BTEB con Aperto.

## Encargo
El humano te dirá abajo qué hacer. Si falta algún dato, pregunta antes de suponer; si ya está claro, ejecútalo y verifica el resultado.
"""
    (work_dir / "AGENTS.md").write_text(content, encoding="utf-8")
    (work_dir / "CONTEXT.md").write_text(content, encoding="utf-8")
    (work_dir / "CONTEXT.json").write_text(view_json, encoding="utf-8")
    return work_dir


class HomeOfficeModernApp(App[None]):
    """TUIOS-style tiled & floating cockpit over the Pi :4003 API."""

    CSS_PATH = "theme.tcss"
    COMMANDS = {HomeOfficeCommandProvider}

    BINDINGS = [
        Binding("q", "quit", "Salir", show=False),
        Binding("0", "tab_idx(0)", "0:Noticias", show=False),
        Binding("1", "tab_idx(1)", "1:Hoy", show=False),
        Binding("2", "tab_idx(2)", "2:Correo", show=False),
        Binding("3", "tab_idx(3)", "3:AFAM", show=False),
        Binding("4", "tab_idx(4)", "4:BTEB", show=False),
        Binding("5", "tab_idx(5)", "5:Aperto", show=False),
        Binding("6", "tab_idx(6)", "6:Tareas", show=False),
        Binding("7", "tab_idx(7)", "7:Espina", show=False),
        Binding("8", "tab_idx(8)", "8:Dev", show=False),
        Binding("9", "tab_idx(9)", "9:Brain", show=False),
        Binding("tab", "focus_next_win", "Ventana +", show=False),
        Binding("h", "focus_prev_win", "Ventana -", show=False),
        Binding("l", "focus_next_win", "Ventana +", show=False),
        Binding("j", "move_down", "Bajar", show=False),
        Binding("k", "move_up", "Subir", show=False),
        Binding("z", "toggle_zoom", "Zoom", show=False),
        Binding("b", "toggle_rail", "Barra lateral", show=False),
        Binding("g", "open_workspaces", "Escritorios", show=False),
        Binding("W", "toggle_quick", "Panel rápido", show=False),
        Binding("ctrl+p", "command_palette", "Comandos", priority=True, show=False),
        Binding("space", "toggle_select", "Seleccionar", show=False),
        Binding("m", "toggle_read", "Leer/No leer", show=False),
        Binding("alt+o", "open_external", "Abrir externo", show=False),
        Binding(":", "command_palette", "Comandos", show=False),
        Binding("M", "command_palette", "Comandos", show=False),
        Binding("slash", "open_search", "Buscar", show=False),
        Binding("ctrl+u", "clear_search", "Limpiar búsqueda", show=False),
        Binding("P", "cycle_scope", "Proyecto", show=False),
        Binding("f", "cycle_filter", "Filtro", show=False),
        Binding("t", "cycle_sort", "Orden", show=False),
        Binding("v", "toggle_hidden", "Ocultos", show=False),
        Binding("s", "star_item", "Destacar", show=False),
        Binding("d", "dismiss_item", "Descartar", show=False),
        Binding("x", "complete_row", "Hecho", show=False),
        Binding("a", "annotate_row", "Anotar", show=False),
        Binding("n", "new_task", "Nueva tarea", show=False),
        Binding("e", "edit_or_applied", "Editar/Aplicado", show=False),
        Binding("w", "wait_task", "En espera", show=False),
        Binding("c", "classify_row", "Clasificar", show=False),
        Binding("r", "reload_view", "Recargar", show=False),
        Binding("U", "undo_last", "Deshacer", show=False),
        Binding("u", "live_update", "Actualizar", show=False),
        Binding("o", "open_selected", "Abrir", show=False),
        Binding("enter", "open_selected", "Abrir", show=False),
        Binding("p", "work_with_pi", "pi terminal", show=False),
        Binding("alt+p", "work_with_pi_popup", "pi en ventana flotante", show=False),
        Binding("ctrl+s", "save_plan", "Guardar plan", show=False),
        Binding("alt+enter", "send_plan_pi", "Enviar plan a pi", show=False),
        Binding("i", "toggle_pi", "pi panel", show=False),
        Binding("y", "copy_url", "Copiar URL", show=False),
        Binding("S", "migrate_spine", "Sync Espina", show=False),
        Binding("Y", "snapshot_dev", "Snapshot git", show=False),
        Binding("N", "open_newsletter", "Boletín", show=False),
        Binding("D", "open_doctor", "Doctor", show=False),
        Binding("C", "open_chat", "Chat", show=False),
        Binding("F", "open_docs", "Docs", show=False),
        Binding("K", "open_contacts", "Contactos", show=False),
        Binding("A", "toggle_ai", "Resumen IA", show=False),
        Binding("question_mark", "open_help", "Ayuda", show=False),
    ]

    def __init__(
        self,
        api_url: str = "http://127.0.0.1:4003",
        *,
        initial_tab: str = "",
        initial_scope: str = "",
        api_client: HomeOfficeAPI | None = None,
    ) -> None:
        super().__init__()
        self.api = api_client or HomeOfficeAPI(api_url)
        self.tab_idx = 0
        self.filter_idx = 0
        self.news_filter_idx = 0
        self.mail_filter_idx = 0
        self.ws_filter_idx = {"academic": 0, "bteb": 0, "aperto": 0}
        self.sort_idx = 0
        self.spine_filter_idx = 0
        self.dev_filter_idx = 0
        self.brain_filter_idx = 0
        self.project_scope: str | None = None
        self.show_dismissed = False
        self.show_waiting = False
        self.show_ai = False
        self.query = ""
        self.zoomed = False
        self.pi_open = False
        self.rail_open = True
        self.rail_pref = True  # user preference; narrow auto-hide must not overwrite it
        self._last_narrow = False
        self.focused_win = "win-list"
        self.status_msg = "Listo · pulsa Ctrl+P para abrir la paleta de comandos"
        self.undo_stack: list[tuple[str, Any, Any]] = []
        self._rebuilding = False
        self._update_polling = False
        self._ready_event = asyncio.Event()

        self.status_data: dict[str, Any] = {}
        self.today_data: dict[str, Any] = {}
        self.overview_data: dict[str, Any] = {}
        self.items_raw: dict[str, list[dict[str, Any]]] = {"mail": [], "academic": [], "agency": []}
        self.tasks_data: dict[str, Any] = {}
        self.spine_data: dict[str, Any] = {}
        self.dev_data: dict[str, Any] = {}
        self.brain_data: dict[str, Any] = {}
        self.projects_data: dict[str, Any] = {}
        self.reads_map: dict[str, str] = {}
        self.plans_map: dict[str, dict[str, Any]] = {}
        self.selected_rows: set[str] = set()
        self._plan_key = ""
        self._plan_dirty = False
        self._plan_loading = False
        self._plan_timer: Any = None
        self._pi_work_dir = ""

        self.view_rows: dict[str, list[dict[str, Any]]] = {t: [] for t in TABS}
        self.selected_keys: dict[str, str] = {}
        self.agency_offsplit = 0

        self._load_state()
        if initial_tab in TABS:
            self.tab_idx = TABS.index(initial_tab)
        if initial_scope in projmod.PROJECT_KEYS:
            self.project_scope = initial_scope

    @property
    def tab(self) -> str:
        return TABS[self.tab_idx]

    @property
    def filt(self) -> str:
        return FILTERS[self.filter_idx]

    @property
    def news_filt(self) -> str:
        return NEWS_FILTERS[self.news_filter_idx]

    @property
    def mail_filt(self) -> str:
        return MAIL_FILTERS[self.mail_filter_idx]

    def ws_filt(self, tab: str) -> str:
        opts = BTEB_WS_FILTERS if tab == "bteb" else AP_AFAM_WS_FILTERS
        return opts[self.ws_filter_idx.get(tab, 0) % len(opts)]

    @property
    def sort_mode(self) -> str:
        return SORTS[self.sort_idx]

    @property
    def spine_filt(self) -> str:
        return SPINE_FILTERS[self.spine_filter_idx]

    @property
    def dev_filt(self) -> str:
        return DEV_FILTERS[self.dev_filter_idx]

    @property
    def brain_filt(self) -> str:
        return BRAIN_FILTERS[self.brain_filter_idx]

    def _load_state(self) -> None:
        sf = _state_file()
        if not sf or not sf.is_file():
            return
        try:
            data = json.loads(sf.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if data.get("tab") in TABS:
            self.tab_idx = TABS.index(data["tab"])
        if data.get("filter") in FILTERS:
            self.filter_idx = FILTERS.index(data["filter"])
        if data.get("sort") in SORTS:
            self.sort_idx = SORTS.index(data["sort"])
        self.show_dismissed = bool(data.get("show_dismissed"))
        self.show_waiting = bool(data.get("show_waiting"))
        if "rail_open" in data:
            self.rail_pref = bool(data["rail_open"])
            self.rail_open = self.rail_pref
        scope = data.get("project_scope")
        self.project_scope = scope if scope in projmod.PROJECT_KEYS else None
        if isinstance(data.get("query"), str):
            self.query = data["query"][:60]
        if isinstance(data.get("selected_keys"), dict):
            self.selected_keys = {str(k): str(v) for k, v in data["selected_keys"].items()}

    def _persist_state(self) -> None:
        sf = _state_file()
        if not sf:
            return
        payload = {
            "tab": self.tab,
            "filter": self.filt,
            "sort": self.sort_mode,
            "show_dismissed": self.show_dismissed,
            "show_waiting": self.show_waiting,
            "rail_open": self.rail_pref,
            "project_scope": self.project_scope or "",
            "query": self.query,
            "selected_keys": self.selected_keys,
        }
        try:
            sf.parent.mkdir(parents=True, exist_ok=True)
            sf.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass

    def compose(self) -> ComposeResult:
        with Horizontal(id="topbar"):
            yield Static(f"▎HOMEOFFICE · {date.today().isoformat()}", id="top-title")
            with Horizontal(id="compact-tabs"):
                yield CompactTab("▾", id="workspace-switcher", classes="compact-pill")
            yield Static("Todos", id="top-scope")
            yield Static("", id="top-meta")
            yield Static("● IA", id="top-muscle", classes="offline")

        with Horizontal(id="search-bar"):
            yield Input(placeholder="Buscar en la vista (Enter aplica · Esc limpia)…", id="search-input")

        with Horizontal(id="workspace"):
            with VerticalScroll(id="win-rail", classes="tuios-win") as w_rail:
                w_rail.border_title = "MENÚ"
                w_rail.border_subtitle = "b"
                yield Static("ESCRITORIOS", classes="rail-hdr-top")
                for tname in TABS:
                    extra = " bteb-pill" if tname == "bteb" else (" aperto-pill" if tname == "aperto" else "")
                    yield RailItem(
                        f"  {TAB_SHORT[tname]}",
                        id=f"rail-tab-{tname}",
                        classes=f"rail-btn{extra}",
                    )
                yield Static("PANEL", id="rail-ctx-hdr", classes="rail-hdr")
                for key in RAIL_CONTEXT_ACTIONS:
                    yield RailItem("", id=f"rail-act-{key}", classes="rail-tool hidden-chip")
                yield Static("PROYECTO", classes="rail-hdr")
                yield RailItem(_rail_label("P", "Foco: Todos"), id="rail-scope", classes="rail-tool")
                yield Static("HERRAMIENTAS", classes="rail-hdr")
                yield RailItem(_rail_label("N", "Boletín"), id="rail-tool-newsletter", classes="rail-tool")
                yield RailItem(_rail_label("D", "Doctor"), id="rail-tool-doctor", classes="rail-tool")
                yield RailItem(_rail_label("C", "Chat"), id="rail-tool-chat", classes="rail-tool")
                yield RailItem(_rail_label("i", "Terminal pi"), id="rail-tool-pi", classes="rail-tool")
                yield RailItem(_rail_label("F", "Documentos"), id="rail-tool-docs", classes="rail-tool")
                yield RailItem(_rail_label("K", "Contactos"), id="rail-tool-contacts", classes="rail-tool")
                yield RailItem(_rail_label("u", "Actualizar"), id="rail-tool-update", classes="rail-tool")
                yield RailItem(_rail_label("?", "Ayuda"), id="rail-tool-help", classes="rail-tool")
                yield RailItem(_rail_label("⌘", "Comandos"), id="rail-tool-cmd", classes="rail-tool")

            with Vertical(id="win-list", classes="tuios-win focused-win") as w_list:
                w_list.border_title = "1 · HOY"
                yield DataTable(id="main-table", cursor_type="row", zebra_stripes=True)
                yield Static("", id="empty-hint")

            with Vertical(id="right-col"):
                with Vertical(id="win-detail", classes="tuios-win") as w_detail:
                    w_detail.border_title = "2 · DETALLE"
                    w_detail.border_subtitle = "Tab foco · z zoom · p pi"
                    with Horizontal(id="action-strip"):
                        yield ActionChip("↗ Abrir", id="act-open", classes="act-chip primary")
                        yield ActionChip("✓ Hecho", id="act-done", classes="act-chip")
                        yield ActionChip("◷ Pendiente", id="act-wait", classes="act-chip")
                        yield ActionChip("+ Notas", id="act-note", classes="act-chip")
                        yield ActionChip("pi · Agente", id="act-pi", classes="act-chip")
                        yield ActionChip("★", id="act-star", classes="act-chip")
                        yield ActionChip("● Leer", id="act-read", classes="act-chip")
                        yield ActionChip("✕", id="act-dismiss", classes="act-chip")
                        yield ActionChip("⇄ Proy", id="act-proj", classes="act-chip")
                        yield ActionChip("✎ Editar", id="act-edit", classes="act-chip")
                    with VerticalScroll(id="detail-scroll"):
                        yield Markdown("Cargando…", id="detail-md")
                with Vertical(id="win-plan", classes="tuios-win") as w_plan:
                    w_plan.border_title = "3 · PLAN · qué hacer con esta fila"
                    w_plan.border_subtitle = "Ctrl+S guardar · Alt+Enter enviar a pi · Tab foco"
                    yield TextArea(
                        "",
                        soft_wrap=True,
                        show_line_numbers=False,
                        compact=True,
                        id="plan-input",
                    )
                    with Horizontal(id="plan-bar"):
                        yield ActionChip("💾 Guardar", id="plan-save", classes="act-chip")
                        yield ActionChip("▶ Enviar a pi", id="plan-send", classes="act-chip primary")
                        yield Static("sin plan", id="plan-state")
                yield PiTerminal(id="win-pi", classes="tuios-win hidden-win")

        yield Static(self.status_msg, id="status-line")

        with Horizontal(id="dock"):
            yield Static("TUIOS", id="dock-mode")
            yield Static("0:Noticias", id="dock-active")
            yield Static("0-9:Vista · Tab:Foco · z:Zoom · W:Pulso · p:pi · /:Buscar", id="dock-keys")
            yield ActionChip("⌘ ^P", id="dock-cmd")
            yield Static(datetime.now().strftime("%H:%M"), id="dock-clock")

    async def on_mount(self) -> None:
        w = self.size.width or 120
        self._last_narrow = w < 104
        if self._last_narrow:
            self.rail_open = False
        else:
            self.rail_open = self.rail_pref
        self._apply_layout_classes()
        self.set_interval(30.0, self._tick_clock)
        await self.reload_all()
        self.call_after_refresh(self._render_table)
        self.query_one("#main-table", DataTable).focus()

    def on_resize(self, event: Any) -> None:
        if not self.is_mounted:
            return
        try:
            self.query_one("#top-title", Static)
        except NoMatches:
            return
        w = int(getattr(event.size, "width", 0) or self.size.width or 120)
        narrow = w < 104
        if narrow != self._last_narrow:
            self._last_narrow = narrow
            self.rail_open = (not narrow) and self.rail_pref
        self._apply_layout_classes()
        self._render_topbar()
        self._render_compact_tabs()
        self._render_dock()
        self.call_after_refresh(self._render_table)

    def _tick_clock(self) -> None:
        try:
            self.query_one("#dock-clock", Static).update(datetime.now().strftime("%H:%M"))
        except Exception:  # noqa: BLE001
            pass

    def _row_key(self, tab: str, row: dict[str, Any]) -> str:
        if tab == "news":
            return str(row.get("key") or row.get("title") or "")
        if tab == "spine":
            return str(row.get("uid") or row.get("id") or "")
        if tab == "brain":
            return str(row.get("line") or "")
        if tab == "dev":
            return f"{row.get('section')}:{row.get('title')}"
        rk = str(row.get("_row_kind") or "")
        if rk:
            return f"{rk}:{row.get('id') or row.get('title') or ''}"
        return str(row.get("id") if row.get("id") is not None else row.get("title") or "")

    def _entity_key(self, it: dict[str, Any] | None) -> str:
        """Stable key across views for selection and read/unread marks."""
        if not it:
            return ""
        rk = self._row_kind(it)
        if rk == "project":
            return f"project:{it.get('rel_path') or it.get('id') or it.get('title')}"
        if rk in ("task", "today"):
            return f"task:{it.get('id')}"
        if rk in ("mail", "radar"):
            return f"item:{it.get('id')}"
        if rk == "shared":
            return f"shared:{it.get('id')}"
        if rk == "status":
            return f"status:{it.get('id') or it.get('title')}"
        if rk == "recent":
            return f"recent:{it.get('source') or ''}:{it.get('headline') or it.get('title')}"
        if self.tab == "brain":
            return f"brain:{it.get('line')}"
        if self.tab == "spine":
            return f"spine:{it.get('uid') or it.get('id')}"
        if self.tab == "dev":
            return f"dev:{it.get('section')}:{it.get('title')}"
        if self.tab == "news":
            return f"news:{it.get('key') or it.get('title')}"
        return f"{rk}:{it.get('id') if it.get('id') is not None else it.get('title')}"

    def _natural_unread(self, it: dict[str, Any] | None) -> bool:
        if not it:
            return False
        rk = self._row_kind(it)
        if rk == "mail":
            kws = it.get("matched_keywords") or []
            if isinstance(kws, str):
                kws = [kws]
            return "unread" in kws or str(it.get("title") or "").startswith("RESPONDER")
        return False

    def _is_unread(self, it: dict[str, Any] | None) -> bool:
        if not it:
            return False
        key = self._entity_key(it)
        mark = self.reads_map.get(key)
        if mark == "read":
            return False
        if mark == "unread":
            return True
        return self._natural_unread(it)

    def _decorate_title(self, it: dict[str, Any], text: Any) -> str:
        prefix = ""
        if self._entity_key(it) in self.selected_rows:
            prefix += "▣ "
        if self._is_unread(it):
            prefix += "● "
        return prefix + str(text or "")

    def _target_rows(self) -> list[dict[str, Any]]:
        rows = self.view_rows.get(self.tab) or []
        if self.selected_rows:
            picked = [r for r in rows if self._entity_key(r) in self.selected_rows]
            if picked:
                return picked
        cur = self.current_row()
        return [cur] if cur else []

    def _active_selected_count(self) -> int:
        rows = self.view_rows.get(self.tab) or []
        return sum(1 for r in rows if self._entity_key(r) in self.selected_rows)

    def current_row(self) -> dict[str, Any] | None:
        rows = self.view_rows.get(self.tab) or []
        if not rows:
            return None
        tbl = self.query_one("#main-table", DataTable)
        idx = tbl.cursor_row
        if 0 <= idx < len(rows):
            return rows[idx]
        return rows[0]

    def _scope_allows(self, raw_project: Any) -> bool:
        if not self.project_scope:
            return True
        return projmod.in_scope(projmod.normalize_name(raw_project), self.project_scope)

    def _item_in_project_tab(self, it: dict[str, Any], tab: str) -> bool:
        pkey = str(it.get("classified_project") or "")
        if pkey == projmod.NONE_OF:
            return self.show_dismissed
        if pkey in (projmod.BOTH, projmod.UNCLASSIFIED):
            return True
        return pkey == tab

    async def reload_all(self) -> None:
        sem = asyncio.Semaphore(4)

        async def _call(fn: Any, *args: Any, **kwargs: Any) -> Any:
            async with sem:
                return await asyncio.to_thread(fn, *args, **kwargs)

        try:
            (
                status_data,
                today_data,
                overview_data,
                mail_items,
                acad_items,
                agency_wrapped,
                tasks_data,
                spine_data,
                brain_data,
                projects_data,
                reads_data,
                plans_data,
            ) = await asyncio.gather(
                _call(self.api.get_status),
                _call(self.api.get_today),
                _call(self.api.get_overview),
                _call(self.api.get_items, "mail", include_dismissed=self.show_dismissed, limit=400),
                _call(self.api.get_items, "academic", include_dismissed=self.show_dismissed, limit=400),
                _call(
                    self.api.get_items,
                    "agency",
                    include_dismissed=self.show_dismissed,
                    limit=400,
                    wrapped=True,
                ),
                _call(self.api.get_tasks),
                _call(self.api.get_spine, self.spine_filt),
                _call(self.api.get_brain, stale_only=self.brain_filt == "stale", query=self.query),
                _call(self.api.get_projects),
                _call(self.api.get_reads),
                _call(self.api.get_plans),
            )
            self.status_data = status_data
            self.today_data = today_data
            self.overview_data = overview_data if isinstance(overview_data, dict) else {}
            self.items_raw["mail"] = list(mail_items or [])
            self.items_raw["academic"] = list(acad_items or [])
            if isinstance(agency_wrapped, dict):
                self.items_raw["agency"] = list(agency_wrapped.get("items") or [])
                self.agency_offsplit = int(agency_wrapped.get("offsplit_sector_count") or 0)
            else:
                self.items_raw["agency"] = list(agency_wrapped or [])
                self.agency_offsplit = sum(
                    1 for x in self.items_raw["agency"] if x.get("classified_project") == projmod.NONE_OF
                )
            self.tasks_data = tasks_data
            self.spine_data = spine_data
            self.brain_data = brain_data
            self.projects_data = projects_data if isinstance(projects_data, dict) else {}
            self._attach_recent()
            self.reads_map = dict((reads_data or {}).get("marks") or {})
            self.plans_map = dict((plans_data or {}).get("plans") or {})
        except APIError as exc:
            self._set_status(f"Error conectando con :4003 → {exc}")
        finally:
            self._rebuild_views()
            await self._render_all()
            self._ready_event.set()
            self.run_worker(self._load_dev_bg(), exclusive=False)

    async def _load_dev_bg(self) -> None:
        try:
            self.dev_data = await asyncio.to_thread(self.api.get_dev)
            self._rebuild_views()
            if self.tab == "dev":
                await self._render_all()
            else:
                self._render_rail()
        except APIError:
            pass

    async def reload_current_tab(self) -> None:
        try:
            if self.tab == "news":
                self.overview_data = await asyncio.to_thread(self.api.get_overview)
                self.today_data = await asyncio.to_thread(self.api.get_today)
                self.tasks_data = await asyncio.to_thread(self.api.get_tasks)
            elif self.tab == "today":
                self.today_data = await asyncio.to_thread(self.api.get_today)
            elif self.tab == "mail":
                self.items_raw["mail"] = list(
                    await asyncio.to_thread(
                        self.api.get_items, "mail", include_dismissed=self.show_dismissed, limit=400
                    )
                    or []
                )
                self.overview_data = await asyncio.to_thread(self.api.get_overview)
            elif self.tab == "academic":
                self.items_raw["academic"] = list(
                    await asyncio.to_thread(
                        self.api.get_items, "academic", include_dismissed=self.show_dismissed, limit=400
                    )
                    or []
                )
                self.tasks_data = await asyncio.to_thread(self.api.get_tasks)
                self.overview_data = await asyncio.to_thread(self.api.get_overview)
            elif self.tab in PROJECT_TABS:
                wrapped = await asyncio.to_thread(
                    self.api.get_items,
                    "agency",
                    include_dismissed=self.show_dismissed,
                    limit=400,
                    wrapped=True,
                )
                self.items_raw["agency"] = list(wrapped.get("items") or [])
                self.agency_offsplit = int(wrapped.get("offsplit_sector_count") or 0)
                self.items_raw["mail"] = list(
                    await asyncio.to_thread(
                        self.api.get_items, "mail", include_dismissed=self.show_dismissed, limit=400
                    )
                    or []
                )
                self.tasks_data = await asyncio.to_thread(self.api.get_tasks)
                self.overview_data = await asyncio.to_thread(self.api.get_overview)
            elif self.tab == "tasks":
                self.tasks_data = await asyncio.to_thread(self.api.get_tasks)
            elif self.tab == "spine":
                self.spine_data = await asyncio.to_thread(self.api.get_spine, self.spine_filt)
            elif self.tab == "dev":
                self.dev_data = await asyncio.to_thread(self.api.get_dev)
            elif self.tab == "brain":
                self.brain_data = await asyncio.to_thread(
                    self.api.get_brain, stale_only=self.brain_filt == "stale", query=self.query
                )
            self.status_data = await asyncio.to_thread(self.api.get_status)
            if self.tab in ("news", "academic", "bteb", "aperto", "tasks"):
                self.projects_data = await asyncio.to_thread(self.api.get_projects)
                self._attach_recent()
            reads = await asyncio.to_thread(self.api.get_reads)
            self.reads_map = dict((reads or {}).get("marks") or {})
            plans = await asyncio.to_thread(self.api.get_plans)
            self.plans_map = dict((plans or {}).get("plans") or {})
        except APIError as exc:
            self._set_status(f"Error recargando vista: {exc}")
        self._rebuild_views()
        await self._render_all()

    def _attach_recent(self) -> None:
        """Fill recent work from the overview when the backend did not (old Pi)."""
        recent = self.projects_data.get("recent") or {}
        if any(recent.get(k) for k in ("bteb", "aperto", "afam", "other")):
            return
        shared = local_brain_shared()
        overview = self.overview_data or {}
        if shared is None or not overview:
            return
        try:
            self.projects_data["recent"] = agproj.recent_work_by_scope(
                overview.get("yesterday_by_project") or {}, shared
            )
        except Exception:  # noqa: BLE001
            pass

    # ------------------------------------------------------------ Per-row PLAN
    def _plan_row_key(self, it: dict[str, Any] | None = None) -> str:
        row = it if it is not None else self.current_row()
        return self._entity_key(row) if row else ""

    def _plan_body_for(self, key: str) -> str:
        rec = self.plans_map.get(key) or {}
        return str(rec.get("body") or "")

    def _plan_text_for_row(self, it: dict[str, Any] | None = None) -> str:
        key = self._plan_row_key(it)
        if not key:
            return ""
        if key == self._plan_key:
            try:
                return self.query_one("#plan-input", TextArea).text.strip()
            except NoMatches:
                pass
        return self._plan_body_for(key).strip()

    async def _save_plan_for(self, key: str, text: str) -> None:
        try:
            res = await asyncio.to_thread(self.api.set_plan, key, text)
            self.plans_map = dict((res or {}).get("plans") or self.plans_map)
        except APIError as exc:
            self._set_status(f"Error guardando plan: {exc}")

    async def _save_plan_current(self, *, force: bool = False) -> None:
        key = self._plan_key or self._plan_row_key()
        if not key:
            return
        try:
            ta = self.query_one("#plan-input", TextArea)
        except NoMatches:
            return
        text = ta.text
        if not force and not self._plan_dirty and text == self._plan_body_for(key):
            return
        self._plan_key = key
        await self._save_plan_for(key, text)
        self._plan_dirty = False
        try:
            self.query_one("#plan-state", Static).update("guardado " + datetime.now().strftime("%H:%M"))
        except NoMatches:
            pass

    async def _render_plan_pane(self) -> None:
        if not self.is_mounted:
            return
        try:
            ta = self.query_one("#plan-input", TextArea)
            win = self.query_one("#win-plan", Vertical)
            state = self.query_one("#plan-state", Static)
        except NoMatches:
            return
        it = self.current_row()
        key = self._entity_key(it) if it else ""
        if not key:
            win.border_title = "3 · PLAN · qué hacer con esta fila"
            state.update("sin fila")
            return
        title = str(it.get("title") or it.get("plain") or it.get("text") or "fila")[:46]
        win.border_title = f"3 · PLAN · {title}"
        if key != self._plan_key:
            if self._plan_dirty and self._plan_key:
                await self._save_plan_for(self._plan_key, ta.text)
            self._plan_key = key
            body = self._plan_body_for(key)
            self._plan_loading = True
            try:
                ta.text = body
                try:
                    ta.cursor_position = len(body)
                except Exception:  # noqa: BLE001
                    pass
            finally:
                self._plan_loading = False
            self._plan_dirty = False
            rec = self.plans_map.get(key) or {}
            upd = str(rec.get("updated_at") or "")[:16].replace("T", " ")
            state.update(f"guardado {upd}" if body else "vacío · escribe qué hacer")
            return
        if not self._plan_dirty:
            state.update("guardado" if self._plan_body_for(key) else "vacío · escribe qué hacer")

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        if getattr(event.text_area, "id", "") != "plan-input":
            return
        if self._plan_loading:
            return
        key = self._plan_key or self._plan_row_key()
        if not key:
            return
        text = event.text_area.text
        if text == self._plan_body_for(key):
            self._plan_dirty = False
            return
        self._plan_key = key
        self._plan_dirty = True
        try:
            self.query_one("#plan-state", Static).update("editando…")
        except NoMatches:
            pass
        if self._plan_timer is not None:
            try:
                self._plan_timer.stop()
            except Exception:  # noqa: BLE001
                pass
        self._plan_timer = self.set_timer(0.9, self._debounce_plan_save)

    def _debounce_plan_save(self) -> None:
        self.run_worker(self._save_plan_current(), exclusive=False)

    async def action_save_plan(self) -> None:
        await self._save_plan_current(force=True)
        self._set_status(f"Plan guardado para {self._plan_key or 'la fila'}.")

    async def action_send_plan_pi(self) -> None:
        it = self.current_row()
        if not it:
            self._set_status("Selecciona una fila para enviar su plan a pi.")
            return
        await self._save_plan_current()
        plan_text = self._plan_text_for_row(it)
        if not plan_text:
            self._set_status("Escribe primero en el PLAN qué hay que hacer con esta fila.")
            self._focus_window("win-plan")
            return
        self._open_agent_pane(self._row_with_task_notes(it), self._selected_targets(), plan_text)

    def _build_news_rows(self) -> list[dict[str, Any]]:
        ov = self.overview_data or {}
        mstatus = ov.get("mail_status") or {}
        gm = mstatus.get("gmail") or {}
        bt = mstatus.get("bteb") or {}
        td = ov.get("today") or self.today_data or {}
        recent = ov.get("yesterday_by_project") or {}
        ragu = ov.get("ragu") or {}
        projs = ov.get("projects") or {}
        rows: list[dict[str, Any]] = []

        decs = td.get("decisions") or []
        rows.append({
            "key": "news:today",
            "_row_kind": "news",
            "section": "today",
            "badge": "HOY",
            "area": "Resumen",
            "title": f"{td.get('open', 0)} tareas hoy · {len(decs)} decisiones · {mstatus.get('total_unread', 0)} correos sin leer",
            "overview": ov,
            "targets": [{"kind": "file", "value": str(self.today_data.get("path") or "")}] if self.today_data.get("path") else [],
        })

        gm_b = gm.get("buckets") or {}
        bt_b = bt.get("buckets") or {}
        gm_ans = int(gm_b.get("answer") or 0) + int(gm_b.get("deadline") or 0) + int(gm_b.get("event") or 0)
        bt_ans = int(bt_b.get("answer") or 0) + int(bt_b.get("deadline") or 0) + int(bt_b.get("event") or 0)
        stale_flag = " · ⚠️" if mstatus.get("any_stale") else ""
        rows.append({
            "key": "news:mail",
            "_row_kind": "news",
            "section": "mail",
            "badge": "CORREO",
            "area": "Buzones",
            "title": f"Gmail: {gm_ans} resp/{gm.get('unread', 0)} s/l ({gm.get('generated_at') or '—'}) · BTEB: {bt_ans} resp ({bt.get('generated_at') or '—'}){stale_flag}",
            "mail_status": mstatus,
            "targets": [],
        })

        for cat in recent.get("order") or []:
            entries = (recent.get("by_category") or {}).get(cat) or []
            if not entries:
                continue
            top_h = entries[0].get("headline") or cat
            srcs = [e["source"] for e in entries if e.get("source") and "/" in str(e.get("source"))]
            rows.append({
                "key": f"news:yest:{cat}",
                "_row_kind": "yesterday",
                "section": "yesterday",
                "badge": f"AYER·{len(entries)}",
                "area": cat,
                "title": f"{top_h}" + (f" (+{len(entries) - 1} más)" if len(entries) > 1 else ""),
                "entries": entries,
                "targets": [{"kind": "file", "value": srcs[0]}] if srcs else [],
            })

        v = ragu.get("verdicts") or {}
        ragu_srcs = [p for p in (ragu.get("sources") or {}).values() if p]
        rows.append({
            "key": "news:ragu",
            "_row_kind": "ragu",
            "section": "ragu",
            "badge": "RAGU",
            "area": "Embeddings",
            "title": (
                f"{ragu.get('docs_indexed', 0)} docs · {ragu.get('pages_indexed', 0)} pág · "
                f"review: {v.get('yes', 0)} sí/{v.get('partial', 0)} parc/{v.get('no', 0)} no"
                if ragu.get("present")
                else "ragu & Embeddings (sin notas todavía)"
            ),
            "ragu": ragu,
            "targets": [{"kind": "file", "value": ragu_srcs[0]}] if ragu_srcs else [],
        })

        bteb_p = projs.get("bteb") or {}
        bt_sc = bteb_p.get("shared_counts") or {}
        rows.append({
            "key": "news:proj:bteb",
            "_row_kind": "proj_state",
            "section": "projects",
            "project": "bteb",
            "badge": "BTEB",
            "area": "BTEB",
            "title": (
                f"{len(bteb_p.get('open_tasks') or [])} tareas ({bteb_p.get('overdue_count', 0)} venc.) · "
                f"Johann:{bt_sc.get('Johann', 0)}/Ag:{bt_sc.get('Agentur', 0)}/Gem:{bt_sc.get('Gemeinsam', 0)} · "
                f"{bteb_p.get('mail_count', 0)} correo · {bteb_p.get('radar_count', 0)} radar"
            ),
            "state": bteb_p,
            "targets": [{"kind": "file", "value": "PROJECTS/ManagementAgency-Todo-Shared.md"}],
        })

        aperto_p = projs.get("aperto") or {}
        rows.append({
            "key": "news:proj:aperto",
            "_row_kind": "proj_state",
            "section": "projects",
            "project": "aperto",
            "badge": "APERTO",
            "area": "Aperto",
            "title": (
                f"{len(aperto_p.get('open_tasks') or [])} tareas ({aperto_p.get('overdue_count', 0)} venc.) · "
                f"{aperto_p.get('mail_count', 0)} correo · {aperto_p.get('radar_count', 0)} radar"
            ),
            "state": aperto_p,
            "targets": [{"kind": "file", "value": "PROJECTS/ApertoArtists.md"}],
        })

        afam_p = projs.get("afam") or {}
        rows.append({
            "key": "news:proj:afam",
            "_row_kind": "proj_state",
            "section": "projects",
            "project": "afam",
            "badge": "AFAM",
            "area": "AFAM",
            "title": f"{len(afam_p.get('open_tasks') or [])} tareas · {afam_p.get('radar_count', 0)} bandi · {afam_p.get('verdict') or 'ver estado Liuto'}",
            "state": afam_p,
            "targets": [{"kind": "file", "value": "HOMEOFFICE/office/AFAM-LIUTO.md"}],
        })

        # General projects (HomeCloud, HomeOffice, Webpage, Gaming, …) — never
        # hidden just because they do not belong to an agency.
        for card in (self.projects_data.get("by_scope") or {}).get("other") or []:
            row = dict(card)
            row["key"] = f"news:proj-other:{card.get('rel_path')}"
            row["_row_kind"] = "project"
            row["section"] = "projects"
            row["badge"] = "PROY"
            row["area"] = "General"
            rows.append(row)

        nf = self.news_filt
        if nf != "all":
            rows = [r for r in rows if r.get("section") == nf]
        if self.query:
            rows = [r for r in rows if _matches_query(r, self.query)]
        return rows

    def _build_project_workspace_rows(self, tab: str) -> list[dict[str, Any]]:
        """Unify projects, recent work, tasks, mail, shared TODOs and radar (strict firewall)."""
        sub = self.ws_filt(tab)
        scope = SCOPE_TAB.get(tab, tab)
        rows: list[dict[str, Any]] = []
        all_tasks = [
            *(self.tasks_data.get("due_waiting") or []),
            *((self.tasks_data.get("parked_waiting") or []) if self.show_waiting else []),
            *(self.tasks_data.get("open") or []),
        ]

        # 0. Projects section — live project cards parsed from PROJECTS/*.md
        if sub in ("all", "projects"):
            cards = (self.projects_data.get("by_scope") or {}).get(scope)
            if cards is None:
                cards = [p for p in (self.projects_data.get("projects") or []) if p.get("scope") == scope]
            for card in cards or []:
                row = dict(card)
                row["_row_kind"] = "project"
                row["badge"] = "PROYECTO"
                rows.append(row)

        # 0b. Recent work section (yesterday + today) for this agency
        if sub in ("all", "recent"):
            recent = (self.projects_data.get("recent") or {}).get(scope) or []
            for ent in recent[:40]:
                row = dict(ent)
                row["_row_kind"] = "recent"
                row["badge"] = "RECIENTE"
                rows.append(row)

        # 1. Status card for AFAM
        if tab == "academic" and sub in ("all", "projects"):
            afam_p = ((self.overview_data.get("projects") or {}).get("afam") or {})
            if afam_p:
                rows.append({
                    "id": "afam-liuto-status",
                    "_row_kind": "status",
                    "badge": "ESTADO",
                    "title": f"AFAM023 Liuto — {afam_p.get('verdict') or 'Resumen de puntuación y convocatorias'}",
                    "summary": afam_p.get("verdict") or "",
                    "targets": [{"kind": "file", "value": "HOMEOFFICE/office/AFAM-LIUTO.md"}],
                })

        # 2. Project open tasks
        if sub in ("all", "tasks"):
            for t in all_tasks:
                pkey = projmod.normalize_name(t.get("project"))
                match = (
                    (tab == "bteb" and pkey == "bteb")
                    or (tab == "aperto" and pkey == "aperto")
                    or (tab == "academic" and str(t.get("project") or "").strip().lower() == "afam")
                )
                if match:
                    row = dict(t)
                    row["_row_kind"] = "task"
                    row["badge"] = "TAREA"
                    rows.append(row)

        # 3. Project mail (hard BTEB <-> Aperto firewall)
        if sub in ("all", "mail"):
            for m in _sort_mail_items(list(self.items_raw.get("mail") or []), self.sort_mode):
                src = str(m.get("source") or "")
                loc = projmod.normalize_name(m.get("location"))
                match = False
                if tab == "bteb":
                    match = src == "bteb" or loc == "bteb"
                elif tab == "aperto":
                    match = src != "bteb" and loc == "aperto"
                elif tab == "academic":
                    match = src != "bteb" and str(m.get("location") or "").strip().lower() == "afam"
                if match:
                    row = dict(m)
                    row["_row_kind"] = "mail"
                    row["badge"] = "CORREO"
                    rows.append(row)

        # 4. BTEB Shared TODOs with Johann
        if tab == "bteb" and sub in ("all", "shared"):
            for s in (self.tasks_data.get("bteb_shared_todos") or []):
                row = dict(s)
                row["_row_kind"] = "shared"
                row["badge"] = "JOHANN" if s.get("owner") == "Johann" else str(s.get("owner") or "BTEB").upper()
                row["title"] = f"[{s.get('id')}] {s.get('title')}"
                row["targets"] = [{"kind": "file", "value": str(s.get("source") or "PROJECTS/ManagementAgency-Todo-Shared.md")}]
                rows.append(row)

        # 5. Radar items
        if sub in ("all", "radar"):
            src = "academic" if tab == "academic" else "agency"
            raw = list(self.items_raw.get(src) or [])
            if tab in PROJECT_TABS:
                raw = [x for x in raw if self._item_in_project_tab(x, tab)]
            raw = _sort_items(raw, self.sort_mode)
            if tab in PROJECT_TABS:
                raw.sort(key=lambda it: 1 if not it.get("classified_project") else 0)
            for it in raw:
                row = dict(it)
                row["_row_kind"] = "radar"
                row["badge"] = "RADAR"
                rows.append(row)

        if self.query:
            rows = [r for r in rows if _matches_query(r, self.query)]
        return rows

    def _rebuild_views(self) -> None:
        self.view_rows["news"] = self._build_news_rows()

        t_rows = list(self.today_data.get("items") or [])
        if self.filt == "top":
            t_rows = [r for r in t_rows if not r.get("done")]
        elif self.filt == "starred":
            t_rows = [r for r in t_rows if r.get("must") or r.get("approval")]
        if self.query:
            t_rows = [r for r in t_rows if _matches_query(r, self.query)]
        self.view_rows["today"] = [r for r in t_rows if self._scope_allows(r.get("project"))]

        mail_rows = list(self.items_raw.get("mail") or [])
        if self.mail_filt == "top":
            mail_rows = [x for x in mail_rows if _is_top_item(x) or x.get("user_state") in ("starred", "approved", "applied")]
        elif self.mail_filt == "starred":
            mail_rows = [x for x in mail_rows if x.get("user_state") in ("starred", "approved", "applied")]
        if self.query:
            mail_rows = [x for x in mail_rows if _matches_query(x, self.query)]
        self.view_rows["mail"] = _sort_mail_items(mail_rows, self.sort_mode)

        for ws_tab in ("academic", "bteb", "aperto"):
            self.view_rows[ws_tab] = self._build_project_workspace_rows(ws_tab)

        due_w = list(self.tasks_data.get("due_waiting") or [])
        open_t = list(self.tasks_data.get("open") or [])
        parked_w = list(self.tasks_data.get("parked_waiting") or [])
        tasks = [*due_w, *open_t, *parked_w] if self.show_waiting else [*due_w, *open_t]
        if self.query:
            tasks = [t for t in tasks if _matches_query(t, self.query)]
        self.view_rows["tasks"] = [t for t in tasks if self._scope_allows(t.get("project"))]

        sp = list(self.spine_data.get("entities") or [])
        if self.query:
            sp = [e for e in sp if _matches_query(e, self.query)]
        self.view_rows["spine"] = [e for e in sp if self._scope_allows(e.get("project"))]

        dv = list(self.dev_data.get("entries") or [])
        if self.dev_filt != "all":
            dv = [e for e in dv if e.get("section") == self.dev_filt]
        if self.query:
            dv = [e for e in dv if _matches_query(e, self.query)]
        self.view_rows["dev"] = dv

        br = list(self.brain_data.get("items") or [])
        if self.query:
            br = [b for b in br if _matches_query(b, self.query)]
        self.view_rows["brain"] = br

    def _set_status(self, msg: str) -> None:
        self.status_msg = msg
        try:
            self.query_one("#status-line", Static).update(msg)
        except Exception:  # noqa: BLE001
            pass

    def _apply_layout_classes(self) -> None:
        w = self.size.width or 120
        ws = self.query_one("#workspace", Horizontal)
        w_rail = self.query_one("#win-rail", VerticalScroll)
        w_list = self.query_one("#win-list", Vertical)
        right_col = self.query_one("#right-col", Vertical)
        w_detail = self.query_one("#win-detail", Vertical)
        w_plan = self.query_one("#win-plan", Vertical)
        w_pi = self.query_one("#win-pi", Vertical)
        compact_tabs = self.query_one("#compact-tabs", Horizontal)

        ws.set_class(w < 76, "stacked")
        ws.set_class(self.zoomed, "zoomed")
        w_rail.set_class(not self.rail_open, "hidden-win")
        compact_tabs.set_class(not self.rail_open, "visible")

        w_pi.set_class(
            (not self.pi_open) or (self.zoomed and self.focused_win != "win-pi"),
            "hidden-win",
        )
        w_list.set_class(self.zoomed and self.focused_win != "win-list", "zoom-hidden")
        right_col.set_class(self.zoomed and self.focused_win == "win-list", "zoom-hidden")
        w_detail.set_class(self.zoomed and self.focused_win != "win-detail", "zoom-hidden")
        w_plan.set_class(self.zoomed and self.focused_win != "win-plan", "zoom-hidden")

        for win in (w_list, w_detail, w_plan, w_pi):
            win.set_class(win.id == self.focused_win, "focused-win")

        mode_lbl = "ZOOM" if self.zoomed else ("PI" if self.pi_open else "TUIOS")
        self.query_one("#dock-mode", Static).update(mode_lbl)

    async def _render_all(self) -> None:
        if not self.is_mounted:
            return
        try:
            self.query_one("#rail-tab-news", RailItem)
        except NoMatches:
            return
        self._render_topbar()
        self._render_compact_tabs()
        self._render_rail()
        self._render_dock()
        self._render_action_strip()
        self._render_table()
        await self._render_detail()
        await self._render_plan_pane()
        self._set_status(self.status_msg)

    def _render_topbar(self) -> None:
        title_w = self.query_one("#top-title", Static)
        if not self.rail_open:
            title_w.update("▎HO")
        else:
            title_w.update(f"▎HOMEOFFICE [#6c7086]· {date.today().isoformat()}[/]")

        scope_w = self.query_one("#top-scope", Static)
        scope_w.remove_class("scope-bteb", "scope-aperto")
        if self.project_scope == "bteb":
            scope_w.update("BTEB")
            scope_w.add_class("scope-bteb")
        elif self.project_scope == "aperto":
            scope_w.update("Aperto")
            scope_w.add_class("scope-aperto")
        else:
            scope_w.update("Todos")

        meta_bits: list[str] = []
        if self.query:
            meta_bits.append(f"/{self.query}")
        if self.tab == "news":
            meta_bits.append(f"{NEWS_FILTER_LABELS[self.news_filt]}")
        elif self.tab == "mail":
            meta_bits.append(f"{MAIL_FILTER_LABELS[self.mail_filt]}")
            meta_bits.append(f"{SORT_LABELS[self.sort_mode]}")
        elif self.tab in ("academic", "bteb", "aperto"):
            meta_bits.append(f"{WS_FILTER_LABELS[self.ws_filt(self.tab)]}")
            meta_bits.append(f"{SORT_LABELS[self.sort_mode]}")
        elif self.tab == "today":
            meta_bits.append(f"{FILTER_LABELS[self.filt]}")
        if self.tab == "spine":
            meta_bits.append(f"{SPINE_FILTER_LABELS[self.spine_filt]}")
        if self.tab == "dev":
            meta_bits.append(f"{DEV_FILTER_LABELS[self.dev_filt]}")
        if self.tab == "brain":
            meta_bits.append(f"{BRAIN_FILTER_LABELS[self.brain_filt]}")
        if self.show_dismissed and self.tab in DESK_TABS:
            meta_bits.append("+desc")
        if self.show_waiting and self.tab == "tasks":
            meta_bits.append("+esp")
        if self.tab in PROJECT_TABS and self.agency_offsplit and not self.show_dismissed:
            meta_bits.append(f"sec:{self.agency_offsplit}")
        self.query_one("#top-meta", Static).update(" · ".join(meta_bits))

        muscle = self.status_data.get("muscle") or {}
        counts = self.status_data.get("counts") or {}
        m_widget = self.query_one("#top-muscle", Static)
        m_widget.remove_class("online", "offline")
        if muscle.get("muscle_online"):
            models = ",".join(muscle.get("preferred_chat") or muscle.get("active_chat") or ["local"])
            m_widget.update(f"● {models} ({counts.get('pending_ai', 0)})")
            m_widget.add_class("online")
        else:
            m_widget.update(f"○ IA off ({counts.get('pending_ai', 0)})")
            m_widget.add_class("offline")

    def _render_compact_tabs(self) -> None:
        try:
            sw = self.query_one("#workspace-switcher", CompactTab)
        except NoMatches:
            return
        name = TAB_LABELS[self.tab].split(":", 1)[1]
        sw.update(f"{self.tab_idx} · {name} ▾")
        sw.set_class(True, "active")

    def _render_rail(self) -> None:
        if not self.is_mounted:
            return
        try:
            self.query_one("#rail-tab-news", RailItem)
        except NoMatches:
            return
        # Rail inner width: width 24 - 2 border - 2 rail padding - 2 item padding = 18 cols
        for tname in TABS:
            item = self.query_one(f"#rail-tab-{tname}", RailItem)
            cnt = len(self.view_rows.get(tname) or [])
            active = tname == self.tab
            prefix = "▸" if active else " "
            name = TAB_SHORT[tname]
            cnt_s = str(cnt)
            pad = max(1, 18 - len(prefix) - 1 - len(name) - len(cnt_s))
            if active:
                item.update(Text.assemble((f"{prefix} {name}{' ' * pad}{cnt_s}", "bold")))
            else:
                item.update(Text.assemble(f"{prefix} {name}{' ' * pad}", (cnt_s, "#6c7086")))
            item.set_class(active, "active")
        scope_lbl = projmod.PROJECT_LABELS.get(self.project_scope or "", "Todos")
        self.query_one("#rail-scope", RailItem).update(_rail_label("P", f"Foco: {scope_lbl}"))
        # Contextual actions for the active panel (hotkey + clickable row).
        tab_name = TAB_LABELS[self.tab].split(":", 1)[1].upper()
        self.query_one("#rail-ctx-hdr", Static).update(f"PANEL · {tab_name}")
        spec = {key: (hk, lbl) for key, hk, lbl in self._contextual_rail_actions()}
        for key in RAIL_CONTEXT_ACTIONS:
            item = self.query_one(f"#rail-act-{key}", RailItem)
            entry = spec.get(key)
            if entry is None:
                item.set_class(True, "hidden-chip")
                continue
            hk, lbl = entry
            item.update(_rail_label(hk, lbl))
            item.set_class(False, "hidden-chip")

    def _contextual_rail_actions(self) -> list[tuple[str, str, str]]:
        """Actions available in the active panel, as (key, hotkey, short label)."""
        tab = self.tab
        acts: list[tuple[str, str, str]] = []
        if tab == "news":
            acts += [("open", "o", "Abrir"), ("pi", "p", "pi · Agente")]
        elif tab == "today":
            acts += [("open", "o", "Abrir"), ("done", "x", "Hecho"), ("note", "a", "Notas"), ("pi", "p", "pi · Agente")]
        elif tab == "mail":
            acts += [
                ("open", "o", "Abrir"),
                ("star", "s", "Destacar ★"),
                ("done", "x", "Respondido"),
                ("dismiss", "d", "Descartar"),
                ("pi", "p", "pi · Agente"),
            ]
        elif tab == "academic":
            acts += [
                ("open", "o", "Abrir"),
                ("star", "s", "Destacar ★"),
                ("done", "x", "Aprobado"),
                ("dismiss", "d", "Descartar"),
                ("note", "a", "Notas"),
                ("pi", "p", "pi · Agente"),
            ]
        elif tab in AGENCY_TABS:
            acts += [
                ("open", "o", "Abrir"),
                ("star", "s", "Destacar ★"),
                ("done", "x", "Hecho"),
                ("dismiss", "d", "Descartar"),
                ("note", "a", "Notas"),
                ("proj", "c", "Proyecto"),
                ("pi", "p", "pi · Agente"),
            ]
        elif tab == "tasks":
            acts += [
                ("done", "x", "Hecho"),
                ("wait", "w", "Pendiente"),
                ("note", "a", "Notas"),
                ("edit", "e", "Editar"),
                ("proj", "c", "Clasificar"),
                ("pi", "p", "pi · Agente"),
            ]
        elif tab == "spine":
            acts += [("open", "o", "Abrir"), ("proj", "c", "Proyecto"), ("pi", "p", "pi · Agente")]
        elif tab == "dev":
            acts += [("open", "o", "Abrir"), ("pi", "p", "pi · Agente")]
        elif tab == "brain":
            acts += [("open", "o", "Abrir"), ("done", "x", "Hecho"), ("note", "a", "Notas"), ("pi", "p", "pi · Agente")]

        acts.append(("read", "m", "Leer/No leer"))
        acts.append(("search", "/", "Buscar"))
        if tab == "news":
            acts.append(("filter", "f", f"Filtro: {NEWS_FILTER_SHORT[self.news_filt]}"))
        elif tab == "mail":
            acts.append(("filter", "f", f"Filtro: {MAIL_FILTER_SHORT[self.mail_filt]}"))
        elif tab in ("academic", "bteb", "aperto"):
            acts.append(("filter", "f", f"Filtro: {WS_FILTER_SHORT[self.ws_filt(tab)]}"))
        elif tab == "spine":
            acts.append(("filter", "f", f"Filtro: {SPINE_FILTER_SHORT[self.spine_filt]}"))
        elif tab == "dev":
            acts.append(("filter", "f", f"Filtro: {DEV_FILTER_SHORT[self.dev_filt]}"))
        elif tab == "brain":
            acts.append(("filter", "f", f"Filtro: {BRAIN_FILTER_SHORT[self.brain_filt]}"))
        elif tab in ("today", "tasks"):
            acts.append(("filter", "f", f"Filtro: {FILTER_SHORT[self.filt]}"))
        if tab in DESK_TABS:
            acts.append(("sort", "t", f"Orden: {SORT_SHORT[self.sort_mode]}"))
            acts.append(("hidden", "v", f"Ocultos: {'sí' if self.show_dismissed else 'no'}"))
        elif tab == "tasks":
            acts.append(("hidden", "v", f"En espera: {'sí' if self.show_waiting else 'no'}"))
        acts.append(("reload", "r", "Recargar"))
        return acts

    async def _run_rail_action(self, key: str) -> None:
        if key == "open":
            self.action_open_selected()
        elif key == "star":
            await self.action_star_item()
        elif key == "read":
            await self.action_toggle_read()
        elif key == "done":
            await self.action_complete_row()
        elif key == "dismiss":
            await self.action_dismiss_item()
        elif key == "wait":
            await self.action_wait_task()
        elif key == "note":
            self.action_annotate_row()
        elif key == "proj":
            self.action_classify_row()
        elif key == "edit":
            await self.action_edit_or_applied()
        elif key == "pi":
            await self.action_work_with_pi()
        elif key == "search":
            self.action_open_search()
        elif key == "filter":
            await self.action_cycle_filter()
        elif key == "sort":
            await self.action_cycle_sort()
        elif key == "hidden":
            await self.action_toggle_hidden()
        elif key == "reload":
            await self.action_reload_view()

    def _render_dock(self) -> None:
        cnt = len(self.view_rows.get(self.tab) or [])
        self.query_one("#dock-active", Static).update(f"{TAB_LABELS[self.tab]} ({cnt})")
        w = self.size.width or 120
        keys_txt = (
            "g:Escritorios · 0-9:Vista · Tab:Foco · z:Zoom · W:Pulso · p:pi · /:Buscar · Espacio:Elegir · m:Leer"
            if w >= 100
            else "g:Ir · z:Zoom · W:Pulso · p:pi · /:Buscar · ␣:Elegir"
        )
        self.query_one("#dock-keys", Static).update(keys_txt)

    def _render_action_strip(self) -> None:
        current = self.current_row() or {}
        is_task_row = self._row_kind(current) == "task"
        spec: dict[str, tuple[str, ...]] = {
            "news": ("act-open", "act-read", "act-pi"),
            "today": ("act-open", "act-done", "act-read", "act-note", "act-pi"),
            "mail": ("act-open", "act-star", "act-read", "act-done", "act-dismiss", "act-pi"),
            "academic": ("act-open", "act-star", "act-read", "act-done", "act-dismiss", "act-note", "act-pi"),
            "bteb": ("act-open", "act-star", "act-read", "act-done", "act-dismiss", "act-note", "act-proj", "act-pi"),
            "aperto": ("act-open", "act-star", "act-read", "act-done", "act-dismiss", "act-note", "act-proj", "act-pi"),
            # The four stable task verbs stay visible for every task row.
            "tasks": ("act-done", "act-wait", "act-read", "act-note", "act-pi"),
            "spine": ("act-open", "act-read", "act-proj", "act-pi"),
            "dev": ("act-open", "act-read", "act-pi"),
            "brain": ("act-open", "act-done", "act-read", "act-note", "act-pi"),
        }
        visible = set(spec.get(self.tab, ("act-open", "act-pi")))
        if is_task_row:
            # Task rows always expose exactly the four workflow verbs (+ read).
            visible = {"act-done", "act-wait", "act-read", "act-note", "act-pi"}
        done_chip = self.query_one("#act-done", ActionChip)
        dismiss_chip = self.query_one("#act-dismiss", ActionChip)
        wait_chip = self.query_one("#act-wait", ActionChip)
        note_chip = self.query_one("#act-note", ActionChip)
        pi_chip = self.query_one("#act-pi", ActionChip)
        read_chip = self.query_one("#act-read", ActionChip)
        if self.tab == "mail":
            done_chip.update("✓ Resp")
            dismiss_chip.update("✕ Desc")
        elif self.tab == "academic":
            done_chip.update("✓ Aprob")
            dismiss_chip.update("✕ Desc")
        else:
            done_chip.update("✓ Hecho")
            dismiss_chip.update("✕")
        wait_chip.update("↺ Reabrir" if current.get("status") == "waiting" else "◷ Pendiente")
        note_chip.update("+ Notas")
        pi_chip.update("pi · Agente")
        sel_n = self._active_selected_count()
        read_chip.update(f"● Leer ({sel_n})" if sel_n else ("● Leído" if self._is_unread(current) else "○ No leer"))

        all_ids = (
            "act-open",
            "act-star",
            "act-read",
            "act-done",
            "act-dismiss",
            "act-note",
            "act-proj",
            "act-wait",
            "act-edit",
            "act-pi",
        )
        for bid in all_ids:
            chip = self.query_one(f"#{bid}", ActionChip)
            chip.set_class(bid not in visible, "hidden-chip")

    def _table_avail_width(self, tbl: DataTable) -> int:
        if tbl.size.width and tbl.size.width > 12:
            return max(26, int(tbl.size.width))
        total_w = self.size.width or 120
        if self.zoomed or total_w < 76:
            return max(28, total_w - 6)
        rail_w = 25 if self.rail_open else 0
        return max(28, int((total_w - rail_w) * 0.40) - 4)

    def _render_table(self) -> None:
        rows = self.view_rows.get(self.tab) or []
        w_list = self.query_one("#win-list", Vertical)
        w_list.border_title = f"{TAB_LABELS[self.tab].upper()} · {len(rows)}"
        sel_n = self._active_selected_count()
        sub = "j/k · Espacio: elegir · m: leer/no leer · Enter · z"
        if sel_n:
            sub = f"▣ {sel_n} seleccionados · m: leer/no leer · Esc: limpiar · Enter"
        w_list.border_subtitle = sub

        tbl = self.query_one("#main-table", DataTable)
        hint = self.query_one("#empty-hint", Static)
        avail = self._table_avail_width(tbl)
        self._rebuilding = True
        try:
            tbl.clear(columns=True)
            if self.tab == "news":
                # 3 cols: Tipo(8) + Área(10) + cell_pad(6)
                tw = max(14, avail - 24)
                tbl.add_columns("Tipo", "Área", "Resumen")
                for idx, it in enumerate(rows):
                    tbl.add_row(
                        str(it.get("badge") or "")[:8],
                        _trunc(it.get("area") or "—", 10),
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "today":
                # 4 cols: ✓(1) + Proy(6) + Venc(5) + cell_pad(8) -> +20
                tw = max(14, avail - 20)
                tbl.add_columns("✓", "Proy", "Venc", "Título")
                for idx, it in enumerate(rows):
                    due = str(it.get("due") or "")[5:10] or "—"
                    tbl.add_row(
                        Text("✓", style="#a6e3a1") if it.get("done") else Text("•", style="#5eead4"),
                        _proj_cell(it.get("project")),
                        Text(due[:5], style="#f9e2af" if due != "—" else "#6c7086"),
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "mail":
                # 5 cols: Est(3) + Cta(5) + Fec(5) + Remit(8) + cell_pad(10) -> +31
                tw = max(12, avail - 31)
                tbl.add_columns("Est", "Cta", "Fec", "Remit.", "Asunto")
                for idx, it in enumerate(rows):
                    st = "●" if self._is_unread(it) else {
                        "starred": "★", "approved": "✓", "applied": "✓", "dismissed": "✕"
                    }.get(str(it.get("user_state") or ""), "·")
                    src = str(it.get("source") or "gmail")
                    cta = Text("BTEB", style="bold #f9e2af") if src == "bteb" else Text("Gmail", style="#94e2d5")
                    fec = str(it.get("published_at") or "")[5:10] or "—"
                    tbl.add_row(
                        st,
                        cta,
                        fec,
                        _trunc(it.get("institution") or "—", 8),
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab in ("academic", "bteb", "aperto"):
                # 5 cols: Est(2) + Tipo(6) + Pts(4) + Plz(5) + cell_pad(10) -> +27
                tw = max(12, avail - 27)
                tbl.add_columns("·", "Tipo", "Pts", "Plz", "Título")
                for idx, it in enumerate(rows):
                    rk = str(it.get("_row_kind") or "radar")
                    if rk == "project":
                        prog = it.get("progress") or {}
                        st = "▸"
                        pts = f"{prog.get('open', 0)}/{prog.get('total', 0)}"[:4]
                        plz = str(it.get("updated") or "")[5:10] or "—"
                    elif rk == "recent":
                        st = "●" if self._is_unread(it) else "◦"
                        pts = str(it.get("when") or "")[:4] or "—"
                        src_p = str(it.get("source") or "")
                        plz = "doc" if src_p.endswith(".md") else "—"
                    elif rk == "task":
                        st = "◷" if it.get("status") == "waiting" else "•"
                        pts = f"#{it.get('id')}"[:4]
                        plz = str(it.get("due_date") or "")[5:10] or "—"
                    elif rk == "shared":
                        st = "·"
                        pts = str(it.get("id") or "")[:4]
                        plz = _trunc(it.get("due") or "—", 5)
                    elif rk == "status":
                        st = "★"
                        pts = "42.5"
                        plz = "—"
                    else:
                        st = "●" if self._is_unread(it) else {
                            "starred": "★", "approved": "✓", "applied": "✓", "dismissed": "✕"
                        }.get(str(it.get("user_state") or ""), "·")
                        pts = (
                            str(it["ai_score"])
                            if it.get("ai_score") is not None
                            else str(it.get("rule_priority") or "")[:4]
                        )
                        plz = (_deadline_short(it) or str(it.get("published_at") or "")[5:10] or "—")[:5]
                    tbl.add_row(
                        st,
                        _kind_cell(str(it.get("badge") or rk)),
                        pts[:4],
                        plz[:5],
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "tasks":
                # 4 cols: ID(4) + Proy(6) + Venc(5) + cell_pad(8) -> +22
                tw = max(14, avail - 22)
                tbl.add_columns("ID", "Proy", "Venc", "Título")
                for idx, it in enumerate(rows):
                    mark = "◷" if it.get("status") == "waiting" else ""
                    due = str(it.get("due_date") or "")[5:10] or "—"
                    tbl.add_row(
                        f"{mark}#{it.get('id')}"[:4],
                        _proj_cell(it.get("project")),
                        Text(due[:5], style="#f9e2af" if due != "—" else "#6c7086"),
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "spine":
                # 4 cols: Proy(6) + Tipo(5) + Est(6) + cell_pad(8) -> +25
                tw = max(14, avail - 25)
                tbl.add_columns("Proy", "Tipo", "Est", "Título")
                for idx, it in enumerate(rows):
                    tbl.add_row(
                        _proj_cell(it.get("project")),
                        str(it.get("kind") or "")[:5],
                        str(it.get("status") or "")[:6],
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "dev":
                # 3 cols: Estado(8) + Área(4) + cell_pad(6) -> +18
                tw = max(14, avail - 18)
                tbl.add_columns("Estado", "Área", "Título")
                for idx, it in enumerate(rows):
                    tbl.add_row(
                        str(it.get("badge") or "INFO")[:8],
                        str(it.get("section") or "").upper()[:4],
                        _trunc(self._decorate_title(it, it.get("title")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "brain":
                # 3 cols: Edad(4) + Proy(6) + cell_pad(6)
                tw = max(14, avail - 15)
                tbl.add_columns("Edad", "Proy", "Tarea")
                for idx, it in enumerate(rows):
                    age = it.get("section_age")
                    tbl.add_row(
                        f"{age}d" if age is not None else "?",
                        _proj_cell(it.get("project") or "—"),
                        _trunc(self._decorate_title(it, it.get("plain") or it.get("text")), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )

            if rows:
                hint.remove_class("visible")
                target_key = self.selected_keys.get(self.tab, "")
                target_idx = 0
                if target_key:
                    for i, r in enumerate(rows):
                        if self._row_key(self.tab, r) == target_key:
                            target_idx = i
                            break
                tbl.move_cursor(row=target_idx)
            else:
                hint.update("Sin elementos para esta vista/filtro. Pulsa f, v o Ctrl+U para limpiar.")
                hint.add_class("visible")
        finally:
            self._rebuilding = False

    def _mail_status_banner(self) -> str:
        ms = (self.overview_data or {}).get("mail_status") or {}
        if not ms:
            return ""
        gm = ms.get("gmail") or {}
        bt = ms.get("bteb") or {}
        gm_b = gm.get("buckets") or {}
        bt_b = bt.get("buckets") or {}
        gm_ans = int(gm_b.get("answer") or 0) + int(gm_b.get("deadline") or 0) + int(gm_b.get("event") or 0)
        bt_ans = int(bt_b.get("answer") or 0) + int(bt_b.get("deadline") or 0) + int(bt_b.get("event") or 0)
        stale = " · ⚠️" if ms.get("any_stale") else ""
        return (
            f"> **Buzones:** Gmail sync `{gm.get('generated_at') or '—'}` "
            f"({gm_ans} resp · **{gm.get('unread', 0)} sin leer**)  |  "
            f"BTEB sync `{bt.get('generated_at') or '—'}` ({bt_ans} resp){stale}"
        )

    def _append_mail_detail(self, lines: list[str], it: dict[str, Any]) -> None:
        lines.append(f"### #{it.get('id')} · {it.get('title')}")
        meta = ["cuenta " + ("BTEB" if str(it.get("source")) == "bteb" else str(it.get("source") or "—"))]
        if it.get("published_at"):
            meta.append(str(it["published_at"])[:10])
        if it.get("user_state"):
            meta.append(f"estado {it['user_state']}")
        due = it.get("ai_deadline") or it.get("deadline_at")
        if due:
            meta.append(f"plazo {str(due)[:10]}")
        lines.append(" · ".join(meta))
        msg = mailmod.local_message(it.get("url") or "")
        if msg:
            if msg.get("from"):
                lines.append(f"**De:** {msg['from']}")
            if msg.get("to"):
                lines.append(f"**Para:** {msg['to']}")
            if msg.get("date"):
                lines.append(f"**Fecha:** {msg['date']}")
            lines += ["", "#### Mensaje", msg.get("body") or "_sin texto_"]
        else:
            if it.get("institution"):
                lines.append(f"**De:** {it['institution']}")
            lines += ["", "#### Mensaje"]
            if it.get("raw_text"):
                lines.append(str(it["raw_text"]))
            else:
                lines.append("_El cuerpo no está en el índice; pulsa `o` para abrirlo en Gmail._")
        if self.show_ai:
            if it.get("ai_summary"):
                lines += ["", "#### Resumen IA", str(it["ai_summary"])]
            if it.get("ai_next_action"):
                lines += ["", f"**Siguiente paso:** _{it['ai_next_action']}_"]
            lines += ["", "_(`A` oculta el resumen IA)_"]
        elif it.get("ai_summary"):
            lines += ["", "_`A` · Resumen IA_"]

    def _append_task_detail(self, lines: list[str], it: dict[str, Any]) -> None:
        tid = str(it.get("id"))
        lines.append(f"### T#{tid} · {it.get('title')}")
        if it.get("status") == "waiting":
            lines.append(
                f"**En espera** de {it.get('waiting_on') or 'respuesta externa'}  ·  "
                f"**Seguimiento:** {it.get('due_date') or '—'}"
            )
        else:
            lines.append(
                f"**Proyecto:** {it.get('project')}  ·  **Vence:** {it.get('due_date') or '—'}  ·  "
                f"**Prioridad:** {it.get('priority') or 'normal'}"
            )
        if it.get("notes"):
            lines += ["", "#### Destino / notas", str(it["notes"])]
        notes = (self.tasks_data.get("notes_map") or {}).get(tid) or []
        lines += ["", f"#### Anotaciones ({len(notes)}) — pulsa a para añadir"]
        if notes:
            for n in notes[-8:]:
                stamp = str(n.get("created_at") or "")[:16].replace("T", " ")
                lines.append(f"- `{stamp}` **{n.get('author') or '—'}**: {n.get('body')}")
        else:
            lines.append("_Sin anotaciones todavía._")

    def _append_radar_detail(self, lines: list[str], it: dict[str, Any]) -> None:
        score = f"{it['ai_score']}/100" if it.get("ai_score") is not None else str(it.get("rule_priority") or "").upper()
        lines.append(f"### #{it.get('id')} · {it.get('title')}")
        lines.append(
            f"**Puntuación:** {score}  ·  **Estado:** {it.get('user_state')}  ·  "
            f"**Proyecto:** {it.get('project_badge') or '—'}  ·  **Plazo:** {it.get('ai_deadline') or it.get('deadline_at') or '—'}"
        )
        lines.append(
            f"**Fuente:** {it.get('source')}  ·  **Institución / Remitente:** {it.get('institution') or '—'}"
        )
        if it.get("puntual_hits"):
            lines.append(f"**Encaje puntual:** {', '.join(it['puntual_hits'])}")
        if it.get("ai_summary"):
            lines += ["", "#### Resumen IA", str(it["ai_summary"])]
        if it.get("ai_next_action"):
            lines += ["", f"**Siguiente paso:** _{it['ai_next_action']}_"]
        if it.get("url"):
            lines += ["", f"**URL:** {it['url']}"]

    def _append_project_detail(self, lines: list[str], it: dict[str, Any]) -> None:
        prog = it.get("progress") or {}
        key = self._entity_key(it)
        unread = "● NO LEÍDO · " if self._is_unread(it) else ""
        sel = "▣ SELECCIONADO · " if key in self.selected_rows else ""
        lines.append(f"### {sel}{unread}{it.get('title')}")
        lines.append(
            f"**Stand:** {it.get('status') or '—'}\n\n"
            f"**Lista:** {prog.get('done', 0)}/{prog.get('total', 0)} hechas · "
            f"**Abiertas:** {prog.get('open', 0)} · **Actualizado:** {str(it.get('updated') or '—')[:16].replace('T', ' ')}"
        )
        lines.append(f"**Archivo:** `{it.get('rel_path') or it.get('path') or '—'}`")
        tasks = it.get("tasks") or []
        lines += ["", f"#### Tareas del proyecto ({len(tasks)})"]
        if tasks:
            for t in tasks[:40]:
                mark = "✓" if t.get("done") else ("◷" if t.get("waiting") else "☐")
                lines.append(f"- {mark} {t.get('text')}")
            if len(tasks) > 40:
                lines.append(f"- … y {len(tasks) - 40} más en el archivo")
        else:
            lines.append("_Sin checkboxes en el documento; pulsa `o` para abrirlo._")
        notes = it.get("notes") or []
        if notes:
            lines += ["", "#### Notas"]
            lines.extend(f"- {n}" for n in notes[:8])
        recent = it.get("recent") or []
        if recent:
            lines += ["", "#### Últimos cambios"]
            for r in recent[:4]:
                lines.append(f"- `{r.get('date')}` {r.get('headline')}")
        lines += ["", "_Pulsa `o` para abrir el documento en la ventana flotante desplazable · `p` para trabajar con pi · `a` para anotar._"]

    def _append_recent_detail(self, lines: list[str], it: dict[str, Any]) -> None:
        sel = "▣ SELECCIONADO · " if self._entity_key(it) in self.selected_rows else ""
        lines.append(f"### {sel}{it.get('title')}")
        when = "hoy" if it.get("when") == "hoy" else "ayer"
        lines.append(f"**Cuándo:** {when}  ·  **Área:** {it.get('area') or '—'}")
        if it.get("source"):
            lines.append(f"**Fuente:** `{it.get('source')}`")
        for hl in it.get("highlights") or []:
            lines.append(f"- {hl}")
        lines += ["", "_Pulsa `o` para abrir el documento fuente en la ventana flotante._"]

    async def _render_detail(self) -> None:
        w_detail = self.query_one("#win-detail", Vertical)
        md = self.query_one("#detail-md", Markdown)
        it = self.current_row()
        if not it:
            w_detail.border_title = "2 · DETALLE"
            await md.update("_Selecciona una fila para ver todos los detalles, notas y acciones._")
            return

        w_detail.border_title = f"2 · DETALLE ({TAB_LABELS[self.tab]})"
        lines: list[str] = []

        if self.tab == "news":
            rk = str(it.get("_row_kind") or "")
            sec = str(it.get("section") or "")
            if rk == "news" and sec == "today":
                ov = it.get("overview") or self.overview_data or {}
                td = ov.get("today") or self.today_data or {}
                ms = ov.get("mail_status") or {}
                lines.append(f"### En un vistazo · {ov.get('day') or date.today().isoformat()}")
                lines.append(
                    f"**Hoy abiertos:** {td.get('open', 0)}  ·  "
                    f"**Decisiones:** {len(td.get('decisions') or [])}  ·  "
                    f"**Correos sin leer:** {ms.get('total_unread', 0)}"
                )
                decs = td.get("decisions") or []
                lines += ["", "#### Decisiones abiertas"]
                if decs:
                    lines.extend(f"- {_clean_bullet(d)}" for d in decs if _clean_bullet(d))
                else:
                    lines.append("_Sin decisiones abiertas._")
                todo_items = self.today_data.get("items") or []
                if todo_items:
                    lines += ["", "#### Plan del día"]
                    for t in todo_items[:8]:
                        mark = "✓" if t.get("done") else "•"
                        lines.append(f"- {mark} [{t.get('project')}] {t.get('title')}")
            elif rk == "news" and sec == "mail":
                ms = it.get("mail_status") or (self.overview_data or {}).get("mail_status") or {}
                lines.append("### Estado del Correo — Gmail + BTEB (solo lectura)")
                for mb_key, lbl in (("gmail", "Gmail (personal / Aperto / AFAM)"), ("bteb", "BTEB (Postfach)")):
                    mb = ms.get(mb_key) or {}
                    lines += ["", f"#### {lbl}"]
                    if not mb.get("present"):
                        lines.append("_Sin digest disponible todavía._")
                        continue
                    b = mb.get("buckets") or {}
                    stale_s = " · **⚠️ desactualizado**" if mb.get("stale") else " · al día"
                    lines.append(
                        f"Último sync: `{mb.get('generated_at') or '?'}`{stale_s} · "
                        f"{mb.get('threads_total', 0)} hilos · **{mb.get('unread', 0)} sin leer** · "
                        f"resp:{b.get('answer', 0)} · citas:{b.get('event', 0)} · plazos:{b.get('deadline', 0)}"
                    )
                    for act in (mb.get("actionable") or [])[:6]:
                        u = "**[NO LEÍDO]** " if act.get("unread") else ""
                        lines.append(f"- {u}{act.get('title')} — _{act.get('sender')}_ ({act.get('date')})")
            elif rk == "yesterday":
                lines.append(f"### Trabajo reciente · {it.get('area')}")
                lines.append("_Pulsa `o` para abrir el documento fuente · `p` para trabajar con pi._")
                for ent in it.get("entries") or []:
                    when = f" _({ent['when']})_" if ent.get("when") == "hoy" else ""
                    src = f" · `{ent['source']}`" if ent.get("source") else ""
                    lines.append(f"- **{ent.get('headline')}**{when}{src}")
                    for hl in ent.get("highlights") or []:
                        lines.append(f"  - {hl}")
            elif rk == "ragu":
                r = it.get("ragu") or {}
                v = r.get("verdicts") or {}
                lines.append("### ragu & Embeddings Multimodales")
                lines.append(
                    f"**Índice:** {r.get('docs_indexed', 0)} docs · {r.get('pages_indexed', 0)} páginas · "
                    f"{r.get('mirrored_files', 0)} archivos espejo · {r.get('proposals_total', 0)} propuestas"
                )
                lines.append(
                    f"**Review sheet ({r.get('docs_read', 0)} leídos):** "
                    f"**{v.get('yes', 0)} sí** · {v.get('partial', 0)} parcial · {v.get('no', 0)} no"
                )
                for area, cnts in sorted((r.get("by_area") or {}).items()):
                    lines.append(f"- **{area}:** {cnts.get('yes', 0)} sí · {cnts.get('partial', 0)} parcial · {cnts.get('no', 0)} no")
                lines += ["", "#### Capacidades confirmadas"]
                for cap in r.get("capabilities") or []:
                    lines.append(f"- {cap}")
                if r.get("sample_yes"):
                    lines += ["", "#### Ejemplos verificados (`yes`)"]
                    for smp in r["sample_yes"]:
                        lines.append(f"- {smp}")
                if r.get("open_decisions"):
                    lines += ["", "#### Decisiones abiertas"]
                    for dec in r["open_decisions"]:
                        lines.append(f"- {dec}")
            elif rk == "proj_state":
                pkey = str(it.get("project") or "")
                st = it.get("state") or {}
                lines.append(f"### Estado · {it.get('area')}")
                if pkey == "bteb":
                    sc = st.get("shared_counts") or {}
                    lines.append(
                        f"**Tareas abiertas:** {len(st.get('open_tasks') or [])} ({st.get('overdue_count', 0)} vencidas) · "
                        f"**Compartidas:** Johann {sc.get('Johann', 0)} / Agentur {sc.get('Agentur', 0)} / Gemeinsam {sc.get('Gemeinsam', 0)} · "
                        f"**Correo BTEB:** {st.get('mail_count', 0)} · **Radar:** {st.get('radar_count', 0)}"
                    )
                    for t in (st.get("open_tasks") or [])[:8]:
                        lines.append(f"- T#{t['id']} {t['title']} ({t.get('due_date') or '—'})")
                    shared = st.get("shared_todos") or []
                    if shared:
                        lines += ["", "#### Lista compartida con Johann"]
                        for s in shared[:10]:
                            lines.append(f"- **[{s['owner']} · {s['id']}]** {s['title']} ({s.get('due') or '—'})")
                elif pkey == "aperto":
                    lines.append(
                        f"**Tareas abiertas:** {len(st.get('open_tasks') or [])} ({st.get('overdue_count', 0)} vencidas) · "
                        f"**Correo:** {st.get('mail_count', 0)} · **Radar:** {st.get('radar_count', 0)}"
                    )
                    for t in (st.get("open_tasks") or [])[:10]:
                        lines.append(f"- T#{t['id']} {t['title']} ({t.get('due_date') or '—'})")
                elif pkey == "afam":
                    if st.get("verdict"):
                        lines.append(f"**AFAM023 Liuto:** {st['verdict']}")
                    lines.append(f"**Tareas:** {len(st.get('open_tasks') or [])} · **Bandi activos:** {st.get('radar_count', 0)}")
                    for t in (st.get("open_tasks") or [])[:10]:
                        lines.append(f"- T#{t['id']} {t['title']} ({t.get('due_date') or '—'})")
            elif rk == "project":
                self._append_project_detail(lines, it)
        elif self.tab == "today":
            lines.append(f"### {'✓ ' if it.get('done') else ''}{it.get('title')}")
            lines.append(
                f"**Proyecto:** {it.get('project')}  ·  **Plazo:** {it.get('due') or '—'}  ·  "
                f"**Tiempo:** ~{it.get('minutes') or '?'} min"
            )
            who_waits = str(it.get("who_waits") or "").strip()
            if who_waits and not re.fullmatch(r"~?\s*\d+\s*(?:min|m)\.?", who_waits, re.I):
                lines.append(f"**Contexto:** {who_waits}")
            if it.get("source"):
                lines.append(f"**Fuente:** {it['source']}")
            decisions = self.today_data.get("decisions") or []
            if decisions:
                lines += ["", "#### Decisiones abiertas"]
                lines.extend(f"- {_clean_bullet(d)}" for d in decisions if _clean_bullet(d))
            verlauf = self.today_data.get("verlauf") or []
            if verlauf:
                lines += ["", "#### Registro de hoy"]
                lines.extend(f"- {_clean_bullet(v)}" for v in verlauf[-6:] if _clean_bullet(v))
        elif self.tab == "mail":
            banner = self._mail_status_banner()
            if banner:
                lines += [banner, ""]
            self._append_mail_detail(lines, it)
        elif self.tab in ("academic", "bteb", "aperto"):
            rk = str(it.get("_row_kind") or "radar")
            if rk == "project":
                self._append_project_detail(lines, it)
            elif rk == "recent":
                self._append_recent_detail(lines, it)
            elif rk == "task":
                self._append_task_detail(lines, it)
            elif rk == "mail":
                self._append_mail_detail(lines, it)
            elif rk == "shared":
                lines.append(f"### [{it.get('owner')} · {it.get('id')}] {it.get('title')}")
                lines.append(f"**Responsable:** {it.get('owner')}  ·  **Plazo:** {it.get('due') or '—'}")
                lines.append(f"**Fuente:** `{it.get('source') or 'PROJECTS/ManagementAgency-Todo-Shared.md'}`")
                lines += ["", "_Pulsa `o` para abrir la lista compartida completa · `p` para trabajar con pi._"]
            elif rk == "status":
                lines.append(f"### {it.get('title')}")
                if it.get("summary"):
                    lines += ["", str(it["summary"])]
                lines += ["", "_Pulsa `o` para abrir `HOMEOFFICE/office/AFAM-LIUTO.md`._"]
            else:
                self._append_radar_detail(lines, it)
        elif self.tab == "tasks":
            self._append_task_detail(lines, it)
        elif self.tab == "spine":
            lines.append(f"### {it.get('uid')} · {it.get('title')}")
            lines.append(
                f"**Proyecto:** {it.get('project')}  ·  **Tipo:** {it.get('kind')}  ·  "
                f"**Estado:** {it.get('status')}  ·  **Plazo:** {it.get('due_date') or '—'}"
            )
            if it.get("score") is not None:
                lines.append(f"**Puntos:** {it['score']}  ·  **Contado:** {'Sí' if it.get('counted') else 'No'}")
            if it.get("notes"):
                lines += ["", str(it["notes"])]
            m_err = self.spine_data.get("mirror_errors") or {}
            if m_err.get("count"):
                lines += ["", f"**Errores write-through:** {m_err['count']} (`{m_err.get('last', '')}`)"]
        elif self.tab == "dev":
            lines.append(f"### [{it.get('badge')}] {it.get('title')}")
            lines.append(f"**Sección:** {str(it.get('section') or '').upper()}  ·  **Estado:** {it.get('status')}")
            if it.get("summary"):
                lines += ["", str(it["summary"])]
            if it.get("detail"):
                lines += ["", f"```text\n{it['detail']}\n```"]
        elif self.tab == "brain":
            lines.append(f"### Línea {it.get('line')} · {it.get('plain') or it.get('text')}")
            lines.append(
                f"**Sección:** {it.get('section')}  ·  **Antigüedad:** {it.get('section_age')} días  ·  "
                f"**Firma:** {it.get('section_agent') or '—'}"
            )
            annots = it.get("annotations") or []
            if annots:
                lines += ["", "#### Anotaciones"]
                lines.extend(f"- {_clean_bullet(a)}" for a in annots if _clean_bullet(a))

        await md.update("\n".join(lines))

    def _quick_markdown(self) -> str:
        counts = self.status_data.get("counts") or {}
        by_desk = counts.get("by_desk") or {}
        decisions = self.today_data.get("decisions") or []
        shared = self.tasks_data.get("bteb_shared_todos") or []
        anna = self.tasks_data.get("anna_todos") or []
        ms = (self.overview_data or {}).get("mail_status") or {}
        gm = ms.get("gmail") or {}
        bt = ms.get("bteb") or {}
        ragu = (self.overview_data or {}).get("ragu") or {}

        lines = [
            f"**Tareas:** {counts.get('open_office_tasks', 0)} abiertas · {counts.get('waiting_office_tasks', 0)} espera · "
            f"**Radar:** Correo {by_desk.get('mail', 0)} · AFAM {by_desk.get('academic', 0)} · Agencia {by_desk.get('agency', 0)} · "
            f"**Pendientes IA:** {counts.get('pending_ai', 0)}",
            f"**Correo:** Gmail `{gm.get('generated_at') or '—'}` ({gm.get('unread', 0)} s/l) · "
            f"BTEB `{bt.get('generated_at') or '—'}` ({(bt.get('buckets') or {}).get('answer', 0)} resp)",
        ]
        if ragu.get("present"):
            v = ragu.get("verdicts") or {}
            lines.append(
                f"**ragu:** {ragu.get('docs_indexed', 0)} docs · {ragu.get('pages_indexed', 0)} pág · "
                f"review {v.get('yes', 0)}/{v.get('partial', 0)}/{v.get('no', 0)}"
            )
        lines += ["", "#### Decisiones hoy"]
        if decisions:
            lines.extend(f"- {_clean_bullet(d)}" for d in decisions[:5] if _clean_bullet(d))
        else:
            lines.append("_Sin decisiones abiertas._")
        if shared:
            lines += ["", "#### BTEB / Johann"]
            lines.extend(f"- [{s['owner']} · {s['id']}] {s['title']}" for s in shared[:4])
        elif anna:
            lines += ["", "#### BTEB / Johann"]
            lines.extend(f"- {_clean_bullet(j)}" for j in anna[:4] if _clean_bullet(j))
        return "\n".join(lines)

    # -------------------------------------------------------- Focus & Layout
    def _focus_window(self, win_id: str) -> None:
        self.focused_win = win_id
        self._apply_layout_classes()
        if win_id == "win-list":
            self.query_one("#main-table", DataTable).focus()
        elif win_id == "win-detail":
            self.query_one("#detail-scroll", VerticalScroll).focus()
        elif win_id == "win-plan":
            self.query_one("#plan-input", TextArea).focus()
        elif win_id == "win-pi" and self.pi_open:
            self.query_one("#pi-term").focus()

    def on_descendant_focus(self, event: Any) -> None:
        widget = getattr(event, "widget", None)
        if widget is None:
            return
        cur = widget
        while cur is not None:
            cid = getattr(cur, "id", None)
            if cid in ("win-list", "win-detail", "win-plan", "win-pi"):
                if self.focused_win != cid:
                    self.focused_win = cid
                    self._apply_layout_classes()
                break
            cur = getattr(cur, "parent", None)

    def _window_cycle(self) -> list[str]:
        wins = ["win-list", "win-detail", "win-plan"]
        if self.pi_open:
            wins.append("win-pi")
        return wins

    def action_focus_next_win(self) -> None:
        wins = self._window_cycle()
        idx = wins.index(self.focused_win) if self.focused_win in wins else 0
        self._focus_window(wins[(idx + 1) % len(wins)])

    def action_focus_prev_win(self) -> None:
        wins = self._window_cycle()
        idx = wins.index(self.focused_win) if self.focused_win in wins else 0
        self._focus_window(wins[(idx - 1) % len(wins)])

    def action_focus_list(self) -> None:
        self._focus_window("win-list")

    def action_focus_detail(self) -> None:
        self._focus_window("win-detail")

    def action_toggle_zoom(self) -> None:
        self.zoomed = not self.zoomed
        self._apply_layout_classes()
        self.call_after_refresh(self._render_table)
        self._set_status("Zoom activado (z restaura)." if self.zoomed else "Vista mosaico restaurada.")

    def action_toggle_rail(self) -> None:
        self.rail_open = not self.rail_open
        self.rail_pref = self.rail_open
        self._apply_layout_classes()
        self._render_topbar()
        self._render_compact_tabs()
        self._render_rail()
        self.call_after_refresh(self._render_table)
        self._persist_state()
        self._set_status("Menú lateral visible (b oculta)." if self.rail_open else "Menú lateral oculto (b muestra).")

    def action_toggle_quick(self) -> None:
        # Pulso y decisiones is a popup now; the docked slot belongs to pi.
        self.push_screen(QuickModal(self._quick_markdown()))

    def action_toggle_pi(self) -> None:
        self.pi_open = not self.pi_open
        if self.pi_open:
            self._set_status("Terminal pi visible · escribe dentro · Alt+Z zoom · Esc Esc al cockpit · i oculta.")
        else:
            if self.focused_win == "win-pi":
                self._focus_window("win-list")
            self._set_status("Terminal pi oculto (i lo muestra de nuevo; pi sigue trabajando).")
        self._apply_layout_classes()

    def action_move_down(self) -> None:
        if self.focused_win == "win-detail":
            self.query_one("#detail-scroll", VerticalScroll).scroll_down(animate=False)
        elif self.focused_win == "win-pi":
            pass
        else:
            self.query_one("#main-table", DataTable).action_cursor_down()

    def action_move_up(self) -> None:
        if self.focused_win == "win-detail":
            self.query_one("#detail-scroll", VerticalScroll).scroll_up(animate=False)
        elif self.focused_win == "win-pi":
            pass
        else:
            self.query_one("#main-table", DataTable).action_cursor_up()

    async def action_tab_idx(self, idx: int) -> None:
        if not (0 <= idx < len(TABS)):
            return
        if idx != self.tab_idx:
            self.selected_rows.clear()
        self.tab_idx = idx
        self._persist_state()
        if self.tab == "dev" and not self.dev_data:
            await self.reload_current_tab()
            return
        self._rebuild_views()
        await self._render_all()

    async def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if self._rebuilding or event.data_table.id != "main-table":
            return
        rows = self.view_rows.get(self.tab) or []
        if 0 <= event.cursor_row < len(rows):
            self.selected_keys[self.tab] = self._row_key(self.tab, rows[event.cursor_row])
            self._persist_state()
            await self._render_detail()
            await self._render_plan_pane()

    async def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        if self._rebuilding or event.data_table.id != "main-table":
            return
        self.action_open_selected()

    # -------------------------------------------------------- Search & Filters
    def action_open_search(self) -> None:
        bar = self.query_one("#search-bar", Horizontal)
        bar.add_class("visible")
        inp = self.query_one("#search-input", Input)
        inp.value = self.query
        inp.focus()

    async def action_clear_search(self) -> None:
        self.query_one("#search-bar", Horizontal).remove_class("visible")
        if self.query:
            self.query = ""
            self._persist_state()
            self._rebuild_views()
            await self._render_all()
            self._set_status("Búsqueda limpia.")
        self._focus_window("win-list")

    async def on_key(self, event: Any) -> None:
        if event.key == "escape":
            bar = self.query_one("#search-bar", Horizontal)
            if bar.has_class("visible"):
                await self.action_clear_search()
                event.stop()
            elif self.selected_rows:
                await self.action_clear_selection()
                event.stop()

    async def action_toggle_select(self) -> None:
        it = self.current_row()
        if not it:
            return
        key = self._entity_key(it)
        if not key:
            return
        if key in self.selected_rows:
            self.selected_rows.discard(key)
        else:
            self.selected_rows.add(key)
        self._render_table()
        self._render_action_strip()
        n = self._active_selected_count()
        self._set_status(
            f"▣ {n} seleccionados · m leer/no leer · x hecho · d descartar · Esc limpiar"
            if n
            else "Selección limpia."
        )

    async def action_clear_selection(self) -> None:
        self.selected_rows.clear()
        self._render_table()
        self._render_action_strip()
        self._set_status("Selección limpia.")

    async def action_toggle_read(self) -> None:
        rows = self._target_rows()
        keys = [self._entity_key(r) for r in rows if self._entity_key(r)]
        if not keys:
            self._set_status("Nada que marcar en esta vista.")
            return
        any_unread = any(self._is_unread(r) for r in rows)
        state = "read" if any_unread else "unread"
        try:
            res = await asyncio.to_thread(self.api.set_read_state, keys, state)
            self.reads_map = dict((res or {}).get("marks") or self.reads_map)
            self._rebuild_views()
            await self._render_all()
            lbl = "leídos" if state == "read" else "no leídos"
            self._set_status(f"{len(keys)} marcados como {lbl}.")
        except APIError as exc:
            self._set_status(f"Error marcando lectura: {exc}")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "search-input":
            self.query = event.value.strip()
            self.query_one("#search-bar", Horizontal).remove_class("visible")
            self._persist_state()
            self._rebuild_views()
            await self._render_all()
            self._set_status(f"Filtro: '{self.query}'" if self.query else "Búsqueda limpia.")
            self._focus_window("win-list")

    async def action_cycle_scope(self) -> None:
        order: list[str | None] = [None, "bteb", "aperto"]
        idx = order.index(self.project_scope) if self.project_scope in order else 0
        self.project_scope = order[(idx + 1) % len(order)]
        self._persist_state()
        self._rebuild_views()
        await self._render_all()
        lbl = projmod.PROJECT_LABELS.get(self.project_scope or "", "Todos")
        self._set_status(f"Foco global de proyecto: {lbl}")

    async def action_cycle_filter(self) -> None:
        if self.tab == "news":
            self.news_filter_idx = (self.news_filter_idx + 1) % len(NEWS_FILTERS)
            self._rebuild_views()
            await self._render_all()
            self._set_status(f"Noticias: {NEWS_FILTER_LABELS[self.news_filt]}")
            return
        if self.tab == "mail":
            self.mail_filter_idx = (self.mail_filter_idx + 1) % len(MAIL_FILTERS)
            self._rebuild_views()
            await self._render_all()
            self._set_status(f"Correo: {MAIL_FILTER_LABELS[self.mail_filt]}")
            return
        if self.tab in ("academic", "bteb", "aperto"):
            opts = BTEB_WS_FILTERS if self.tab == "bteb" else AP_AFAM_WS_FILTERS
            self.ws_filter_idx[self.tab] = (self.ws_filter_idx.get(self.tab, 0) + 1) % len(opts)
            self._rebuild_views()
            await self._render_all()
            self._set_status(f"{TAB_LABELS[self.tab]}: {WS_FILTER_LABELS[self.ws_filt(self.tab)]}")
            return
        if self.tab == "spine":
            self.spine_filter_idx = (self.spine_filter_idx + 1) % len(SPINE_FILTERS)
            await self.reload_current_tab()
            self._set_status(f"Vista Espina: {SPINE_FILTER_LABELS[self.spine_filt]}")
            return
        if self.tab == "dev":
            self.dev_filter_idx = (self.dev_filter_idx + 1) % len(DEV_FILTERS)
            self._rebuild_views()
            await self._render_all()
            self._set_status(f"Vista Dev: {DEV_FILTER_LABELS[self.dev_filt]}")
            return
        if self.tab == "brain":
            self.brain_filter_idx = (self.brain_filter_idx + 1) % len(BRAIN_FILTERS)
            await self.reload_current_tab()
            self._set_status(f"TASKS.md: {BRAIN_FILTER_LABELS[self.brain_filt]}")
            return
        self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
        self._persist_state()
        self._rebuild_views()
        await self._render_all()
        self._set_status(f"Filtro: {FILTER_LABELS[self.filt]}")

    async def action_cycle_sort(self) -> None:
        if self.tab not in DESK_TABS:
            self._set_status("Esta vista usa orden fijo.")
            return
        self.sort_idx = (self.sort_idx + 1) % len(SORTS)
        self._persist_state()
        self._rebuild_views()
        await self._render_all()
        self._set_status(f"Orden: {SORT_LABELS[self.sort_mode]}")

    async def action_toggle_hidden(self) -> None:
        if self.tab == "tasks":
            self.show_waiting = not self.show_waiting
            self._persist_state()
            self._rebuild_views()
            await self._render_all()
            self._set_status("Mostrando tareas En espera." if self.show_waiting else "Tareas En espera futuras ocultas.")
            return
        if self.tab in DESK_TABS:
            self.show_dismissed = not self.show_dismissed
            self._persist_state()
            await self.reload_current_tab()
            self._set_status("Mostrando descartados/sector." if self.show_dismissed else "Descartados ocultos.")

    async def action_reload_view(self) -> None:
        await self.reload_current_tab()
        self._set_status(f"Vista {TAB_LABELS[self.tab]} recargada.")

    def _row_kind(self, it: dict[str, Any] | None) -> str:
        if not it:
            return ""
        if it.get("_row_kind"):
            return str(it["_row_kind"])
        if self.tab == "mail":
            return "mail"
        if self.tab == "tasks":
            return "task"
        if self.tab in ("academic", "bteb", "aperto"):
            return "radar"
        return self.tab

    # -------------------------------------------------------- Mutations + Undo
    async def action_star_item(self) -> None:
        rows = [r for r in self._target_rows() if self._row_kind(r) in ("mail", "radar")]
        if not rows:
            self._set_status("Destacar solo aplica a correos y noticias del radar.")
            return
        all_starred = all(str(r.get("user_state") or "new") == "starred" for r in rows)
        new_state = "new" if all_starred else "starred"
        try:
            for it in rows:
                prev = str(it.get("user_state") or "new")
                await asyncio.to_thread(self.api.set_item_state, int(it["id"]), new_state)
                self.undo_stack.append(("item", int(it["id"]), prev))
            self.undo_stack = self.undo_stack[-20:]
            await self.reload_current_tab()
            self._set_status(f"{len(rows)} → {new_state} (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    async def action_dismiss_item(self) -> None:
        rows = [r for r in self._target_rows() if self._row_kind(r) in ("mail", "radar")]
        if not rows:
            self._set_status("Descartar solo aplica a correos y noticias del radar.")
            return
        try:
            for it in rows:
                prev = str(it.get("user_state") or "new")
                await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "dismissed")
                self.undo_stack.append(("item", int(it["id"]), prev))
            self.undo_stack = self.undo_stack[-20:]
            await self.reload_current_tab()
            self._set_status(f"{len(rows)} descartados (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    async def action_complete_row(self) -> None:
        rows = self._target_rows()
        if not rows:
            return
        done_n = 0
        try:
            for it in rows:
                rk = self._row_kind(it)
                if self.tab == "today":
                    res = await asyncio.to_thread(self.api.toggle_today, int(it["id"]))
                    done_n += 1
                elif rk == "mail":
                    prev = str(it.get("user_state") or "new")
                    await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "applied")
                    self.undo_stack.append(("item", int(it["id"]), prev))
                    done_n += 1
                elif rk == "radar":
                    prev = str(it.get("user_state") or "new")
                    await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "approved")
                    self.undo_stack.append(("item", int(it["id"]), prev))
                    done_n += 1
                elif rk == "task":
                    await asyncio.to_thread(self.api.done_task, int(it["id"]))
                    self.undo_stack.append(("task", int(it["id"]), "open"))
                    done_n += 1
                elif self.tab == "brain":
                    res = await asyncio.to_thread(self.api.done_brain, int(it["line"]))
                    if res.get("ok"):
                        done_n += 1
            self.undo_stack = self.undo_stack[-20:]
            if done_n:
                await self.reload_current_tab()
                self._set_status(f"{done_n} filas marcadas como hechas/respondidas (U deshace)")
            else:
                self._set_status("Esta fila es de solo lectura (pulsa o para abrir).")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    def action_annotate_row(self) -> None:
        it = self.current_row()
        rk = self._row_kind(it)
        if rk == "task":
            if not it:
                return
            tid = int(it["id"])

            def _done(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_task_note(tid, body), exclusive=False)

            title_txt = str(it.get("title") or "").strip()
            dest = f"Tareas › T#{tid}" + (f" · {title_txt}" if title_txt else "")
            self.push_screen(NoteModal(f"T#{tid}", destination=dest, subject=title_txt), _done)
        elif self.tab == "today":
            def _done_today(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_today_note(body), exclusive=False)

            self.push_screen(
                NoteModal(
                    "Hoy",
                    destination="Hoy › Registro de hoy (se añade al final del registro)",
                ),
                _done_today,
            )
        elif self.tab == "brain":
            if not it:
                return
            line = int(it["line"])

            def _done_brain(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_brain_note(line, body), exclusive=False)

            excerpt = str(it.get("text") or it.get("title") or "").strip()[:90]
            dest = f"Brain › TASKS.md, bajo la línea {line}"
            if excerpt:
                dest += f" · {excerpt}"
            self.push_screen(NoteModal(f"TASKS.md L{line}", destination=dest), _done_brain)
        else:
            self._set_status("Anotar disponible en Tareas (y filas de tarea), Hoy y Brain.")

    async def _save_task_note(self, tid: int, body: str) -> None:
        try:
            await asyncio.to_thread(self.api.add_task_note, tid, body, _author())
            await self.reload_current_tab()
            self._set_status(f"Nota guardada en T#{tid}.")
        except APIError as exc:
            self._set_status(f"Error anotando: {exc}")

    async def _save_today_note(self, body: str) -> None:
        try:
            await asyncio.to_thread(self.api.add_today_note, body, _author())
            await self.reload_current_tab()
            self._set_status("Nota añadida en ## Registro.")
        except APIError as exc:
            self._set_status(f"Error anotando Hoy: {exc}")

    async def _save_brain_note(self, line: int, body: str) -> None:
        try:
            await asyncio.to_thread(self.api.add_brain_note, line, body, f"ho tui · {_author()}")
            await self.reload_current_tab()
            self._set_status(f"Nota añadida bajo línea {line} de TASKS.md.")
        except APIError as exc:
            self._set_status(f"Error anotando Brain: {exc}")

    def action_new_task(self) -> None:
        if self.tab == "bteb":
            default_proj = "BTEB"
        elif self.tab == "aperto":
            default_proj = "Aperto"
        elif self.tab == "academic":
            default_proj = "AFAM"
        else:
            default_proj = projmod.PROJECT_LABELS.get(self.project_scope or "", "Aperto")

        def _done(res: dict[str, str] | None) -> None:
            if res:
                self.run_worker(self._create_task(res), exclusive=False)

        self.push_screen(TaskFormModal(mode="new", project=default_proj), _done)

    async def _create_task(self, res: dict[str, str]) -> None:
        try:
            created = await asyncio.to_thread(
                self.api.add_task,
                res["title"],
                project=res["project"],
                due_date=res["due_date"],
                notes=res["notes"],
            )
            self.tab_idx = TABS.index("tasks")
            await self.reload_current_tab()
            self._set_status(f"Creada tarea T#{created.get('id')}: {res['title']}")
        except APIError as exc:
            self._set_status(f"Error creando tarea: {exc}")

    async def action_edit_or_applied(self) -> None:
        rows = self._target_rows()
        if not rows:
            return
        it = rows[0]
        rk = self._row_kind(it)
        if rk in ("mail", "radar"):
            items = [r for r in rows if self._row_kind(r) in ("mail", "radar")]
            try:
                for r in items:
                    prev = str(r.get("user_state") or "new")
                    await asyncio.to_thread(self.api.set_item_state, int(r["id"]), "applied")
                    self.undo_stack.append(("item", int(r["id"]), prev))
                self.undo_stack = self.undo_stack[-20:]
                await self.reload_current_tab()
                self._set_status(f"{len(items)} marcados como aplicados (U deshace)")
            except APIError as exc:
                self._set_status(f"Error: {exc}")
            return
        if rk == "task":
            tid = int(it["id"])

            def _done(res: dict[str, str] | None) -> None:
                if res:
                    self.run_worker(self._apply_edit_task(tid, res), exclusive=False)

            self.push_screen(
                TaskFormModal(
                    mode="edit",
                    task_id=tid,
                    title=str(it.get("title") or ""),
                    project=str(it.get("project") or "General"),
                    due_date=str(it.get("due_date") or ""),
                    notes=str(it.get("notes") or ""),
                ),
                _done,
            )

    async def _apply_edit_task(self, tid: int, res: dict[str, str]) -> None:
        try:
            await asyncio.to_thread(self.api.edit_task, tid, **res)
            await self.reload_current_tab()
            self._set_status(f"Actualizada tarea T#{tid}.")
        except APIError as exc:
            self._set_status(f"Error editando: {exc}")

    async def action_wait_task(self) -> None:
        tasks = [r for r in self._target_rows() if self._row_kind(r) == "task"]
        if not tasks:
            self._set_status("Pendiente disponible en filas de tarea.")
            return
        if len(tasks) > 1:
            all_waiting = all(t.get("status") == "waiting" for t in tasks)
            try:
                for it in tasks:
                    tid = int(it["id"])
                    if all_waiting:
                        await asyncio.to_thread(self.api.reopen_task, tid)
                    else:
                        await asyncio.to_thread(self.api.wait_task, tid, waiting_on="", until_date="")
                        self.show_waiting = True
                await self.reload_current_tab()
                self._set_status(
                    f"{len(tasks)} tareas {'reabiertas' if all_waiting else 'en espera'} (U deshace)"
                )
            except APIError as exc:
                self._set_status(f"Error: {exc}")
            return
        it = tasks[0]
        tid = int(it["id"])
        if it.get("status") == "waiting":
            try:
                await asyncio.to_thread(self.api.reopen_task, tid)
                self.undo_stack.append(("task_unwait", tid, (it.get("waiting_on") or "", it.get("due_date") or "")))
                await self.reload_current_tab()
                self._set_status(f"T#{tid} reabierta (U deshace)")
            except APIError as exc:
                self._set_status(f"Error: {exc}")
            return

        def _done(res: dict[str, str] | None) -> None:
            if res:
                self.run_worker(self._park_task(tid, it, res), exclusive=False)

        self.push_screen(
            WaitModal(tid, waiting_on=str(it.get("waiting_on") or ""), due_date=str(it.get("due_date") or "")),
            _done,
        )

    async def _park_task(self, tid: int, orig: dict[str, Any], res: dict[str, str]) -> None:
        try:
            await asyncio.to_thread(
                self.api.wait_task,
                tid,
                waiting_on=res["waiting_on"],
                # Empty clears the follow-up date; None would preserve the old one.
                until_date=res["until_date"],
            )
            self.undo_stack.append(("task_wait", tid, str(orig.get("due_date") or "")))
            # Keep the just-parked task visible in 6:Tareas (parked waiting is
            # normally filtered out unless "mostrar en espera" is on).
            self.show_waiting = True
            await self.reload_current_tab()
            self._set_status(f"T#{tid} pendiente / en espera (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    def action_classify_row(self) -> None:
        rows = self._target_rows()
        if not rows:
            return
        it = rows[0]
        rk = self._row_kind(it)
        if self.tab in AGENCY_TABS and rk == "radar":
            radar_rows = [r for r in rows if self._row_kind(r) == "radar" and r.get("id") is not None]
            iid = int(radar_rows[0]["id"])
            ids = [int(r["id"]) for r in radar_rows]
            choices = [
                ("bteb", "BTEB", "b"),
                ("aperto", "Aperto", "a"),
                ("both", "Ambos", "m"),
                ("none", "Sector", "s"),
                ("", "Automático", "x"),
            ]

            def _done_item(proj: str | None) -> None:
                if proj is not None:
                    self.run_worker(self._save_items_project(ids, proj), exclusive=False)

            label = f"#{iid} · {it.get('title')}" if len(ids) == 1 else f"{len(ids)} filas seleccionadas"
            self.push_screen(ClassifyModal(label, choices), _done_item)
        elif rk == "task":
            task_rows = [r for r in rows if self._row_kind(r) == "task"]
            ids = [int(r["id"]) for r in task_rows]
            tid = ids[0]
            choices = [("BTEB", "BTEB", "b"), ("Aperto", "Aperto", "a"), ("BTEB+Aperto", "Ambos", "m")]

            def _done_task(proj: str | None) -> None:
                if proj:
                    mapped = {"bteb": "BTEB", "aperto": "Aperto", "both": "BTEB+Aperto"}.get(proj, proj)
                    self.run_worker(self._apply_tasks_project(ids, mapped), exclusive=False)

            label = f"T#{tid} · {it.get('title')}" if len(ids) == 1 else f"{len(ids)} tareas seleccionadas"
            self.push_screen(ClassifyModal(label, choices), _done_task)
        elif self.tab == "spine":
            uid = str(it.get("uid") or "")
            cur_proj = str(it.get("project") or "")
            choices = [("bteb", "BTEB", "b"), ("aperto", "Aperto", "a"), ("afam", "AFAM", "f")]

            def _done_spine(proj: str | None) -> None:
                if proj and proj != cur_proj:
                    self.run_worker(self._save_spine_project(uid, cur_proj, proj), exclusive=False)

            self.push_screen(ClassifyModal(f"{uid} (actual: {cur_proj})", choices), _done_spine)

    async def _save_items_project(self, ids: list[int], project: str) -> None:
        try:
            for iid in ids:
                await asyncio.to_thread(self.api.set_item_project, int(iid), project)
            await self.reload_current_tab()
            self._set_status(f"{len(ids)} ítems clasificados → {project or 'auto'}")
        except APIError as exc:
            self._set_status(f"Error clasificando: {exc}")

    async def _apply_tasks_project(self, ids: list[int], mapped: str) -> None:
        try:
            for tid in ids:
                await asyncio.to_thread(self.api.edit_task, int(tid), project=mapped)
            await self.reload_current_tab()
            self._set_status(f"{len(ids)} tareas → {mapped}")
        except APIError as exc:
            self._set_status(f"Error clasificando: {exc}")

    async def _save_item_project(self, iid: int, project: str) -> None:
        try:
            await asyncio.to_thread(self.api.set_item_project, iid, project)
            await self.reload_current_tab()
            self._set_status(f"#{iid} clasificado → {project or 'auto'}")
        except APIError as exc:
            self._set_status(f"Error clasificando: {exc}")

    async def _save_spine_project(self, uid: str, cur_proj: str, target_proj: str) -> None:
        try:
            res = await asyncio.to_thread(self.api.set_spine_project, uid, cur_proj, target_proj)
            await self.reload_current_tab()
            if res.get("firewall_blocked"):
                self._set_status(f"Cortafuegos: BTEB ↔ Aperto están aislados — {uid} sigue en {cur_proj}.")
            elif res.get("ok"):
                self._set_status(f"Espina: {uid} → {target_proj}.")
        except APIError as exc:
            self._set_status(f"Espina error: {exc}")

    async def action_undo_last(self) -> None:
        if not self.undo_stack:
            self._set_status("Nada que deshacer.")
            return
        kind, oid, prev = self.undo_stack.pop()
        try:
            if kind == "item":
                await asyncio.to_thread(self.api.set_item_state, int(oid), str(prev))
                self._set_status(f"Deshecho: #{oid} → {prev}")
            elif kind == "task":
                await asyncio.to_thread(self.api.reopen_task, int(oid))
                self._set_status(f"Deshecho: T#{oid} reabierta")
            elif kind == "task_wait":
                await asyncio.to_thread(self.api.reopen_task, int(oid))
                await asyncio.to_thread(self.api.edit_task, int(oid), due_date=str(prev or ""))
                self._set_status(f"Deshecho: T#{oid} abierta de nuevo")
            elif kind == "task_unwait":
                who, until = prev if isinstance(prev, tuple) else ("", "")
                await asyncio.to_thread(self.api.wait_task, int(oid), waiting_on=who, until_date=until)
                self._set_status(f"Deshecho: T#{oid} de vuelta a En espera")
            await self.reload_current_tab()
        except APIError as exc:
            self._set_status(f"Error al deshacer: {exc}")

    async def action_live_update(self) -> None:
        if self._update_polling:
            self._set_status("Ya hay una actualización en curso…")
            return
        try:
            res = await asyncio.to_thread(self.api.start_update, refresh_mail=True)
            st = res.get("state") or {}
            self._set_status(f"⟳ {st.get('status') or 'Actualizando…'}")
            self._update_polling = True
            self.run_worker(self._poll_update(), exclusive=False)
        except APIError as exc:
            self._set_status(f"Error iniciando actualización: {exc}")

    async def _poll_update(self) -> None:
        try:
            for _ in range(90):
                await asyncio.sleep(1.0)
                st = await asyncio.to_thread(self.api.get_update_status)
                if st.get("running"):
                    self._set_status(f"⟳ {st.get('status')}")
                    continue
                await self.reload_all()
                self._set_status(str(st.get("status") or "Actualización completada."))
                return
        except APIError as exc:
            self._set_status(f"Error consultando estado: {exc}")
        finally:
            self._update_polling = False

    async def action_migrate_spine(self) -> None:
        try:
            res = await asyncio.to_thread(self.api.migrate_spine)
            await self.reload_current_tab()
            self._set_status(f"Espina sincronizada: {res.get('tasks', 0)} tareas, {res.get('leads', 0)} leads.")
        except APIError as exc:
            self._set_status(f"Error sincronizando Espina: {exc}")

    async def action_snapshot_dev(self) -> None:
        try:
            res = await asyncio.to_thread(self.api.snapshot_dev)
            await self.reload_current_tab()
            self._set_status(f"Snapshot git guardado ({res.get('captured', 0)} repos).")
        except APIError as exc:
            self._set_status(f"Error snapshot: {exc}")

    # -------------------------------------------------------- Rex & Open Targets
    def _selected_targets(self) -> list[dict[str, str]]:
        it = self.current_row()
        if not it:
            return []
        targets = list(it.get("targets") or [])
        if self.tab == "brain":
            path = str(self.brain_data.get("path") or "")
            if path:
                return [{"kind": "file", "value": path, "line": str(it.get("line") or 0)}]
        if self.tab == "dev":
            tp = str(it.get("target_path") or "").strip()
            if tp:
                return [{"kind": "file", "value": tp}]
        if self.tab == "today" and not targets and self.today_data.get("path"):
            return [{"kind": "file", "value": str(self.today_data["path"])}]
        return targets

    def _spawn_rex_float(
        self,
        argv: list[str],
        *,
        cwd: str = "",
        label: str = "",
        keep_open: bool = True,
        focus: bool = False,
        slot: str = "viewer",
        mode: str = "float",
        split: str = "right",
        ratio: int = 40,
    ) -> bool:
        if not (panes.rex_block() and panes.rex()):
            return False
        body = panes.payload(
            argv,
            cwd=cwd,
            label=label,
            keep_open=keep_open,
            focus=focus,
            mode=mode,
            split=split,
            ratio=ratio,
            slot=slot,
            remote=False,
        )
        threading.Thread(target=panes.open_pane, args=(body,), name="ho-modern-pane", daemon=True).start()
        return True

    def action_open_selected(self) -> None:
        targets = self._selected_targets()
        if not targets:
            self._set_status("Esta fila no tiene enlace o archivo adjunto.")
            return
        t = targets[0]
        kind, val = str(t.get("kind") or "url"), str(t.get("value") or "")
        if kind == "file" and val.strip():
            low = val.lower()
            if not low.endswith(".pdf") and not low.startswith("file://"):
                line = int(t.get("line") or 0)
                self.push_screen(FileViewerModal(self.api, val, line=line, title=Path(val).name))
                self._set_status(f"Visor flotante: {Path(val).name} (j/k · PgDn · Esc)")
                return
        self._open_selected_external(targets)

    def action_open_external(self) -> None:
        targets = self._selected_targets()
        if not targets:
            self._set_status("Esta fila no tiene enlace o archivo adjunto.")
            return
        self._open_selected_external(targets)

    def _open_selected_external(self, targets: list[dict[str, str]]) -> None:
        t = targets[0]
        kind, val = str(t.get("kind") or "url"), str(t.get("value") or "")
        if kind == "url":
            if str(val).startswith("file://"):
                # BTEB mailbox: the message is a local .eml. Handing the file url to
                # LaunchServices opened Mail (and its Gmail inbox) — show the message
                # in the detail pane instead (user, 2026-12-15).
                self.action_focus_detail()
                self._set_status("Mensaje abierto en el panel de detalle")
                return
            _copy_clipboard(val)
            if sys.platform == "darwin":
                try:
                    subprocess.Popen(["open", val], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._set_status(f"Abierto en navegador + URL copiada: {val[:60]}")
                    return
                except OSError:
                    pass
            self._set_status(f"URL copiada: {val[:60]}")
            return

        local_path, is_local = map_remote_brain_path(val)
        line = int(t.get("line") or 0)
        if is_local:
            # The Rex pane runs outside this process, so it does not inherit the
            # launcher's PYTHONPATH; carry the app root with the command or
            # `python -m homeoffice.view` dies with ModuleNotFoundError.
            app_root = str(Path(__file__).resolve().parents[2])
            prev_pp = os.environ.get("PYTHONPATH", "")
            pythonpath = f"{app_root}:{prev_pp}" if prev_pp else app_root
            argv = ["env", f"PYTHONPATH={pythonpath}", sys.executable, "-m", "homeoffice.view", local_path]
            if line > 0:
                argv += ["--line", str(line)]
            cwd = str(Path(local_path).parent)
            if self._spawn_rex_float(argv, cwd=cwd, label=Path(local_path).name, keep_open=True, slot="viewer"):
                self._set_status(f"Visor flotante Rex abierto: {Path(local_path).name}")
                return
            _copy_clipboard(local_path)
            self._set_status(f"Ruta copiada (sin Rex): {local_path}")
        else:
            pi_host = os.environ.get("HOMEOFFICE_PI_HOST", "pi")
            remote_cmd = f"ho view {shlex.quote(val)}" + (f" --line {line}" if line > 0 else "")
            argv = ["ssh", "-t", pi_host, remote_cmd]
            if self._spawn_rex_float(argv, label=Path(val).name, keep_open=True, slot="viewer"):
                self._set_status(f"Visor remoto Rex (Pi): {Path(val).name}")
                return
            _copy_clipboard(val)
            self._set_status(f"Ruta Pi copiada: {val}")

    def action_copy_url(self) -> None:
        targets = self._selected_targets()
        if not targets:
            self._set_status("Nada que copiar en esta fila.")
            return
        _copy_clipboard(str(targets[0].get("value") or ""))
        self._set_status(f"Copiado: {str(targets[0].get('value') or '')[:60]}")

    def _agent_view_context(self, it: dict[str, Any]) -> dict[str, Any]:
        rows = self.view_rows.get(self.tab) or []
        try:
            idx = rows.index(it) + 1
        except ValueError:
            idx = 1
        visible: list[str] = []
        for r in rows[:60]:
            label = str(r.get("title") or r.get("plain") or r.get("text") or r.get("subject") or "").strip()
            ident = r.get("uid") or r.get("id") or r.get("line") or ""
            due = r.get("due_date") or r.get("due") or r.get("ai_deadline") or ""
            extra = " · ".join(x for x in (str(ident), str(r.get("classified_project") or r.get("project") or ""), str(due)) if x)
            visible.append(f"{label[:90]}" + (f" [{extra}]" if extra else ""))
        return {
            "selected_index": idx,
            "visible_count": len(rows),
            "filter": FILTER_LABELS.get(FILTERS[self.filter_idx], FILTERS[self.filter_idx]) if self.tab in DESK_TABS else self.spine_filter_idx,
            "sort": SORT_LABELS.get(SORTS[self.sort_idx], SORTS[self.sort_idx]) if self.tab in DESK_TABS else "",
            "scope": self.project_scope or "todos",
            "query": self.query or "",
            "focused_window": self.focused_win,
            "visible_rows": visible,
        }

    def _row_with_task_notes(self, it: dict[str, Any]) -> dict[str, Any]:
        """Copy of the row with append-only task notes and its live work plan."""
        row = dict(it)
        if self._row_kind(it) == "task":
            tid = str(it.get("id"))
            row["task_notes"] = list((self.tasks_data.get("notes_map") or {}).get(tid) or [])
        plan = self._plan_text_for_row(it)
        if plan:
            row["work_plan"] = plan
        return row

    async def action_work_with_pi(self) -> None:
        it = self.current_row()
        if not it:
            self._set_status("Selecciona una fila para trabajar con pi.")
            return
        await self._save_plan_current()
        # Clean real terminal in the docked workspace slot; the plan is handed to
        # pi as its first instruction when present.
        plan = self._plan_text_for_row(it)
        self._open_agent_pane(self._row_with_task_notes(it), self._selected_targets(), plan)

    def action_work_with_pi_popup(self) -> None:
        """The previous RPC console as a floating popup (Alt+P)."""
        it = self.current_row()
        if not it:
            self._set_status("Selecciona una fila para trabajar con pi.")
            return
        it = self._row_with_task_notes(it)
        targets = self._selected_targets()
        view = self._agent_view_context(it)
        work_dir = _agent_context_dir(self.tab, it, targets, view=view)
        title = str(it.get("title") or it.get("plain") or it.get("subject") or "fila")[:40]
        detail = " · ".join(
            x
            for x in (
                TAB_SHORT.get(self.tab, self.tab),
                str(it.get("classified_project") or it.get("project") or ""),
                str(it.get("due_date") or it.get("due") or ""),
                ", ".join(str(t.get("value") or "")[:50] for t in targets[:2]),
            )
            if x
        )
        self.push_screen(
            PiConsoleModal(
                work_dir=work_dir,
                instruction=self._plan_text_for_row(it),
                label=title,
                detail=detail,
            )
        )

    async def _start_agent_panel(self, work_dir: Path, instruction: str, title: str, detail: str) -> None:
        panel = self.query_one("#win-pi", PiTerminal)
        self.pi_open = True
        self._pi_work_dir = str(work_dir)
        self._apply_layout_classes()
        self._set_status(
            f"pi trabajando en el terminal inferior · {title[:40]} · Alt+Z zoom · Esc Esc al cockpit"
            if instruction.strip()
            else f"pi listo en el terminal inferior · {title[:40]} · escribe dentro · Alt+Z zoom · Esc Esc al cockpit"
        )
        await panel.start(work_dir=work_dir, instruction=instruction, label=title, detail=detail)
        try:
            self._focus_window("win-pi")
        except Exception:
            pass

    def _open_agent_pane(self, it: dict[str, Any], targets: list[dict[str, str]], instruction: str) -> None:
        pi_bin = shutil.which("pi") or "pi"
        it = dict(it)
        if instruction.strip():
            it["work_plan"] = instruction.strip()
        view = self._agent_view_context(it)
        work_dir = _agent_context_dir(self.tab, it, targets, view=view)
        title = str(it.get("title") or it.get("plain") or it.get("subject") or "fila")[:40]
        prompt = ""
        if instruction.strip():
            (work_dir / "INSTRUCTION.md").write_text(instruction.strip() + "\n", encoding="utf-8")
            prompt = (
                instruction.strip()
                + "\n\n[Contexto de ho tui: lee AGENTS.md y CONTEXT.md en este directorio. "
                + f"Fila seleccionada: {title}. Usa ho/API/brain según AGENTS.md y pide confirmación antes de acciones externas.]"
            )
        detail_parts = [
            x
            for x in (
                TAB_SHORT.get(self.tab, self.tab),
                str(it.get("classified_project") or it.get("project") or ""),
                str(it.get("due_date") or it.get("due") or ""),
                ", ".join(str(t.get("value") or "")[:50] for t in targets[:2]),
            )
            if x
        ]
        mode = (os.environ.get("HO_AGENT_MODE") or "internal").strip().lower()
        if mode in ("internal", "panel", "tui", ""):
            panel = self.query_one("#win-pi", PiTerminal)
            same_session = panel.running and self._pi_work_dir == str(work_dir)
            if same_session and instruction.strip():
                # Keep the running pi conversation: send the new brief to it
                # instead of restarting and losing its work.
                self.pi_open = True
                self._apply_layout_classes()
                short = " ".join(instruction.strip().split())[:260]
                line = (
                    f"Nuevo encargo en INSTRUCTION.md y AGENTS.md (fila: {title}): {short} "
                    "— léelo y ejecútalo; si falta algo, pregunta antes de suponer."
                )
                if panel.send_line(line):
                    self._set_status("pi sigue en la misma sesión: encargo enviado. Alt+Z zoom · Esc Esc al cockpit.")
                    try:
                        self._focus_window("win-pi")
                    except Exception:
                        pass
                    return
            self.run_worker(
                self._start_agent_panel(work_dir, prompt or instruction, title, " · ".join(detail_parts)),
                exclusive=False,
            )
            return
        if mode not in ("float", "split", "window"):
            mode = "split"
        argv = [pi_bin, "--", prompt] if prompt else [pi_bin]
        if self._spawn_rex_float(
            argv,
            cwd=str(work_dir),
            label=f"pi · {title}",
            keep_open=True,
            focus=True,
            slot="agent",
            mode=mode,
            split="right",
            ratio=45,
        ):
            self._set_status(f"pi abierto en panel ({mode}) con contexto de la fila.")
        else:
            self._set_status(f"Contexto de pi listo en {work_dir} (abre pi ahí).")

    # -------------------------------------------------------- Floating Modals
    def action_open_newsletter(self) -> None:
        self.push_screen(NewsletterModal(self.api, _copy_clipboard))

    def action_open_doctor(self) -> None:
        self.push_screen(DoctorModal(self.api))

    def action_open_chat(self) -> None:
        self.push_screen(ChatModal(self.api))

    def action_open_docs(self) -> None:
        def _open_doc(res: dict[str, Any]) -> None:
            pid = res.get("paperless_id")
            if pid:
                url = f"http://workstation:8000/documents/{pid}/details"
                _copy_clipboard(url)
                if sys.platform == "darwin":
                    subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._set_status(f"Paperless #{pid} abierto: {res.get('title')}")
                return
            raw_path = str(res.get("path") or "").strip()
            if raw_path:
                _copy_clipboard(raw_path)
                if sys.platform == "darwin" and Path(raw_path).is_file():
                    subprocess.Popen(["open", raw_path], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    self._set_status(f"Abierto ({res.get('engine', 'ragu')}): {Path(raw_path).name}")
                else:
                    self._set_status(f"Ruta copiada ({res.get('engine', 'ragu')}): {raw_path}")

        ragu_info = (self.overview_data or {}).get("ragu") or {}
        self.push_screen(DocSearchModal(self.api, _open_doc, ragu_info=ragu_info))

    def action_open_contacts(self) -> None:
        self.push_screen(ContactsModal(self.api))

    def action_toggle_ai(self) -> None:
        """Show/hide the AI summary in the detail pane — on request, not always."""
        self.show_ai = not self.show_ai
        self._set_status("Resumen IA visible" if self.show_ai else "Resumen IA oculto")
        self.run_worker(self._render_detail())

    def action_open_help(self) -> None:
        self.push_screen(HelpModal())

    def action_open_workspaces(self) -> None:
        entries = [
            (idx, tname, TAB_LABELS[tname].split(":", 1)[1], len(self.view_rows.get(tname) or []))
            for idx, tname in enumerate(TABS)
        ]

        def _done(choice: int | None) -> None:
            if isinstance(choice, int) and 0 <= choice < len(TABS):
                self.run_worker(self.action_tab_idx(choice))

        self.push_screen(WorkspacesModal(entries, active_idx=self.tab_idx), _done)

    # -------------------------------------------------------- Command Palette
    def palette_commands(self) -> list[tuple[str, str, Callable[[], None]]]:
        cmds: list[tuple[str, str, Callable[[], None]]] = [
            ("Zoom ventana / Toggle zoom (z)", "Maximizar o restaurar el panel con foco (en el terminal pi: Alt+Z)", self.action_toggle_zoom),
            ("Barra lateral / Toggle sidebar (b)", "Mostrar u ocultar el menú lateral de escritorios", self.action_toggle_rail),
            ("Pulso y decisiones (W)", "Abrir el popup de pulso y decisiones", self.action_toggle_quick),
            ("Mostrar/ocultar terminal pi (i)", "Mostrar u ocultar el terminal de pi en el panel inferior", self.action_toggle_pi),
            ("Foco: Lista", "Llevar el foco a la lista de filas", self.action_focus_list),
            ("Foco: Detalle", "Llevar el foco al panel de detalle", self.action_focus_detail),
            ("Cambiar foco de ventana (Tab / h / l)", "Ciclar foco entre Lista, Detalle y Terminal pi", self.action_focus_next_win),
            ("Buscar en vista / Search (/)", "Filtrar filas por texto en la pestaña actual", self.action_open_search),
            ("Nueva tarea / New task (n)", "Crear tarea en la oficina (SQLite + Espina)", self.action_new_task),
            ("Anotar / Add note (a)", "Añadir comentario append-only (Tareas/Hoy/Brain)", self.action_annotate_row),
            ("Abrir elemento / Open (o / Enter)", "Abrir archivo en ventana flotante desplazable o URL en navegador", self.action_open_selected),
            ("Abrir en visor externo Rex (Alt+O)", "Abrir el archivo en un panel flotante Rex (ho view)", self.action_open_external),
            ("Seleccionar fila (Espacio)", "Marcar/desmarcar la fila para acciones en lote", lambda: self.run_worker(self.action_toggle_select())),
            ("Limpiar selección (Esc)", "Deseleccionar todas las filas", lambda: self.run_worker(self.action_clear_selection())),
            ("Leer / No leer (m)", "Alternar leído/no leído en la fila o selección", lambda: self.run_worker(self.action_toggle_read())),
            ("Abrir pi en terminal (p)", "Terminal real de pi en el panel inferior con el contexto y el PLAN de la fila", lambda: self.run_worker(self.action_work_with_pi())),
            ("Guardar PLAN (Ctrl+S)", "Guardar el plan/encargo de la fila enfocada", lambda: self.run_worker(self.action_save_plan())),
            ("Enviar PLAN a pi (Alt+Enter)", "Guardar el plan y hacer que pi lo ejecute en una sesión persistente", lambda: self.run_worker(self.action_send_plan_pi())),
            ("Abrir pi en ventana flotante (Alt+P)", "Consola RPC flotante de pi con streaming y campos de texto", self.action_work_with_pi_popup),
            ("Clasificar proyecto / Classify (c)", "Asignar BTEB, Aperto, ambos o sector", self.action_classify_row),
            ("Foco global de proyecto / Scope (P)", "Ciclar foco Todos → BTEB → Aperto", lambda: self.run_worker(self.action_cycle_scope())),
            ("Boletín Matutino / Newsletter (N)", "Ver y regenerar el boletín diario", self.action_open_newsletter),
            ("Autodiagnóstico Doctor / Health (D)", "Revisar salud de BD, timers, AI y sync", self.action_open_doctor),
            ("Chat de Oficina / Assistant (C)", "Abrir ventana flotante de chat con la secretaria", self.action_open_chat),
            ("Buscar documentos / ragu & Paperless (F)", "Consultar archivo multimodal ragu o Paperless/AFAM", self.action_open_docs),
            ("Bóveda Contactos 15 años (K)", "Resumen 0% PII de contactos Gmail", self.action_open_contacts),
            ("Actualizar radar / Live update (u)", "Colectar fuentes + correo + triaje IA", lambda: self.run_worker(self.action_live_update())),
            ("Deshacer último cambio / Undo (U)", "Revertir el último cambio de estado", lambda: self.run_worker(self.action_undo_last())),
            ("Sincronizar Espina / Sync spine (S)", "Converger tareas y leads hacia office.db", lambda: self.run_worker(self.action_migrate_spine())),
            ("Snapshot git repos / Dev snapshot (Y)", "Guardar estado de los repositorios", lambda: self.run_worker(self.action_snapshot_dev())),
            ("Escritorios / Workspaces (g)", "Selector de todos los escritorios con número, nombre y contador", self.action_open_workspaces),
            ("Ayuda y atajos / Help (?)", "Mostrar la guía completa de teclas y flujos", self.action_open_help),
        ]
        for idx, tname in enumerate(TABS):
            cmds.append(
                (
                    f"Ir a {TAB_LABELS[tname]}",
                    f"Cambiar al escritorio {TAB_LABELS[tname]}",
                    lambda i=idx: self.run_worker(self.action_tab_idx(i)),
                )
            )
        return cmds

    # -------------------------------------------------------- Click Handlers
    async def _handle_click_id(self, bid: str) -> None:
        for prefix in ("rail-tab-",):
            if bid.startswith(prefix):
                tname = bid[len(prefix) :]
                if tname in TABS:
                    await self.action_tab_idx(TABS.index(tname))
                    self._focus_window("win-list")
                return
        if bid == "workspace-switcher":
            self.action_open_workspaces()
            return
        if bid == "rail-scope":
            await self.action_cycle_scope()
        elif bid == "rail-tool-newsletter":
            self.action_open_newsletter()
        elif bid == "rail-tool-doctor":
            self.action_open_doctor()
        elif bid == "rail-tool-chat":
            self.action_open_chat()
        elif bid == "rail-tool-pi":
            self.action_toggle_pi()
        elif bid == "rail-tool-docs":
            self.action_open_docs()
        elif bid == "rail-tool-contacts":
            self.action_open_contacts()
        elif bid == "rail-tool-update":
            await self.action_live_update()
        elif bid == "rail-tool-help":
            self.action_open_help()
        elif bid in ("rail-tool-cmd", "dock-cmd"):
            self.action_command_palette()
        elif bid.startswith("rail-act-"):
            await self._run_rail_action(bid[len("rail-act-") :])
        elif bid == "act-open":
            self.action_open_selected()
        elif bid == "act-star":
            await self.action_star_item()
        elif bid == "act-read":
            await self.action_toggle_read()
        elif bid == "act-done":
            await self.action_complete_row()
        elif bid == "act-dismiss":
            await self.action_dismiss_item()
        elif bid == "act-note":
            self.action_annotate_row()
        elif bid == "act-proj":
            self.action_classify_row()
        elif bid == "act-wait":
            await self.action_wait_task()
        elif bid == "act-edit":
            await self.action_edit_or_applied()
        elif bid == "act-pi":
            await self.action_work_with_pi()
        elif bid == "plan-save":
            self.run_worker(self.action_save_plan(), exclusive=False)
        elif bid == "plan-send":
            self.run_worker(self.action_send_plan_pi(), exclusive=False)

    async def on_widget_clicked(self, event: WidgetClicked) -> None:
        await self._handle_click_id(event.control_id)


def run_modern_tui(
    api_url: str = "http://127.0.0.1:4003",
    *,
    initial_tab: str = "",
    initial_scope: str = "",
) -> int:
    app = HomeOfficeModernApp(api_url=api_url, initial_tab=initial_tab, initial_scope=initial_scope)
    app.run()
    return 0
