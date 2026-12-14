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
from textual.widgets import DataTable, Input, Markdown, Static

from .. import mail as mailmod
from .. import panes
from .. import projects as projmod
from .client import APIError, HomeOfficeAPI, map_remote_brain_path
from .commands import HomeOfficeCommandProvider
from .modals import (
    ChatModal,
    PiConsoleModal,
    QuickModal,
    ClassifyModal,
    ContactsModal,
    DocSearchModal,
    DoctorModal,
    HelpModal,
    NewsletterModal,
    NoteModal,
    TaskFormModal,
    WaitModal,
)
from .terminal import PiTerminal
from .widgets import ActionChip, CompactTab, RailItem, WidgetClicked

TABS = ("today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain")
TAB_LABELS = {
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
SORTS = ("smart", "deadline", "newest", "score")
SORT_LABELS = {"smart": "Relevancia", "deadline": "Plazo", "newest": "Recientes", "score": "Puntuación"}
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
        Binding("1", "tab_idx(0)", "1:Hoy", show=False),
        Binding("2", "tab_idx(1)", "2:Correo", show=False),
        Binding("3", "tab_idx(2)", "3:AFAM", show=False),
        Binding("4", "tab_idx(3)", "4:BTEB", show=False),
        Binding("5", "tab_idx(4)", "5:Aperto", show=False),
        Binding("6", "tab_idx(5)", "6:Tareas", show=False),
        Binding("7", "tab_idx(6)", "7:Espina", show=False),
        Binding("8", "tab_idx(7)", "8:Dev", show=False),
        Binding("9", "tab_idx(8)", "9:Brain", show=False),
        Binding("tab", "focus_next_win", "Ventana +", show=False),
        Binding("h", "focus_prev_win", "Ventana -", show=False),
        Binding("l", "focus_next_win", "Ventana +", show=False),
        Binding("j", "move_down", "Bajar", show=False),
        Binding("k", "move_up", "Subir", show=False),
        Binding("z", "toggle_zoom", "Zoom", show=False),
        Binding("b", "toggle_rail", "Barra lateral", show=False),
        Binding("W", "toggle_quick", "Panel rápido", show=False),
        Binding("ctrl+p", "command_palette", "Comandos", priority=True, show=False),
        Binding("space", "command_palette", "Comandos", show=False),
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
        self._last_narrow = False
        self.focused_win = "win-list"
        self.status_msg = "Listo · pulsa Ctrl+P para abrir la paleta de comandos"
        self.undo_stack: list[tuple[str, Any, Any]] = []
        self._rebuilding = False
        self._update_polling = False
        self._ready_event = asyncio.Event()

        self.status_data: dict[str, Any] = {}
        self.today_data: dict[str, Any] = {}
        self.items_raw: dict[str, list[dict[str, Any]]] = {"mail": [], "academic": [], "agency": []}
        self.tasks_data: dict[str, Any] = {}
        self.spine_data: dict[str, Any] = {}
        self.dev_data: dict[str, Any] = {}
        self.brain_data: dict[str, Any] = {}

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
            self.rail_open = bool(data["rail_open"])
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
            "rail_open": self.rail_open,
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
                for idx, tname in enumerate(TABS):
                    yield CompactTab(f"{idx + 1}", id=f"compact-tab-{tname}", classes="compact-pill")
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
                        yield ActionChip("★", id="act-star", classes="act-chip")
                        yield ActionChip("✓ Hecho", id="act-done", classes="act-chip")
                        yield ActionChip("✕", id="act-dismiss", classes="act-chip")
                        yield ActionChip("+ Nota", id="act-note", classes="act-chip")
                        yield ActionChip("⇄ Proy", id="act-proj", classes="act-chip")
                        yield ActionChip("◷", id="act-wait", classes="act-chip")
                        yield ActionChip("✎", id="act-edit", classes="act-chip")
                        yield ActionChip("pi", id="act-pi", classes="act-chip")
                    with VerticalScroll(id="detail-scroll"):
                        yield Markdown("Cargando…", id="detail-md")
                yield PiTerminal(id="win-pi", classes="tuios-win hidden-win")

        yield Static(self.status_msg, id="status-line")

        with Horizontal(id="dock"):
            yield Static("TUIOS", id="dock-mode")
            yield Static("1:Hoy", id="dock-active")
            yield Static("1-9:Vista · Tab:Foco · z:Zoom · W:Pulso · p:pi · /:Buscar", id="dock-keys")
            yield ActionChip("⌘ ^P", id="dock-cmd")
            yield Static(datetime.now().strftime("%H:%M"), id="dock-clock")

    async def on_mount(self) -> None:
        w = self.size.width or 120
        self._last_narrow = w < 104
        if self._last_narrow:
            self.rail_open = False
        self._apply_layout_classes()
        self.set_interval(30.0, self._tick_clock)
        await self.reload_all()
        self.call_after_refresh(self._render_table)
        self.query_one("#main-table", DataTable).focus()

    def on_resize(self, event: Any) -> None:
        w = int(getattr(event.size, "width", 0) or self.size.width or 120)
        narrow = w < 104
        if narrow != self._last_narrow:
            self._last_narrow = narrow
            self.rail_open = not narrow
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
        if tab == "spine":
            return str(row.get("uid") or row.get("id") or "")
        if tab == "brain":
            return str(row.get("line") or "")
        if tab == "dev":
            return f"{row.get('section')}:{row.get('title')}"
        return str(row.get("id") if row.get("id") is not None else row.get("title") or "")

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
                mail_items,
                acad_items,
                agency_wrapped,
                tasks_data,
                spine_data,
                brain_data,
            ) = await asyncio.gather(
                _call(self.api.get_status),
                _call(self.api.get_today),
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
            )
            self.status_data = status_data
            self.today_data = today_data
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
            if self.tab == "today":
                self.today_data = await asyncio.to_thread(self.api.get_today)
            elif self.tab in ("mail", "academic"):
                self.items_raw[self.tab] = list(
                    await asyncio.to_thread(
                        self.api.get_items, self.tab, include_dismissed=self.show_dismissed, limit=400
                    )
                    or []
                )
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
        except APIError as exc:
            self._set_status(f"Error recargando vista: {exc}")
        self._rebuild_views()
        await self._render_all()

    def _rebuild_views(self) -> None:
        t_rows = list(self.today_data.get("items") or [])
        if self.filt == "top":
            t_rows = [r for r in t_rows if not r.get("done")]
        elif self.filt == "starred":
            t_rows = [r for r in t_rows if r.get("must") or r.get("approval")]
        if self.query:
            t_rows = [r for r in t_rows if _matches_query(r, self.query)]
        self.view_rows["today"] = [r for r in t_rows if self._scope_allows(r.get("project"))]

        for desk in DESK_TABS:
            src = "agency" if desk in PROJECT_TABS else desk
            raw = list(self.items_raw.get(src) or [])
            if desk in PROJECT_TABS:
                raw = [x for x in raw if self._item_in_project_tab(x, desk)]
            if self.filt == "top":
                raw = [x for x in raw if _is_top_item(x) or x.get("user_state") in ("starred", "approved", "applied")]
            elif self.filt == "starred":
                raw = [x for x in raw if x.get("user_state") in ("starred", "approved", "applied")]
            if self.query:
                raw = [x for x in raw if _matches_query(x, self.query)]
            raw = _sort_items(raw, self.sort_mode)
            if desk in PROJECT_TABS:
                raw.sort(key=lambda it: 1 if not it.get("classified_project") else 0)
            self.view_rows[desk] = raw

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

        for win in (w_list, w_detail, w_pi):
            win.set_class(win.id == self.focused_win, "focused-win")

        mode_lbl = "ZOOM" if self.zoomed else ("PI" if self.pi_open else "TUIOS")
        self.query_one("#dock-mode", Static).update(mode_lbl)

    async def _render_all(self) -> None:
        self._render_topbar()
        self._render_compact_tabs()
        self._render_rail()
        self._render_dock()
        self._render_action_strip()
        self._render_table()
        await self._render_detail()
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
        if self.tab in DESK_TABS or self.tab == "today":
            meta_bits.append(f"{FILTER_LABELS[self.filt]}")
        if self.tab in DESK_TABS:
            meta_bits.append(f"{SORT_LABELS[self.sort_mode]}")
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
        if self.rail_open:
            return
        for idx, tname in enumerate(TABS):
            pill = self.query_one(f"#compact-tab-{tname}", CompactTab)
            active = tname == self.tab
            name = TAB_LABELS[tname].split(":", 1)[1]
            pill.update(f"{idx + 1}:{name}" if active else str(idx + 1))
            pill.set_class(active, "active")

    def _render_rail(self) -> None:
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

    def _render_dock(self) -> None:
        cnt = len(self.view_rows.get(self.tab) or [])
        self.query_one("#dock-active", Static).update(f"{TAB_LABELS[self.tab]} ({cnt})")
        w = self.size.width or 120
        keys_txt = (
            "1-9:Vista · Tab:Foco · z:Zoom · W:Pulso · p:pi · /:Buscar"
            if w >= 100
            else "z:Zoom · W:Pulso · p:pi · /:Buscar · 1-9"
        )
        self.query_one("#dock-keys", Static).update(keys_txt)

    def _render_action_strip(self) -> None:
        spec: dict[str, tuple[str, ...]] = {
            "today": ("act-open", "act-done", "act-note", "act-pi"),
            "mail": ("act-open", "act-star", "act-done", "act-dismiss", "act-pi"),
            "academic": ("act-open", "act-star", "act-done", "act-dismiss", "act-pi"),
            "bteb": ("act-open", "act-star", "act-done", "act-dismiss", "act-proj", "act-pi"),
            "aperto": ("act-open", "act-star", "act-done", "act-dismiss", "act-proj", "act-pi"),
            "tasks": ("act-open", "act-done", "act-edit", "act-wait", "act-note", "act-pi"),
            "spine": ("act-open", "act-proj", "act-pi"),
            "dev": ("act-open", "act-pi"),
            "brain": ("act-open", "act-done", "act-note", "act-pi"),
        }
        visible = set(spec.get(self.tab, ("act-open", "act-pi")))
        done_chip = self.query_one("#act-done", ActionChip)
        dismiss_chip = self.query_one("#act-dismiss", ActionChip)
        if self.tab == "mail":
            done_chip.update("✓ Resp")
            dismiss_chip.update("✕ Desc")
        elif self.tab == "academic":
            done_chip.update("✓ Aprob")
            dismiss_chip.update("✕ Desc")
        elif self.tab in ("bteb", "aperto", "tasks"):
            done_chip.update("✓")
            dismiss_chip.update("✕")
        else:
            done_chip.update("✓ Hecho")
            dismiss_chip.update("✕")

        all_ids = (
            "act-open",
            "act-star",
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
        w_list.border_subtitle = "j/k · Enter · z"

        tbl = self.query_one("#main-table", DataTable)
        hint = self.query_one("#empty-hint", Static)
        avail = self._table_avail_width(tbl)
        self._rebuilding = True
        try:
            tbl.clear(columns=True)
            if self.tab == "today":
                # 4 cols: ✓(1) + Proy(6) + Venc(5) + cell_pad(8) -> +20
                tw = max(14, avail - 20)
                tbl.add_columns("✓", "Proy", "Venc", "Título")
                for idx, it in enumerate(rows):
                    due = str(it.get("due") or "")[5:10] or "—"
                    tbl.add_row(
                        Text("✓", style="#a6e3a1") if it.get("done") else Text("•", style="#5eead4"),
                        _proj_cell(it.get("project")),
                        Text(due[:5], style="#f9e2af" if due != "—" else "#6c7086"),
                        _trunc(it.get("title"), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab == "mail":
                # 4 cols: Est(3) + Plz(4) + Remit(10) + cell_pad(8)
                tw = max(14, avail - 23)
                tbl.add_columns("Est", "Plz", "Remit.", "Asunto")
                for idx, it in enumerate(rows):
                    st = {"starred": "★", "approved": "✓", "applied": "✓", "dismissed": "✕"}.get(
                        str(it.get("user_state") or ""), "·"
                    )
                    tbl.add_row(
                        st,
                        (_deadline_short(it) or "—")[:4],
                        _trunc(it.get("institution") or "—", 10),
                        _trunc(it.get("title"), tw),
                        key=self._row_key(self.tab, it) or str(idx),
                    )
            elif self.tab in ("academic", "bteb", "aperto"):
                # 5 cols: ★(1) + Pts(3) + Proy(6) + Plz(4) + cell_pad(10) -> +23
                tw = max(14, avail - 23)
                tbl.add_columns("★", "Pts", "Proy", "Plz", "Título")
                for idx, it in enumerate(rows):
                    st = {"starred": "★", "approved": "✓", "applied": "✓", "dismissed": "✕"}.get(
                        str(it.get("user_state") or ""), "·"
                    )
                    sc = str(it["ai_score"]) if it.get("ai_score") is not None else str(it.get("rule_priority") or "")[:3]
                    proj_cell = (
                        Text("AFAM", style="bold #89dceb")
                        if self.tab == "academic"
                        else _proj_cell(it.get("project_badge") or "—")
                    )
                    tbl.add_row(
                        st,
                        sc[:3],
                        proj_cell,
                        (_deadline_short(it) or "—")[:4],
                        _trunc(it.get("title"), tw),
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
                        _trunc(it.get("title"), tw),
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
                        _trunc(it.get("title"), tw),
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
                        _trunc(it.get("title"), tw),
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
                        _trunc(it.get("plain") or it.get("text"), tw),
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

        if self.tab == "today":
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
                lines += ["", "#### Decisiones para Alex"]
                lines.extend(f"- {_clean_bullet(d)}" for d in decisions if _clean_bullet(d))
            verlauf = self.today_data.get("verlauf") or []
            if verlauf:
                lines += ["", "#### Registro de hoy"]
                lines.extend(f"- {_clean_bullet(v)}" for v in verlauf[-6:] if _clean_bullet(v))
        elif self.tab == "mail":
            lines.append(f"### #{it.get('id')} · {it.get('title')}")
            meta = []
            meta.append("cuenta " + ("BTEB" if str(it.get("source")) == "bteb" else str(it.get("source") or "—")))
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
        elif self.tab in DESK_TABS:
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
        elif self.tab == "tasks":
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
        anna = self.tasks_data.get("anna_todos") or []

        lines = [
            f"**Tareas:** {counts.get('open_office_tasks', 0)} abiertas · {counts.get('waiting_office_tasks', 0)} espera · "
            f"**Radar:** Correo {by_desk.get('mail', 0)} · AFAM {by_desk.get('academic', 0)} · Agencia {by_desk.get('agency', 0)} · "
            f"**Pendientes IA:** {counts.get('pending_ai', 0)}",
            "",
            "#### Decisiones hoy",
        ]
        if decisions:
            lines.extend(f"- {_clean_bullet(d)}" for d in decisions[:4] if _clean_bullet(d))
        else:
            lines.append("_Sin decisiones abiertas._")
        if anna:
            lines += ["", "#### BTEB / Anna"]
            lines.extend(f"- {_clean_bullet(j)}" for j in anna[:3] if _clean_bullet(j))
        return "\n".join(lines)

    # -------------------------------------------------------- Focus & Layout
    def _focus_window(self, win_id: str) -> None:
        self.focused_win = win_id
        self._apply_layout_classes()
        if win_id == "win-list":
            self.query_one("#main-table", DataTable).focus()
        elif win_id == "win-detail":
            self.query_one("#detail-scroll", VerticalScroll).focus()
        elif win_id == "win-pi" and self.pi_open:
            self.query_one("#pi-term").focus()

    def on_descendant_focus(self, event: Any) -> None:
        widget = getattr(event, "widget", None)
        if widget is None:
            return
        cur = widget
        while cur is not None:
            cid = getattr(cur, "id", None)
            if cid in ("win-list", "win-detail", "win-pi"):
                if self.focused_win != cid:
                    self.focused_win = cid
                    self._apply_layout_classes()
                break
            cur = getattr(cur, "parent", None)

    def _window_cycle(self) -> list[str]:
        wins = ["win-list", "win-detail"]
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

    # -------------------------------------------------------- Mutations + Undo
    async def action_star_item(self) -> None:
        if self.tab not in DESK_TABS:
            return
        it = self.current_row()
        if not it:
            return
        prev = str(it.get("user_state") or "new")
        new_state = "new" if prev == "starred" else "starred"
        try:
            await asyncio.to_thread(self.api.set_item_state, int(it["id"]), new_state)
            self.undo_stack.append(("item", int(it["id"]), prev))
            self.undo_stack = self.undo_stack[-20:]
            await self.reload_current_tab()
            self._set_status(f"#{it['id']} → {new_state} (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    async def action_dismiss_item(self) -> None:
        if self.tab not in DESK_TABS:
            return
        it = self.current_row()
        if not it:
            return
        prev = str(it.get("user_state") or "new")
        try:
            await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "dismissed")
            self.undo_stack.append(("item", int(it["id"]), prev))
            self.undo_stack = self.undo_stack[-20:]
            await self.reload_current_tab()
            self._set_status(f"#{it['id']} descartado (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    async def action_complete_row(self) -> None:
        it = self.current_row()
        if not it:
            return
        try:
            if self.tab == "today":
                res = await asyncio.to_thread(self.api.toggle_today, int(it["id"]))
                await self.reload_current_tab()
                self._set_status(f"{'Marcada' if res.get('done') else 'Reabierta'}: {it.get('title')}")
            elif self.tab == "mail":
                prev = str(it.get("user_state") or "new")
                await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "applied")
                self.undo_stack.append(("item", int(it["id"]), prev))
                await self.reload_current_tab()
                self._set_status(f"Correo #{it['id']} marcado como respondido (U deshace)")
            elif self.tab in DESK_TABS:
                prev = str(it.get("user_state") or "new")
                await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "approved")
                self.undo_stack.append(("item", int(it["id"]), prev))
                await self.reload_current_tab()
                self._set_status(f"#{it['id']} aprobado (U deshace)")
            elif self.tab == "tasks":
                await asyncio.to_thread(self.api.done_task, int(it["id"]))
                self.undo_stack.append(("task", int(it["id"]), "open"))
                await self.reload_current_tab()
                self._set_status(f"Completada T#{it['id']} (U deshace)")
            elif self.tab == "brain":
                res = await asyncio.to_thread(self.api.done_brain, int(it["line"]))
                if res.get("ok"):
                    await self.reload_current_tab()
                    self._set_status(f"Línea {it['line']} marcada [x] en TASKS.md")
                else:
                    self._set_status(f"Error: {res.get('error')}")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    def action_annotate_row(self) -> None:
        it = self.current_row()
        if self.tab == "tasks":
            if not it:
                return
            tid = int(it["id"])

            def _done(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_task_note(tid, body), exclusive=False)

            self.push_screen(NoteModal(f"T#{tid}"), _done)
        elif self.tab == "today":
            def _done_today(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_today_note(body), exclusive=False)

            self.push_screen(NoteModal("Hoy · ## Registro"), _done_today)
        elif self.tab == "brain":
            if not it:
                return
            line = int(it["line"])

            def _done_brain(body: str | None) -> None:
                if body:
                    self.run_worker(self._save_brain_note(line, body), exclusive=False)

            self.push_screen(NoteModal(f"TASKS.md L{line}"), _done_brain)
        else:
            self._set_status("Anotar disponible en Tareas, Hoy y Brain.")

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
        it = self.current_row()
        if not it:
            return
        if self.tab in DESK_TABS:
            prev = str(it.get("user_state") or "new")
            try:
                await asyncio.to_thread(self.api.set_item_state, int(it["id"]), "applied")
                self.undo_stack.append(("item", int(it["id"]), prev))
                await self.reload_current_tab()
                self._set_status(f"#{it['id']} marcado como aplicado (U deshace)")
            except APIError as exc:
                self._set_status(f"Error: {exc}")
            return
        if self.tab == "tasks":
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
        if self.tab != "tasks":
            return
        it = self.current_row()
        if not it:
            return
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
                until_date=res["until_date"] or None,
            )
            self.undo_stack.append(("task_wait", tid, str(orig.get("due_date") or "")))
            await self.reload_current_tab()
            self._set_status(f"T#{tid} aparcada en En espera (U deshace)")
        except APIError as exc:
            self._set_status(f"Error: {exc}")

    def action_classify_row(self) -> None:
        it = self.current_row()
        if not it:
            return
        if self.tab in AGENCY_TABS:
            iid = int(it["id"])
            choices = [
                ("bteb", "BTEB", "b"),
                ("aperto", "Aperto", "a"),
                ("both", "Ambos", "m"),
                ("none", "Sector", "s"),
                ("", "Automático", "x"),
            ]

            def _done_item(proj: str | None) -> None:
                if proj is not None:
                    self.run_worker(self._save_item_project(iid, proj), exclusive=False)

            self.push_screen(ClassifyModal(f"#{iid} · {it.get('title')}", choices), _done_item)
        elif self.tab == "tasks":
            tid = int(it["id"])
            choices = [("BTEB", "BTEB", "b"), ("Aperto", "Aperto", "a"), ("BTEB+Aperto", "Ambos", "m")]

            def _done_task(proj: str | None) -> None:
                if proj:
                    mapped = {"bteb": "BTEB", "aperto": "Aperto", "both": "BTEB+Aperto"}.get(proj, proj)
                    self.run_worker(self._apply_edit_task(tid, {"project": mapped}), exclusive=False)

            self.push_screen(ClassifyModal(f"T#{tid} · {it.get('title')}", choices), _done_task)
        elif self.tab == "spine":
            uid = str(it.get("uid") or "")
            cur_proj = str(it.get("project") or "")
            choices = [("bteb", "BTEB", "b"), ("aperto", "Aperto", "a"), ("afam", "AFAM", "f")]

            def _done_spine(proj: str | None) -> None:
                if proj and proj != cur_proj:
                    self.run_worker(self._save_spine_project(uid, cur_proj, proj), exclusive=False)

            self.push_screen(ClassifyModal(f"{uid} (actual: {cur_proj})", choices), _done_spine)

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

    def action_work_with_pi(self) -> None:
        it = self.current_row()
        if not it:
            self._set_status("Selecciona una fila para trabajar con pi.")
            return
        # Clean real terminal in the docked workspace slot (no modal/popup).
        self._open_agent_pane(it, self._selected_targets(), "")

    def action_work_with_pi_popup(self) -> None:
        """The previous RPC console as a floating popup (Alt+P)."""
        it = self.current_row()
        if not it:
            self._set_status("Selecciona una fila para trabajar con pi.")
            return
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
                instruction="",
                label=title,
                detail=detail,
            )
        )

    async def _start_agent_panel(self, work_dir: Path, instruction: str, title: str, detail: str) -> None:
        panel = self.query_one("#win-pi", PiTerminal)
        self.pi_open = True
        self._apply_layout_classes()
        self._set_status(
            f"pi listo en el terminal inferior · {title[:40]} · escribe dentro · Alt+Z zoom · Esc Esc al cockpit"
        )
        await panel.start(work_dir=work_dir, instruction=instruction, label=title, detail=detail)
        try:
            self._focus_window("win-pi")
        except Exception:
            pass

    def _open_agent_pane(self, it: dict[str, Any], targets: list[dict[str, str]], instruction: str) -> None:
        pi_bin = shutil.which("pi") or "pi"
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
            self.run_worker(
                self._start_agent_panel(work_dir, instruction, title, " · ".join(detail_parts)),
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

        self.push_screen(DocSearchModal(self.api, _open_doc))

    def action_open_contacts(self) -> None:
        self.push_screen(ContactsModal(self.api))

    def action_toggle_ai(self) -> None:
        """Show/hide the AI summary in the detail pane — on request, not always."""
        self.show_ai = not self.show_ai
        self._set_status("Resumen IA visible" if self.show_ai else "Resumen IA oculto")
        self.run_worker(self._render_detail())

    def action_open_help(self) -> None:
        self.push_screen(HelpModal())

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
            ("Abrir elemento / Open (o / Enter)", "Abrir enlace en navegador o archivo en visor flotante Rex", self.action_open_selected),
            ("Abrir pi en terminal (p)", "Terminal real de pi en el panel inferior con el contexto exacto de la fila", self.action_work_with_pi),
            ("Abrir pi en ventana flotante (Alt+P)", "Consola RPC flotante de pi con streaming y campos de texto", self.action_work_with_pi_popup),
            ("Clasificar proyecto / Classify (c)", "Asignar BTEB, Aperto, ambos o sector", self.action_classify_row),
            ("Foco global de proyecto / Scope (P)", "Ciclar foco Todos → BTEB → Aperto", lambda: self.run_worker(self.action_cycle_scope())),
            ("Boletín Matutino / Newsletter (N)", "Ver y regenerar el boletín diario", self.action_open_newsletter),
            ("Autodiagnóstico Doctor / Health (D)", "Revisar salud de BD, timers, AI y sync", self.action_open_doctor),
            ("Chat de Oficina / Assistant (C)", "Abrir ventana flotante de chat con la secretaria", self.action_open_chat),
            ("Buscar documentos / Paperless (F)", "Consultar corpus Paperless/AFAM en Ryzen", self.action_open_docs),
            ("Bóveda Contactos 15 años (K)", "Resumen 0% PII de contactos Gmail", self.action_open_contacts),
            ("Actualizar radar / Live update (u)", "Colectar fuentes + correo + triaje IA", lambda: self.run_worker(self.action_live_update())),
            ("Deshacer último cambio / Undo (U)", "Revertir el último cambio de estado", lambda: self.run_worker(self.action_undo_last())),
            ("Sincronizar Espina / Sync spine (S)", "Converger tareas y leads hacia office.db", lambda: self.run_worker(self.action_migrate_spine())),
            ("Snapshot git repos / Dev snapshot (Y)", "Guardar estado de los repositorios", lambda: self.run_worker(self.action_snapshot_dev())),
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
        for prefix in ("rail-tab-", "compact-tab-"):
            if bid.startswith(prefix):
                tname = bid[len(prefix) :]
                if tname in TABS:
                    await self.action_tab_idx(TABS.index(tname))
                    self._focus_window("win-list")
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
        elif bid == "act-open":
            self.action_open_selected()
        elif bid == "act-star":
            await self.action_star_item()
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
            self.action_work_with_pi()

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
