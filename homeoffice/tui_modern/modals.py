"""Floating TUIOS-style modal windows for the modern HomeOffice cockpit."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, Callable

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Grid, Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import Button, DataTable, Input, Label, Markdown, RichLog, Select, Static, TextArea

from rich.markup import escape as _esc
from rich.text import Text

from .client import APIError, HomeOfficeAPI


class _BaseModal(ModalScreen[Any]):
    BINDINGS = [Binding("escape", "close", "Cerrar")]

    def action_close(self) -> None:
        self.dismiss(None)


class NewsletterModal(_BaseModal):
    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("q", "close", "Cerrar"),
        Binding("r", "refresh_nl", "Regenerar"),
    ]

    def __init__(self, api: HomeOfficeAPI, copy_fn: Callable[[str], None]) -> None:
        super().__init__()
        self.api = api
        self.copy_fn = copy_fn
        self._markdown = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="nl-win", classes="modal-win") as win:
            win.border_title = "BOLETÍN MATUTINO"
            win.border_subtitle = "r regenerar · c copiar · Esc cerrar"
            with VerticalScroll(classes="modal-scroll"):
                yield Markdown("Cargando boletín…", id="nl-md")
            with Horizontal(classes="modal-footer"):
                yield Button("↻ Regenerar (r)", id="nl-refresh", variant="primary")
                yield Button("Copiar texto", id="nl-copy")
                yield Button("Cerrar (Esc)", id="nl-close")

    async def on_mount(self) -> None:
        await self._load(refresh=False)

    async def _load(self, *, refresh: bool) -> None:
        md_widget = self.query_one("#nl-md", Markdown)
        win = self.query_one("#nl-win", Vertical)
        try:
            if refresh:
                await asyncio.to_thread(self.api.refresh_newsletter)
            data = await asyncio.to_thread(self.api.get_newsletter)
            self._markdown = str(data.get("markdown") or "_Sin boletín disponible._")
            win.border_title = f"BOLETÍN · {data.get('file') or 'hoy'}"
            await md_widget.update(self._markdown)
        except APIError as exc:
            await md_widget.update(f"**Error cargando boletín:** `{exc}`")

    async def action_refresh_nl(self) -> None:
        await self._load(refresh=True)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "nl-refresh":
            await self._load(refresh=True)
        elif event.button.id == "nl-copy":
            if self._markdown:
                self.copy_fn(self._markdown)
                self.notify("Boletín copiado al portapapeles.")
        else:
            self.dismiss(None)


class DoctorModal(_BaseModal):
    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("q", "close", "Cerrar"),
        Binding("r", "reload", "Refrescar"),
    ]

    def __init__(self, api: HomeOfficeAPI) -> None:
        super().__init__()
        self.api = api

    def compose(self) -> ComposeResult:
        with Vertical(id="doc-win", classes="modal-win") as win:
            win.border_title = "AUTODIAGNÓSTICO · DOCTOR"
            win.border_subtitle = "r refrescar · Esc cerrar"
            with VerticalScroll(classes="modal-scroll"):
                yield Markdown("Ejecutando chequeos…", id="doctor-md")
            with Horizontal(classes="modal-footer"):
                yield Button("↻ Refrescar (r)", id="doc-refresh", variant="primary")
                yield Button("Cerrar (Esc)", id="doc-close")

    async def on_mount(self) -> None:
        await self._load()

    async def _load(self) -> None:
        md = self.query_one("#doctor-md", Markdown)
        win = self.query_one("#doc-win", Vertical)
        try:
            rep = await asyncio.to_thread(self.api.get_doctor)
            ok = bool(rep.get("ok")) and int(rep.get("warnings") or 0) == 0
            badge = "TODO EN VERDE" if ok else f"{rep.get('errors', 0)} errores · {rep.get('warnings', 0)} avisos"
            win.border_title = f"DOCTOR · {badge}"
            lines = [f"### Estado general: **{badge}**", ""]
            for chk in rep.get("checks") or []:
                st = str(chk.get("status") or "info").upper()
                icon = "✅" if st == "OK" else ("⚠️" if st == "WARN" else "❌")
                lines.append(f"- {icon} **[{st}] {chk.get('name')}** — {chk.get('summary')}")
                if chk.get("fix"):
                    lines.append(f"  - *Solución:* `{chk['fix']}`")
            await md.update("\n".join(lines))
        except APIError as exc:
            await md.update(f"**Error al consultar Doctor:** `{exc}`")

    async def action_reload(self) -> None:
        await self._load()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "doc-refresh":
            await self._load()
        else:
            self.dismiss(None)


class QuickModal(_BaseModal):
    """Pulso y decisiones as a floating popup (the docked slot is pi's)."""

    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("W", "close", "Cerrar"),
        Binding("w", "close", "Cerrar"),
    ]

    def __init__(self, markdown: str) -> None:
        super().__init__()
        self.markdown = markdown or "_Sin datos de pulso todavía._"

    def compose(self) -> ComposeResult:
        with Vertical(id="quick-win", classes="modal-win") as win:
            win.border_title = "3 · PULSO Y DECISIONES"
            win.border_subtitle = "W/Esc cerrar"
            with VerticalScroll(classes="modal-scroll"):
                yield Markdown(self.markdown, id="quick-md")


class FileViewerModal(_BaseModal):
    """Read-only floating document viewer with proper wrapping and scroll.

    Opened from project cards, recent work, tasks and any file target. Fetches
    the document through `/api/file` so it works identically on the Pi and on a
    client machine without needing a Rex round-trip.
    """

    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("q", "close", "Cerrar"),
        Binding("j", "scroll_down", show=False),
        Binding("k", "scroll_up", show=False),
        Binding("pagedown", "page_down", show=False),
        Binding("pageup", "page_up", show=False),
        Binding("g", "scroll_top", show=False),
        Binding("G", "scroll_bottom", show=False),
        Binding("r", "reload", "Recargar"),
    ]

    def __init__(self, api: HomeOfficeAPI, path: str, *, line: int = 0, title: str = "") -> None:
        super().__init__()
        self.api = api
        self.path = str(path or "")
        self.line = max(0, int(line or 0))
        self._title = title or Path(self.path).name or "documento"
        self._raw = ""

    def compose(self) -> ComposeResult:
        with Vertical(id="fv-win", classes="modal-win file-win") as win:
            win.border_title = f"VISOR · {self._title[:60]}"
            win.border_subtitle = "j/k · PgUp/PgDn · g/G · r recargar · Esc cerrar"
            with VerticalScroll(id="fv-scroll", classes="modal-scroll"):
                yield Markdown("Cargando…", id="fv-md")
                yield Static("", id="fv-code", markup=False)
            with Horizontal(classes="modal-footer"):
                yield Button("↻ Recargar (r)", id="fv-reload", variant="primary")
                yield Button("Cerrar (Esc)", id="fv-close")

    async def on_mount(self) -> None:
        await self._load()

    async def _load(self) -> None:
        md = self.query_one("#fv-md", Markdown)
        code = self.query_one("#fv-code", Static)
        win = self.query_one("#fv-win", Vertical)
        try:
            data = await asyncio.to_thread(self.api.get_file, self.path)
        except APIError as exc:
            md.remove_class("file-hidden")
            code.add_class("file-hidden")
            await md.update(f"**No se pudo abrir el documento:** `{exc}`")
            return
        self._raw = str(data.get("content") or "")
        name = str(data.get("name") or self._title)
        win.border_title = f"VISOR · {name[:52]} · {data.get('lines', 0)} líneas"
        if data.get("markdown"):
            code.add_class("file-hidden")
            md.remove_class("file-hidden")
            await md.update(self._raw or "_Archivo vacío._")
        else:
            md.add_class("file-hidden")
            code.remove_class("file-hidden")
            code.update(Text(self._raw or "(archivo vacío)"))
        if self.line > 1:
            self.call_after_refresh(self._scroll_to_line)

    def _scroll_to_line(self) -> None:
        sc = self.query_one("#fv-scroll", VerticalScroll)
        sc.scroll_to(y=max(0, self.line - 2), animate=False)

    def _scroll(self, delta: int) -> None:
        self.query_one("#fv-scroll", VerticalScroll).scroll_relative(y=delta, animate=False)

    def action_scroll_down(self) -> None:
        self._scroll(1)

    def action_scroll_up(self) -> None:
        self._scroll(-1)

    def action_page_down(self) -> None:
        self._scroll(12)

    def action_page_up(self) -> None:
        self._scroll(-12)

    def action_scroll_top(self) -> None:
        self.query_one("#fv-scroll", VerticalScroll).scroll_home(animate=False)

    def action_scroll_bottom(self) -> None:
        self.query_one("#fv-scroll", VerticalScroll).scroll_end(animate=False)

    async def action_reload(self) -> None:
        await self._load()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "fv-reload":
            await self._load()
        elif event.button.id == "fv-close":
            self.dismiss(None)


class ChatModal(_BaseModal):
    def __init__(self, api: HomeOfficeAPI) -> None:
        super().__init__()
        self.api = api
        self._sending = False

    def compose(self) -> ComposeResult:
        with Vertical(id="chat-win", classes="modal-win") as win:
            win.border_title = "ASISTENTE DE OFICINA · CHAT"
            win.border_subtitle = "Enter enviar · Esc cerrar"
            yield RichLog(id="chat-log", wrap=True, markup=True)
            with Horizontal(id="chat-row"):
                yield Input(placeholder="Escribe en español al asistente…", id="chat-input")
                yield Button("Enviar", id="chat-send", variant="primary")
            with Horizontal(classes="modal-footer"):
                yield Static("", id="chat-status")
                yield Button("Cerrar (Esc)", id="chat-close")

    async def on_mount(self) -> None:
        self.query_one("#chat-input", Input).focus()
        log = self.query_one("#chat-log", RichLog)
        win = self.query_one("#chat-win", Vertical)
        try:
            data = await asyncio.to_thread(self.api.get_chat_history, "office", 24)
            win.border_subtitle = f"{data.get('model') or 'local'} · {data.get('tools') or ''} · Esc cerrar"
            msgs = data.get("messages") or []
            if not msgs:
                log.write("[dim]Sin mensajes aún. Escribe abajo y pulsa Enter.[/dim]")
            for m in msgs:
                role = m.get("role")
                who = "[bold #5eead4]Tú[/]" if role == "user" else "[bold #cba6f7]Oficina[/]"
                log.write(f"{who}: {m.get('text') or ''}")
        except APIError as exc:
            log.write(f"[bold #f38ba8]Error cargando historial:[/] {exc}")

    async def _send(self) -> None:
        if self._sending:
            return
        inp = self.query_one("#chat-input", Input)
        msg = inp.value.strip()
        if not msg:
            return
        inp.value = ""
        log = self.query_one("#chat-log", RichLog)
        status = self.query_one("#chat-status", Static)
        log.write(f"[bold #5eead4]Tú[/]: {msg}")
        status.update("Pensando…")
        self._sending = True
        try:
            res = await asyncio.to_thread(self.api.send_chat, msg, "office")
            reply = str(res.get("reply") or "")
            secs = res.get("seconds") or "?"
            log.write(f"[bold #cba6f7]Oficina ({secs}s)[/]: {reply}")
            status.update("" if res.get("ok", True) else "Aviso: revisa registro")
        except APIError as exc:
            log.write(f"[bold #f38ba8]Error:[/] {exc}")
            status.update("Error de red")
        finally:
            self._sending = False

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "chat-input":
            await self._send()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "chat-send":
            await self._send()
        elif event.button.id == "chat-close":
            self.dismiss(None)


class DocSearchModal(_BaseModal):
    ENGINES = ("auto", "ragu", "paperless")
    ENGINE_LABELS = {
        "auto": "Auto (ragu→Paperless)",
        "ragu": "ragu (multimodal)",
        "paperless": "Paperless (Ryzen)",
    }

    def __init__(
        self,
        api: HomeOfficeAPI,
        open_cb: Callable[[dict[str, Any]], None],
        ragu_info: dict[str, Any] | None = None,
    ) -> None:
        super().__init__()
        self.api = api
        self.open_cb = open_cb
        self.ragu_info = ragu_info or {}
        self._engine_idx = 0
        self._results: list[dict[str, Any]] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="docs-win", classes="modal-win") as win:
            win.border_title = "BUSCAR DOCUMENTOS · RAGU MULTIMODAL / PAPERLESS"
            win.border_subtitle = "Enter buscar · Esc cerrar"
            r = self.ragu_info
            if r.get("present"):
                v = r.get("verdicts") or {}
                banner = (
                    f"ragu: {r.get('docs_indexed', 0)} docs · {r.get('pages_indexed', 0)} pág · "
                    f"Qwen3-VL-Embedding-8B + chandra-ocr-2 · review: {v.get('yes', 0)} sí / "
                    f"{v.get('partial', 0)} parcial"
                )
            else:
                banner = "Busca por contenido visual y texto (ragu en Mac) o Paperless (Ryzen)"
            yield Static(banner, id="pi-sub")
            with Horizontal(id="doc-search-row"):
                yield Input(placeholder="Palabra clave o pregunta (Ferrara, Porpora, contrato…)", id="doc-query")
                yield Button(self.ENGINE_LABELS[self.ENGINES[0]], id="doc-engine")
                yield Button("Buscar", id="doc-go", variant="primary")
            yield DataTable(id="doc-table", cursor_type="row")
            with Horizontal(classes="modal-footer"):
                yield Static("", id="doc-status")
                yield Button("Abrir seleccionado", id="doc-open")
                yield Button("Cerrar (Esc)", id="doc-close")

    def on_mount(self) -> None:
        tbl = self.query_one("#doc-table", DataTable)
        tbl.add_columns("ID", "Motor/Fecha", "Tipo", "Página/Origen", "Título")
        self.query_one("#doc-query", Input).focus()

    async def _search(self) -> None:
        q = self.query_one("#doc-query", Input).value.strip()
        if not q:
            return
        eng = self.ENGINES[self._engine_idx]
        status = self.query_one("#doc-status", Static)
        tbl = self.query_one("#doc-table", DataTable)
        status.update(f"Buscando ({eng})…")
        try:
            res = await asyncio.to_thread(self.api.search_docs, q, 10, engine=eng)
            if not res.get("ok"):
                status.update(f"Error: {res.get('error') or 'sin resultados'}")
                return
            self._results = list(res.get("results") or [])
            tbl.clear()
            for idx, r in enumerate(self._results):
                ident = (
                    f"r:{r['doc_id']}"
                    if r.get("engine") == "ragu"
                    else (f"p:{r['paperless_id']}" if r.get("paperless_id") else f"d:{r.get('doc_id')}")
                )
                meta_col = str(r.get("engine") or r.get("created_date") or r.get("year") or "—")[:12]
                pg_col = (
                    f"p.{r.get('best_page') or '?'}"
                    if r.get("engine") == "ragu"
                    else str(r.get("correspondent") or "—")[:16]
                )
                tbl.add_row(
                    ident,
                    meta_col,
                    str(r.get("document_type") or "—")[:16],
                    pg_col,
                    str(r.get("title") or "(sin título)")[:48],
                    key=str(idx),
                )
            status.update(f"{len(self._results)} resultado(s) via {eng}")
        except APIError as exc:
            status.update(f"Error: {exc}")

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "doc-query":
            await self._search()

    def _open_selected(self) -> None:
        tbl = self.query_one("#doc-table", DataTable)
        if not self._results or tbl.cursor_row < 0 or tbl.cursor_row >= len(self._results):
            return
        self.open_cb(self._results[tbl.cursor_row])

    async def on_data_table_row_selected(self, _event: DataTable.RowSelected) -> None:
        self._open_selected()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "doc-go":
            await self._search()
        elif event.button.id == "doc-engine":
            self._engine_idx = (self._engine_idx + 1) % len(self.ENGINES)
            eng = self.ENGINES[self._engine_idx]
            event.button.label = self.ENGINE_LABELS[eng]
        elif event.button.id == "doc-open":
            self._open_selected()
        elif event.button.id == "doc-close":
            self.dismiss(None)


class ContactsModal(_BaseModal):
    BINDINGS = [Binding("escape", "close", "Cerrar"), Binding("q", "close", "Cerrar")]

    def __init__(self, api: HomeOfficeAPI) -> None:
        super().__init__()
        self.api = api

    def compose(self) -> ComposeResult:
        with Vertical(id="contacts-win", classes="modal-win") as win:
            win.border_title = "BÓVEDA GMAIL 15 AÑOS · 0% PII"
            win.border_subtitle = "Esc cerrar"
            with VerticalScroll(classes="modal-scroll"):
                yield Markdown("Cargando resumen…", id="contacts-md")
            with Horizontal(classes="modal-footer"):
                yield Button("Cerrar (Esc)", id="contacts-close")

    async def on_mount(self) -> None:
        md = self.query_one("#contacts-md", Markdown)
        try:
            data = await asyncio.to_thread(self.api.get_contacts_summary)
            if data.get("error"):
                await md.update("Bóveda aún no exportada. Ejecuta en el Mac: `ho contacts export-summary`.")
                return
            b = data.get("buckets") or {}
            ys = data.get("year_span") or {}
            rel = data.get("propose_by_relationship") or {}
            past_hosts = next((v for k, v in rel.items() if "past host" in str(k).lower()), 0)
            locs = ", ".join(f"{loc} ({n})" for loc, n in (data.get("propose_top_locations") or [])[:6])
            langs = ", ".join(f"{k}: {v}" for k, v in (data.get("propose_by_lang") or {}).items())
            lines = [
                f"### {data.get('total_messages_indexed', 0):,} mensajes ({ys.get('min_year', '?')}–{ys.get('max_year', '?')})",
                "",
                f"- **Para proponer:** {b.get('propose', 0)}",
                f"- **Anfitriones A+ (Past Host):** {past_hosts}",
                f"- **Solapamientos CRM:** {b.get('crm_warm_overlaps', 0)}",
                f"- **Newsletter:** {b.get('newsletter', 0)}",
                f"- **BTEB (aislado):** {b.get('bteb_isolated', 0)}",
                "",
                f"**Idiomas:** {langs or '—'}",
                f"**Top plazas:** {locs or '—'}",
                "",
                "#### Guía de uso",
            ]
            for g in (data.get("action_guide") or [])[:6]:
                lines.append(f"- **{g.get('category')} ({g.get('count')})** — {g.get('purpose')} (`{g.get('where')}`)")
            await md.update("\n".join(lines))
        except APIError as exc:
            await md.update(f"**Error cargando contactos:** `{exc}`")

    async def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)


class AgentInstructionModal(ModalScreen[str | None]):
    """Ask what pi should do with the selected row before opening its pane."""

    BINDINGS = [Binding("escape", "cancel", "Cancelar")]

    def __init__(self, target_label: str, detail: str = "") -> None:
        super().__init__()
        self.target_label = target_label
        self.detail = detail

    def compose(self) -> ComposeResult:
        with Vertical(id="agent-win", classes="modal-win compact") as win:
            win.border_title = "PI · ENCARGO SOBRE LA FILA"
            win.border_subtitle = "Enter abre pi · Esc cancela"
            yield Label(self.target_label, classes="field-label")
            if self.detail:
                yield Label(self.detail, classes="field-label")
            yield Input(
                placeholder="¿Qué debe hacer pi con esto? (vacío = abrir pi para escribir allí)",
                id="ag-instruction",
            )
            with Horizontal(classes="modal-footer"):
                yield Button("Abrir pi", id="ag-open", variant="primary")
                yield Button("Cancelar (Esc)", id="ag-cancel")

    def on_mount(self) -> None:
        self.query_one("#ag-instruction", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        text = self.query_one("#ag-instruction", Input).value.strip()
        self.dismiss(text)

    def on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "ag-open":
            self._submit()
        else:
            self.dismiss(None)


class PiPanel(Vertical):
    """Docked pi console that lives in the bottom-right workspace slot."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.border_title = "3 · PI"
        self.border_subtitle = "i oculta · Tab foco · z zoom"
        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._req = 0
        self._busy = False
        self._closing = False
        self._buf = ""
        self._work_dir = ""
        self._label = ""

    def compose(self) -> ComposeResult:
        yield RichLog(id="pi-log", wrap=True, markup=True)
        with Horizontal(id="pi-row"):
            yield Input(placeholder="Escribe a pi…", id="pi-input")
            yield Button("Enviar", id="pi-send", variant="primary")
            yield Button("Detener", id="pi-abort")
        with Horizontal(id="pi-foot"):
            yield Static("p en una fila para encargar · i muestra/oculta · z zoom", id="pi-status")

    def _log(self, text: str) -> None:
        try:
            self.query_one("#pi-log", RichLog).write(text)
        except Exception:
            pass

    def _set_status(self, text: str) -> None:
        try:
            self.query_one("#pi-status", Static).update(text)
        except Exception:
            pass

    async def start(self, *, work_dir: str | Path, instruction: str, label: str, detail: str = "") -> None:
        await self._shutdown()
        self._closing = False
        self._busy = False
        self._req = 0
        self._buf = ""
        self._work_dir = str(work_dir)
        self._label = label
        try:
            self.border_title = f"3 · PI · {label[:34]}" if label else "3 · PI"
            self.border_subtitle = "i oculta · Tab foco · z zoom"
            log = self.query_one("#pi-log", RichLog)
            log.clear()
            inp = self.query_one("#pi-input", Input)
            inp.value = ""
        except Exception:
            log = None
        self._log(f"[dim]{_esc(detail or str(work_dir))}[/dim]")
        pi_bin = shutil.which("pi") or "pi"
        try:
            self._proc = await asyncio.create_subprocess_exec(
                pi_bin,
                "--mode",
                "rpc",
                "--name",
                f"ho · {label[:60]}" if label else "ho tui",
                cwd=self._work_dir,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            self._log(f"[bold #f38ba8]No se pudo iniciar pi:[/] {_esc(str(exc))}")
            self._set_status("pi no disponible")
            return
        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))
        self._set_status("Listo · pi trabajando en segundo plano")
        if instruction.strip():
            await self._send_prompt(instruction.strip())

    async def _send(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if not proc or not proc.stdin or proc.returncode is not None:
            return
        self._req += 1
        obj = {"id": f"ho-{self._req}", **obj}
        try:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            self._log(f"[bold #f38ba8]Error enviando a pi:[/] {_esc(str(exc))}")

    async def _send_prompt(self, text: str) -> None:
        cmd: dict[str, Any] = {"type": "prompt", "message": text}
        if self._busy:
            cmd["streamingBehavior"] = "follow_up"
        self._busy = True
        self._buf = ""
        self._log(f"[bold #5eead4]tú[/] {_esc(text.replace(chr(10), ' '))}")
        self._set_status("pi trabajando…")
        await self._send(cmd)

    def _write_assistant_line(self, line: str) -> None:
        self._log(f"[bold #cba6f7]pi[/] {_esc(line)}")

    def _flush_buf(self) -> None:
        if not self._buf:
            return
        parts = self._buf.split("\n")
        for chunk in parts[:-1]:
            self._write_assistant_line(chunk)
        self._buf = parts[-1]

    async def _handle_record(self, rec: dict[str, Any]) -> None:
        rtype = str(rec.get("type") or "")
        if rtype == "response":
            if not rec.get("success", True):
                self._log(f"[bold #f38ba8]error pi:[/] {_esc(str(rec.get('error') or 'comando falló'))}")
                if rec.get("command") == "prompt":
                    self._busy = False
                    self._set_status("Listo · escribe una instrucción")
            elif rec.get("command") == "prompt":
                data = rec.get("data") or {}
                if data.get("disposition") == "handled":
                    self._busy = False
                    self._set_status("Listo")
            return
        if rtype == "message_update":
            ev = rec.get("assistantMessageEvent") or {}
            etype = str(ev.get("type") or "")
            if etype == "text_delta":
                delta = str(ev.get("delta") or "")
                if not delta:
                    return
                self._buf += delta
                if "\n" in self._buf:
                    parts = self._buf.split("\n")
                    for chunk in parts[:-1]:
                        self._write_assistant_line(chunk)
                    self._buf = parts[-1]
            elif etype == "thinking_delta":
                self._set_status("pi pensando…")
            return
        if rtype == "message_end":
            msg = rec.get("message") or {}
            if msg.get("role") == "assistant":
                self._flush_buf()
                if self._buf:
                    self._write_assistant_line(self._buf)
                    self._buf = ""
                stop = str(msg.get("stopReason") or "")
                if stop in ("error", "aborted"):
                    err = str(msg.get("errorMessage") or stop)
                    self._log(f"[bold #f38ba8]pi ({stop}):[/] {_esc(err[:400])}")
            return
        if rtype == "tool_execution_start":
            name = str(rec.get("toolName") or "tool")
            args = rec.get("args") or {}
            summary = ""
            if isinstance(args, dict):
                summary = str(
                    args.get("command")
                    or args.get("path")
                    or args.get("file_path")
                    or args.get("pattern")
                    or args.get("query")
                    or ""
                )
            self._log(f"[#f9e2af]→ {_esc(name)}[/] {_esc(summary[:160])}")
            self._set_status(f"pi usando {name}…")
            return
        if rtype == "tool_execution_end":
            name = str(rec.get("toolName") or "tool")
            ms = rec.get("durationMs")
            tag = "[bold #f38ba8]✗[/]" if rec.get("isError") else "[#a6e3a1]✓[/]"
            tail = f" ({int(ms)} ms)" if isinstance(ms, (int, float)) else ""
            self._log(f"{tag} [dim]{_esc(name)}{_esc(tail)}[/dim]")
            if rec.get("isError"):
                result = rec.get("result") or {}
                txt = ""
                if isinstance(result, dict):
                    for c in result.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "text":
                            txt += str(c.get("text") or "")
                if txt:
                    self._log(f"[dim]{_esc(txt[:300])}[/dim]")
            return
        if rtype == "turn_start":
            self._set_status("pi trabajando…")
            return
        if rtype == "agent_settled":
            self._flush_buf()
            if self._buf:
                self._write_assistant_line(self._buf)
                self._buf = ""
            if rec.get("aborted"):
                self._log("[dim]turno interrumpido[/dim]")
            self._busy = False
            self._set_status("Listo · escribe seguimiento")
            return
        if rtype == "extension_ui_request":
            method = str(rec.get("method") or "")
            if method == "notify":
                self._log(f"[#f9e2af]pi:[/] {_esc(str(rec.get('message') or ''))}")
            elif method == "setStatus":
                txt = str(rec.get("statusText") or "")
                if txt:
                    self._set_status(txt)
            elif method in ("select", "confirm", "input", "editor"):
                self._log(f"[#f9e2af]diálogo de extensión ({method}) no soportado aquí; cancelado[/]")
                rid = rec.get("id")
                if rid:
                    await self._send({"type": "extension_ui_response", "id": rid, "cancelled": True})
            return
        if rtype in ("extension_error", "error"):
            self._log(f"[bold #f38ba8]{_esc(rtype)}:[/] {_esc(str(rec.get('error') or rec))[:400]}")
            return
        if rtype == "bash_execution_update":
            out = str(rec.get("output") or rec.get("delta") or "")
            if out.strip():
                self._log(f"[dim]{_esc(out[:300])}[/dim]")
            return

    async def _read_stdout(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    self._log(f"[dim]{_esc(raw[:300])}[/dim]")
                    continue
                if isinstance(rec, dict):
                    await self._handle_record(rec)
        except asyncio.CancelledError:
            return
        rc = await proc.wait()
        if not self._closing:
            self._flush_buf()
            if self._buf:
                self._write_assistant_line(self._buf)
                self._buf = ""
            self._busy = False
            self._log(f"[dim]pi terminó (código {rc})[/dim]")
            self._set_status(f"pi terminó (código {rc})")

    async def _read_stderr(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if raw.strip():
                    self._log(f"[dim]{_esc(raw[:300])}[/dim]")
        except asyncio.CancelledError:
            return

    async def _submit_input(self) -> None:
        inp = self.query_one("#pi-input", Input)
        text = inp.value.strip()
        if not text:
            return
        inp.value = ""
        if not self._proc or self._proc.returncode is not None:
            self._log("[bold #f38ba8]pi no está ejecutándose.[/]")
            return
        await self._send_prompt(text)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "pi-input":
            await self._submit_input()

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "pi-send":
            await self._submit_input()
        elif bid == "pi-abort":
            self._set_status("Abortando…")
            await self._send({"type": "abort"})

    async def _shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        proc = self._proc
        self._proc = None
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        for task in self._tasks:
            task.cancel()
        self._tasks = []

    async def stop(self) -> None:
        await self._shutdown()

    async def on_unmount(self) -> None:
        await self._shutdown()


class PiConsoleModal(_BaseModal):
    """Internal pi CLI console (RPC mode) with streaming output and zoom."""

    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("ctrl+t", "toggle_zoom", "Zoom"),
    ]

    def __init__(
        self,
        *,
        work_dir: str | Path,
        instruction: str = "",
        label: str = "",
        detail: str = "",
    ) -> None:
        super().__init__()
        self.work_dir = Path(work_dir)
        self.initial_instruction = instruction
        self.label = label
        self.detail = detail
        self._proc: asyncio.subprocess.Process | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._req = 0
        self._busy = False
        self._closing = False
        self._buf = ""
        self._zoomed = False

    def compose(self) -> ComposeResult:
        with Vertical(id="pi-win", classes="modal-win") as win:
            win.border_title = f"PI · {self.label[:44] or 'CONSOLA INTERNA'}"
            win.border_subtitle = "Enter envía · Ctrl+T zoom · Esc cerrar"
            if self.detail:
                yield Static(self.detail, id="pi-sub")
            yield RichLog(id="pi-log", wrap=True, markup=True)
            with Horizontal(id="pi-row"):
                yield Input(placeholder="Escribe a pi…", id="pi-input")
                yield Button("Enviar", id="pi-send", variant="primary")
                yield Button("Detener", id="pi-abort")
                yield Button("Zoom (Ctrl+T)", id="pi-zoom")
            with Horizontal(classes="modal-footer"):
                yield Static("Iniciando pi…", id="pi-status")
                yield Button("Cerrar (Esc)", id="pi-close")

    def _log(self, text: str) -> None:
        try:
            self.query_one("#pi-log", RichLog).write(text)
        except Exception:
            pass

    def _set_status(self, text: str) -> None:
        try:
            self.query_one("#pi-status", Static).update(text)
        except Exception:
            pass

    async def on_mount(self) -> None:
        self.query_one("#pi-input", Input).focus()
        self._log(f"[dim]Contexto: {_esc(str(self.work_dir))}[/dim]")
        pi_bin = shutil.which("pi") or "pi"
        try:
            self._proc = await asyncio.create_subprocess_exec(
                pi_bin,
                "--mode",
                "rpc",
                "--name",
                f"ho · {self.label[:60]}" if self.label else "ho tui",
                cwd=str(self.work_dir),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=16 * 1024 * 1024,
            )
        except OSError as exc:
            self._log(f"[bold #f38ba8]No se pudo iniciar pi:[/] {_esc(str(exc))}")
            self._set_status("pi no disponible")
            return
        self._tasks.append(asyncio.create_task(self._read_stdout()))
        self._tasks.append(asyncio.create_task(self._read_stderr()))
        self._set_status("Listo · escribe una instrucción")
        if self.initial_instruction.strip():
            await self._send_prompt(self.initial_instruction.strip())

    async def _send(self, obj: dict[str, Any]) -> None:
        proc = self._proc
        if not proc or not proc.stdin or proc.returncode is not None:
            return
        self._req += 1
        obj = {"id": f"ho-{self._req}", **obj}
        try:
            proc.stdin.write((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))
            await proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            self._log(f"[bold #f38ba8]Error enviando a pi:[/] {_esc(str(exc))}")

    async def _send_prompt(self, text: str) -> None:
        cmd: dict[str, Any] = {"type": "prompt", "message": text}
        if self._busy:
            cmd["streamingBehavior"] = "follow_up"
        self._busy = True
        self._buf = ""
        self._log(f"[bold #5eead4]tú[/] {_esc(text.replace(chr(10), ' '))}")
        self._set_status("pi trabajando…")
        await self._send(cmd)

    def _write_assistant_line(self, line: str) -> None:
        self._log(f"[bold #cba6f7]pi[/] {_esc(line)}")

    def _flush_buf(self) -> None:
        if not self._buf:
            return
        parts = self._buf.split("\n")
        for chunk in parts[:-1]:
            self._write_assistant_line(chunk)
        self._buf = parts[-1]

    async def _handle_record(self, rec: dict[str, Any]) -> None:
        rtype = str(rec.get("type") or "")
        if rtype == "response":
            if not rec.get("success", True):
                self._log(
                    f"[bold #f38ba8]error pi:[/] {_esc(str(rec.get('error') or 'comando falló'))}"
                )
                if rec.get("command") == "prompt":
                    self._busy = False
                    self._set_status("Listo · escribe una instrucción")
            elif rec.get("command") == "prompt":
                data = rec.get("data") or {}
                if data.get("disposition") == "handled":
                    self._busy = False
                    self._set_status("Listo")
            return
        if rtype == "message_start":
            msg = rec.get("message") or {}
            if msg.get("role") == "assistant":
                self._flush_buf()
            return
        if rtype == "message_update":
            ev = rec.get("assistantMessageEvent") or {}
            etype = str(ev.get("type") or "")
            if etype == "text_delta":
                delta = str(ev.get("delta") or "")
                if not delta:
                    return
                self._buf += delta
                if "\n" in self._buf:
                    parts = self._buf.split("\n")
                    for chunk in parts[:-1]:
                        self._write_assistant_line(chunk)
                    self._buf = parts[-1]
            elif etype == "thinking_delta":
                self._set_status("pi pensando…")
            return
        if rtype == "message_end":
            msg = rec.get("message") or {}
            if msg.get("role") == "assistant":
                self._flush_buf()
                if self._buf:
                    self._write_assistant_line(self._buf)
                    self._buf = ""
                stop = str(msg.get("stopReason") or "")
                if stop in ("error", "aborted"):
                    err = str(msg.get("errorMessage") or stop)
                    self._log(f"[bold #f38ba8]pi ({stop}):[/] {_esc(err[:400])}")
            return
        if rtype == "tool_execution_start":
            name = str(rec.get("toolName") or "tool")
            args = rec.get("args") or {}
            summary = ""
            if isinstance(args, dict):
                summary = str(
                    args.get("command")
                    or args.get("path")
                    or args.get("file_path")
                    or args.get("pattern")
                    or args.get("query")
                    or ""
                )
            self._log(f"[#f9e2af]→ {_esc(name)}[/] {_esc(summary[:160])}")
            self._set_status(f"pi usando {name}…")
            return
        if rtype == "tool_execution_end":
            name = str(rec.get("toolName") or "tool")
            ms = rec.get("durationMs")
            tag = "[bold #f38ba8]✗[/]" if rec.get("isError") else "[#a6e3a1]✓[/]"
            tail = f" ({int(ms)} ms)" if isinstance(ms, (int, float)) else ""
            self._log(f"{tag} [dim]{_esc(name)}{_esc(tail)}[/dim]")
            if rec.get("isError"):
                result = rec.get("result") or {}
                txt = ""
                if isinstance(result, dict):
                    for c in result.get("content") or []:
                        if isinstance(c, dict) and c.get("type") == "text":
                            txt += str(c.get("text") or "")
                if txt:
                    self._log(f"[dim]{_esc(txt[:300])}[/dim]")
            return
        if rtype == "turn_start":
            self._set_status("pi trabajando…")
            return
        if rtype == "agent_settled":
            self._flush_buf()
            if self._buf:
                self._write_assistant_line(self._buf)
                self._buf = ""
            if rec.get("aborted"):
                self._log("[dim]turno interrumpido[/dim]")
            self._busy = False
            self._set_status("Listo · escribe seguimiento")
            return
        if rtype == "extension_ui_request":
            method = str(rec.get("method") or "")
            if method == "notify":
                self._log(f"[#f9e2af]pi:[/] {_esc(str(rec.get('message') or ''))}")
            elif method == "setStatus":
                txt = str(rec.get("statusText") or "")
                if txt:
                    self._set_status(txt)
            elif method in ("select", "confirm", "input", "editor"):
                self._log(
                    f"[#f9e2af]diálogo de extensión ({method}) no soportado aquí; cancelado[/]"
                )
                rid = rec.get("id")
                if rid:
                    await self._send({"type": "extension_ui_response", "id": rid, "cancelled": True})
            return
        if rtype in ("extension_error", "error"):
            self._log(f"[bold #f38ba8]{_esc(rtype)}:[/] {_esc(str(rec.get('error') or rec))[:400]}")
            return
        if rtype == "bash_execution_update":
            out = str(rec.get("output") or rec.get("delta") or "")
            if out.strip():
                self._log(f"[dim]{_esc(out[:300])}[/dim]")
            return

    async def _read_stdout(self) -> None:
        proc = self._proc
        if not proc or not proc.stdout:
            return
        try:
            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw)
                except ValueError:
                    self._log(f"[dim]{_esc(raw[:300])}[/dim]")
                    continue
                if isinstance(rec, dict):
                    await self._handle_record(rec)
        except asyncio.CancelledError:
            return
        rc = await proc.wait()
        if not self._closing:
            self._flush_buf()
            if self._buf:
                self._write_assistant_line(self._buf)
                self._buf = ""
            self._busy = False
            self._log(f"[dim]pi terminó (código {rc})[/dim]")
            self._set_status(f"pi terminó (código {rc})")

    async def _read_stderr(self) -> None:
        proc = self._proc
        if not proc or not proc.stderr:
            return
        try:
            while True:
                line = await proc.stderr.readline()
                if not line:
                    break
                raw = line.decode("utf-8", errors="replace").rstrip("\r\n")
                if raw.strip():
                    self._log(f"[dim]{_esc(raw[:300])}[/dim]")
        except asyncio.CancelledError:
            return

    async def _submit_input(self) -> None:
        inp = self.query_one("#pi-input", Input)
        text = inp.value.strip()
        if not text:
            return
        inp.value = ""
        if not self._proc or self._proc.returncode is not None:
            self._log("[bold #f38ba8]pi no está ejecutándose.[/]")
            return
        await self._send_prompt(text)

    async def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "pi-input":
            await self._submit_input()

    def action_toggle_zoom(self) -> None:
        self._toggle_zoom()

    def _toggle_zoom(self) -> None:
        self._zoomed = not self._zoomed
        try:
            win = self.query_one("#pi-win", Vertical)
            win.set_class(self._zoomed, "zoomed")
            btn = self.query_one("#pi-zoom", Button)
            btn.label = "Restaurar (Ctrl+T)" if self._zoomed else "Zoom (Ctrl+T)"
        except Exception:
            pass

    async def _shutdown(self) -> None:
        if self._closing:
            return
        self._closing = True
        proc = self._proc
        if proc and proc.returncode is None:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=2.5)
            except asyncio.TimeoutError:
                try:
                    proc.terminate()
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        for task in self._tasks:
            task.cancel()

    async def action_close(self) -> None:
        await self._shutdown()
        self.dismiss(None)

    async def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "pi-send":
            await self._submit_input()
        elif bid == "pi-abort":
            self._set_status("Abortando…")
            await self._send({"type": "abort"})
        elif bid == "pi-zoom":
            self._toggle_zoom()
        elif bid == "pi-close":
            await self.action_close()


class TaskFormModal(ModalScreen[dict[str, str] | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancelar")]

    def __init__(
        self,
        *,
        mode: str = "new",
        title: str = "",
        project: str = "Aperto",
        due_date: str = "",
        notes: str = "",
        task_id: int | None = None,
    ) -> None:
        super().__init__()
        self.mode = mode
        self.initial_title = title
        self.initial_project = project or "General"
        self.initial_due = due_date
        self.initial_notes = notes
        self.task_id = task_id

    def compose(self) -> ComposeResult:
        opts = [
            ("Aperto", "Aperto"),
            ("BTEB", "BTEB"),
            ("AFAM", "AFAM"),
            ("Personal", "Personal"),
            ("HomeOffice", "HomeOffice"),
            ("HomeCloud", "HomeCloud"),
            ("General", "General"),
        ]
        if self.initial_project not in [v for _, v in opts]:
            opts.append((self.initial_project, self.initial_project))
        with Vertical(id="task-win", classes="modal-win compact") as win:
            win.border_title = f"EDITAR TAREA T#{self.task_id}" if self.mode == "edit" else "NUEVA TAREA"
            win.border_subtitle = "Esc cancelar"
            yield Label("Título", classes="field-label")
            yield Input(value=self.initial_title, placeholder="Descripción clara de la tarea…", id="tf-title")
            yield Label("Proyecto", classes="field-label")
            yield Select(opts, value=self.initial_project, allow_blank=False, id="tf-project")
            yield Label("Fecha límite (YYYY-MM-DD, opcional)", classes="field-label")
            yield Input(value=self.initial_due, placeholder="2026-12-20", id="tf-due")
            yield Label("Destino / enlace / handoff", classes="field-label")
            yield Input(value=self.initial_notes, placeholder="SHARED/INBOX/... o https://...", id="tf-notes")
            with Horizontal(classes="modal-footer"):
                yield Button("Guardar", id="tf-save", variant="primary")
                yield Button("Cancelar (Esc)", id="tf-cancel")

    def on_mount(self) -> None:
        self.query_one("#tf-title", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        title = self.query_one("#tf-title", Input).value.strip()
        if not title:
            self.notify("El título no puede estar vacío.", severity="warning")
            return
        proj = str(self.query_one("#tf-project", Select).value or "General")
        due = self.query_one("#tf-due", Input).value.strip()
        notes = self.query_one("#tf-notes", Input).value.strip()
        self.dismiss({"title": title, "project": proj, "due_date": due, "notes": notes})

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "tf-notes":
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "tf-save":
            self._submit()
        else:
            self.dismiss(None)


class NoteModal(ModalScreen[str | None]):
    """Multi-line note editor with an explicit, readable destination.

    The old modal was a single-line Input in a compact popup: a long note
    scrolled horizontally out of view and the target was only a bare id.
    This version wraps and scrolls the text, keeps a fixed readable height,
    and states exactly where the note will be appended.
    """

    BINDINGS = [
        Binding("escape", "cancel", "Cancelar"),
        Binding("ctrl+s", "save", "Guardar"),
    ]

    def __init__(self, target_label: str, *, destination: str = "", subject: str = "") -> None:
        super().__init__()
        self.target_label = target_label
        self.destination = destination.strip()
        self.subject = subject.strip()

    def compose(self) -> ComposeResult:
        dest = self.destination or self.subject or self.target_label
        with Vertical(id="note-win", classes="modal-win note-win") as win:
            win.border_title = f"NUEVA NOTA · {self.target_label}"
            win.border_subtitle = "Ctrl+S guarda · Esc cancela · Enter = salto de línea"
            yield Label(f"Se guardará en: {dest}", id="nm-dest")
            if self.subject and self.subject not in dest:
                yield Label(f"Asunto: {self.subject}", id="nm-subject")
            yield Label("Escribe la nota (se ajusta y hace scroll):", classes="field-label")
            yield TextArea(
                "",
                soft_wrap=True,
                show_line_numbers=False,
                compact=True,
                id="nm-body",
            )
            with Horizontal(classes="modal-footer"):
                yield Button("Guardar nota (Ctrl+S)", id="nm-save", variant="primary")
                yield Button("Cancelar (Esc)", id="nm-cancel")

    def on_mount(self) -> None:
        self.query_one("#nm-body", TextArea).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_save(self) -> None:
        self._submit()

    def _submit(self) -> None:
        text = self.query_one("#nm-body", TextArea).text.strip()
        if not text:
            self.notify("La nota está vacía.", severity="warning")
            return
        self.dismiss(text)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "nm-save":
            self._submit()
        else:
            self.dismiss(None)


class WaitModal(ModalScreen[dict[str, str] | None]):
    BINDINGS = [Binding("escape", "cancel", "Cancelar")]

    def __init__(self, task_id: int, waiting_on: str = "", due_date: str = "") -> None:
        super().__init__()
        self.task_id = task_id
        self.waiting_on = waiting_on
        self.due_date = due_date

    def compose(self) -> ComposeResult:
        with Vertical(id="wait-win", classes="modal-win compact") as win:
            win.border_title = f"PENDIENTE / EN ESPERA · T#{self.task_id}"
            win.border_subtitle = "Esc cancelar"
            yield Label("¿Esperando a quién? (persona o entidad; vacío = solo pendiente)", classes="field-label")
            yield Input(value=self.waiting_on, placeholder="Micha / Anna / Bologna Festival…", id="wm-who")
            yield Label("Fecha de seguimiento YYYY-MM-DD (opcional)", classes="field-label")
            yield Input(value=self.due_date, placeholder="2026-12-21", id="wm-until")
            yield Label(
                "Si llega un correo de esa persona, la tarea se reabre sola con una nota para valorar la respuesta.",
                classes="field-label",
            )
            with Horizontal(classes="modal-footer"):
                yield Button("Guardar pendiente", id="wm-save", variant="primary")
                yield Button("Cancelar (Esc)", id="wm-cancel")

    def on_mount(self) -> None:
        self.query_one("#wm-who", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        who = self.query_one("#wm-who", Input).value.strip()
        until = self.query_one("#wm-until", Input).value.strip()
        self.dismiss({"waiting_on": who, "until_date": until})

    def on_input_submitted(self, event: Input.Submitted) -> None:
        if event.input.id == "wm-until":
            self._submit()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "wm-save":
            self._submit()
        else:
            self.dismiss(None)


class ClassifyModal(ModalScreen[str | None]):
    BINDINGS = [
        Binding("escape", "cancel", "Cancelar"),
        Binding("b", "pick_bteb", "BTEB"),
        Binding("a", "pick_aperto", "Aperto"),
        Binding("m", "pick_both", "Ambos"),
        Binding("s", "pick_none", "Sector"),
        Binding("f", "pick_afam", "AFAM"),
        Binding("x", "pick_auto", "Automático"),
    ]

    def __init__(self, title: str, choices: list[tuple[str, str, str]]) -> None:
        super().__init__()
        self.item_title = title
        self.choices = choices  # [(value, label, hotkey)]
        self._allowed = {val for val, _, _ in choices}

    def compose(self) -> ComposeResult:
        with Vertical(id="cls-win", classes="modal-win compact") as win:
            win.border_title = "CLASIFICAR PROYECTO"
            win.border_subtitle = "Pulsa tecla o haz clic · Esc cancela"
            yield Static(self.item_title)
            with Horizontal(classes="classify-grid"):
                for val, label, hotkey in self.choices:
                    yield Button(f"[{hotkey}] {label}", id=f"cls-{val or 'auto'}")
            with Horizontal(classes="modal-footer"):
                yield Button("Cancelar (Esc)", id="cls-cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def _pick(self, val: str) -> None:
        if val in self._allowed:
            self.dismiss(val)

    def action_pick_bteb(self) -> None:
        self._pick("bteb")

    def action_pick_aperto(self) -> None:
        self._pick("aperto")

    def action_pick_both(self) -> None:
        self._pick("both")

    def action_pick_none(self) -> None:
        self._pick("none")

    def action_pick_afam(self) -> None:
        self._pick("afam")

    def action_pick_auto(self) -> None:
        self._pick("")

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid == "cls-cancel":
            self.dismiss(None)
        elif bid.startswith("cls-"):
            raw = bid[4:]
            self.dismiss("" if raw == "auto" else raw)


HELP_MARKDOWN = """
## Dentro del terminal pi (panel inferior)
- **p** abre **`pi`** (TUI normal) en el panel inferior con el contexto exacto de la fila.
- Mientras el terminal tiene foco, **todo lo que escribes va a pi** (`z`, `q`, `i`, flechas…).
- **Alt+Z**: zoom / restaurar el panel pi · **Alt+I**: ocultar / mostrar · **Alt+W**: Pulso y decisiones · **Alt+Shift+B**: barra lateral (Alt+B queda para palabra atrás de pi) · **Alt+P**: consola RPC flotante · **Alt+?**: ayuda.
- **Ctrl+Shift+↑/↓** / **Alt+↑/↓** / **PgUp/PgDn** / **rueda del ratón**: navegar prompts y scroll dentro de pi · **Ctrl+Home/End**: inicio/fin · **Ctrl+Shift+F**: buscar en el transcript · **Shift+Enter**: salto de línea.
- **Esc Esc** (dos Escape seguidos): salir del terminal y devolver el foco a la **Lista**.
- **Ctrl+P**: abre la paleta de comandos también desde el terminal.

## Ventanas y navegación
- **g**: abre el selector **ESCRITORIOS** (todos los paneles con su número, nombre y contador; pulsa `0..9` o haz clic). También se abre con clic en el selector `N · Nombre ▾` de la barra superior cuando el rail está oculto.
- **0..9** o clic en la barra lateral: cambiar de escritorio directamente (`0:Noticias`, `1:Hoy`, `2:Correo`, `3:AFAM`, `4:BTEB`, `5:Aperto`, `6:Tareas`, `7:Espina`, `8:Dev`, `9:Brain`).
- **Tab / h / l** o clic en ventana: ciclar foco entre **Lista**, **Detalle** y **Terminal pi**.
- **j / k / ↑ / ↓**: mover selección o desplazar detalle.
- **Espacio**: seleccionar / deseleccionar la fila (modo selección múltiple, marca `▣`). **Esc** limpia la selección.
- **m**: marcar como leído / no leído (por fila o para todas las filas seleccionadas). En el correo funciona igual que en un cliente de correo.
- **z**: zoom del panel con foco (en el terminal pi usa **Alt+Z**).
- **b**: mostrar u ocultar la barra lateral (escritorios, acciones del **panel activo** y herramientas). La sección **PANEL** del rail cambia con cada escritorio: muestra las acciones disponibles con su atajo y se pueden pulsar con el ratón.
- **W**: abrir/cerrar **Pulso y decisiones** como ventana flotante (popup).
- **/**: filtrar la vista por texto · **Ctrl+U**: limpiar búsqueda.
- **Ctrl+P / : / M**: abrir la paleta de comandos difusa (ES/EN).

## Espacios de proyecto y filtros (`f`)
- **0:Noticias**: resumen de hoy, estado de ambos correos (Gmail + BTEB), análisis de ayer por proyecto y hallazgos de `ragu` & embeddings (`f`: Todo / Ayer / Proyectos / Correo / ragu).
- **2:Correo**: muestra ambos buzones (`Gmail` y `BTEB` en ámbar) con fecha exacta y estado de sincronización.
- **3:AFAM · 4:BTEB · 5:Aperto**: cada agencia abre en **Proyectos** (`f`: Proyectos / Reciente / Tareas / Correo / Johann / Radar / Todo):
  - **Proyectos**: una fila por documento vivo de `PROJECTS/` con su **Stand**, avance de checkboxes, notas y últimos cambios. El detalle muestra la lista de tareas del proyecto.
  - **Reciente**: trabajo de ayer y hoy filtrado por agencia.
  - **Tareas**: tareas abiertas y en espera de esa agencia.

## Panel PLAN estable y pi integrado
- Cada fila enfocada tiene su **panel PLAN** fijo bajo el detalle: escribe ahí qué hay que hacer con esa tarea (planes, esperas, ideas, pasos, dudas…). Se guarda por fila y se autoguarda al dejar de escribir.
- **Ctrl+S**: guardar ya · **Alt+Enter** (o chip `▶ Enviar a pi`): guardar y enviar el plan a **pi** en el terminal inferior. Si pi ya está abierto para esa misma fila, recibe el nuevo encargo en la misma sesión sin perder la conversación; si es otra fila, arranca pi con el contexto + plan en `AGENTS.md`, `CONTEXT.md` e `INSTRUCTION.md`.
- **p**: abrir/reenviar pi con el plan actual · **Alt+P**: pi en ventana flotante RPC · **i**: mostrar/ocultar terminal pi · **Alt+Z**: zoom del terminal pi.
- **Tab** cicla Lista → Detalle → PLAN → PI.

## Acciones sobre la fila o selección múltiple
- **Espacio** selecciona filas; las acciones siguientes se aplican a **todas las seleccionadas**:
  **m** leer/no leer · **s** destacar · **d** descartar · **x** hecho/respondido · **w** pendiente · **c** clasificar proyecto · **e** aplicar/editar.
- **Enter / o**: abrir archivo en **ventana flotante desplazable** (`j/k`, `PgUp/PgDn`, `g/G`, `r` recargar, `Esc` cerrar); las URLs se abren en el navegador.
- **Alt+O**: abrir el archivo en el visor externo Rex (`ho view`) si se prefiere.
- **y**: copiar URL · **a**: anotar (append-only en Tareas/Hoy/Brain) · **n**: nueva tarea.
- **P**: foco global de proyecto (`Todos → BTEB → Aperto`).
- **f / t / v**: filtro · orden · mostrar descartados / en espera.
- **r**: recargar vista · **U**: deshacer último cambio · **u**: actualización en segundo plano.
- **p**: abrir pi en el terminal inferior con el contexto y las notas de la tarea · **Alt+P**: pi en ventana flotante (RPC) · **i**: ocultar/mostrar terminal pi.

## Herramientas y ventanas flotantes
- **N**: Boletín Matutino · **D**: Autodiagnóstico Doctor · **C**: Chat de Oficina.
- **F**: Buscar documentos (`ragu` multimodal + Paperless/AFAM) · **K**: Bóveda Gmail 15 años.
- **S**: sincronizar Espina · **Y**: snapshot git repos.
- **?**: esta ayuda · **q**: salir de `ho tui`.

## Navegación Rex (ventanas vs paneles)
- **Ventanas** = pestañas superiores: **Ctrl+Tab / Ctrl+Shift+Tab**, **Cmd+Shift+] / [**, **Cmd+1..9**.
- **Paneles** = divisiones dentro de una ventana: **Option+Cmd+←/→/↑/↓** (direccional), **Cmd+] / Cmd+[** (siguiente/anterior), **Ctrl+A O / ;** (estilo TUIOS).
- **Crear panel**: **Cmd+D** (derecha) · **Cmd+Shift+D** (abajo).
- **Visores flotantes** (`ho view`): **Ctrl+A M** minimizar el activo · **Ctrl+A Shift+M** minimizar todos.
- **Modo ventana TUIOS** (`Ctrl+A Esc`): **hjkl / flechas** foco · **Shift+flechas** mover panel · **Esc / i / Enter** volver al terminal.
- **Ayuda rápida de teclas Rex**: **Ctrl+A Shift+/**
"""


class WorkspacesModal(_BaseModal):
    """Minimal Apple-grade workspace switcher: every panel by number and name."""

    BINDINGS = [
        Binding("escape", "cancel", "Cerrar"),
        Binding("q", "cancel", "Cerrar"),
    ] + [Binding(str(i), f"pick('{i}')", str(i), show=False) for i in range(10)]

    def __init__(self, entries: list[tuple[int, str, str, int]], *, active_idx: int = 0) -> None:
        super().__init__()
        self.entries = entries  # [(idx, tab_key, label, count)]
        self.active_idx = active_idx

    def compose(self) -> ComposeResult:
        with Vertical(id="ws-win", classes="modal-win compact") as win:
            win.border_title = "ESCRITORIOS"
            win.border_subtitle = "Pulsa 0-9 o haz clic · Esc cierra"
            with Grid(id="ws-grid"):
                for idx, tname, label, count in self.entries:
                    suffix = f"  ·  {count}" if count else ""
                    variant = "primary" if idx == self.active_idx else "default"
                    yield Button(f"{idx}  {label}{suffix}", id=f"ws-{tname}", variant=variant)
            with Horizontal(classes="modal-footer"):
                yield Button("Cerrar (Esc)", id="ws-cancel")

    def action_cancel(self) -> None:
        self.dismiss(None)

    def action_pick(self, key: str) -> None:
        try:
            idx = int(key)
        except (TypeError, ValueError):
            return
        if 0 <= idx < len(self.entries):
            self.dismiss(idx)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        bid = event.button.id or ""
        if bid.startswith("ws-") and bid != "ws-cancel":
            tname = bid[3:]
            for idx, key, _label, _count in self.entries:
                if key == tname:
                    self.dismiss(idx)
                    return
        elif bid == "ws-cancel":
            self.dismiss(None)


class HelpModal(_BaseModal):
    BINDINGS = [
        Binding("escape", "close", "Cerrar"),
        Binding("q", "close", "Cerrar"),
        Binding("?", "close", "Cerrar"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-win", classes="modal-win") as win:
            win.border_title = "AYUDA · ATAJOS Y FLUJOS DEL COCKPIT"
            win.border_subtitle = "Esc / q cerrar"
            with VerticalScroll(classes="modal-scroll"):
                yield Markdown(HELP_MARKDOWN)
            with Horizontal(classes="modal-footer"):
                yield Button("Cerrar (Esc)", id="help-close", variant="primary")

    def on_button_pressed(self, _event: Button.Pressed) -> None:
        self.dismiss(None)
