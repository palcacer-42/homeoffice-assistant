#!/usr/bin/env python3
"""Headless smoke test for `ho tui` — drives the real curses app through a PTY.

Why: the cockpit is the main human interface, and unit tests cannot catch curses
wiring bugs (dead keys, crash on a modal, blank frames). This starts the TUI
against a throwaway SQLite DB, types real keys, forces a full repaint (Ctrl-L)
before each assertion, and checks the rendered text.

Needs no TTY of its own, so it works over SSH and in CI:

    python3 scripts/tui-smoke.py            # quiet
    python3 scripts/tui-smoke.py -v         # also dump the final screen

Exit code 0 = all checks passed.
"""

from __future__ import annotations

import argparse
import fcntl
import os
import pty
import re
import select
import shutil
import struct
import sys
import tempfile
import termios
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

TOKENS = {
    "<esc>": b"\x1b",
    "<enter>": b"\r",
    "<tab>": b"\t",
    "<ctrl-l>": b"\x0c",
    "<ctrl-u>": b"\x15",
    "<up>": b"\x1b[A",
    "<down>": b"\x1b[B",
}
ANSI = re.compile(
    r"\x1b\[[0-9;?]*[a-zA-Z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][A-Z0-9]|\x1b[=>78]"
)


def seed_brain(root: Path) -> None:
    """Isolated brain tree so target resolution is tested without touching the real one."""
    inbox = root / "SHARED" / "INBOX"
    inbox.mkdir(parents=True, exist_ok=True)
    (inbox / "handoff.md").write_text("# Handoff smoke\n", encoding="utf-8")
    office = root / "SHARED" / "HOMEOFFICE" / "office"
    office.mkdir(parents=True, exist_ok=True)
    mail_dir = root / "SHARED" / "HOMEOFFICE" / "mail"
    mail_dir.mkdir(parents=True, exist_ok=True)
    (mail_dir / "CONTACTS-15Y-SUMMARY.json").write_text(
        '{"version":1,"total_messages_indexed":29439,"total_profiled":3620,'
        '"buckets":{"propose":915,"newsletter":718,"bteb_isolated":12,"skip":1975,"crm_warm_overlaps":26},'
        '"propose_by_relationship":{"Past Host / Booked Alex":165},'
        '"propose_by_warmth":{"A+ — Past Host / Collaborator":165},'
        '"propose_by_lang":{"IT":380,"DE":308},'
        '"propose_top_locations":[["Bologna, IT",103]],'
        '"newsletter_by_lang":{"IT":275},'
        '"year_span":{"min_year":2007,"max_year":2026,"recent_2023_2026_propose":207,"recent_2023_2026_newsletter":97},'
        '"action_guide":[{"category":"Anfitriones pasados","count":165,"where":"Excel","purpose":"Reactivar","next_step":"Dossier"}]}',
        encoding="utf-8",
    )
    # BRAIN tab: the shared task list the cockpit must show, filter and tick
    from datetime import date as _d, timedelta as _td
    old = (_d.today() - _td(days=30)).isoformat()
    (root / "SHARED" / "TASKS.md").write_text(
        "# TASKS — Shared Task List\n\nStatus markers: `[ ]` open · `[x]` done.\n\n"
        f"## {old} — workstation.local (pi) — tarea vieja del brain\n"
        "- [ ] **Cap worker memory** en el Nextcloud antiguo\n"
        "- [x] algo ya hecho\n\n"
        f"## {_d.today().isoformat()} — workstation.local (pi) — trabajo de hoy\n"
        "- [ ] **RADAR BTEB VACÍO** — proponer fuentes con `project: bteb`\n",
        encoding="utf-8",
    )

    # TODAY tab: a real TODO page the cockpit must parse, tick and never reformat
    from datetime import date as _date
    (office / f"TODO-{_date.today().isoformat()}.md").write_text(
        f"# TODO {_date.today().isoformat()}\n\n"
        "- [ ] **[BTEB] Pressefotos festlegen** — 2026-12-15 · APROBACIÓN: sí · `INBOX/handoff.md`\n"
        "- [ ] **[AFAM] [QUICK WIN] Dossier Rovigo senden** — 2026-12-20 · ~10 min · APROBACIÓN: no\n"
        "\n## Decisiones para Alex\n\n1. ¿Enviar mensaje a Anna hoy?\n"
        "\n## Registro\n- 07:40 — Turno de mañana generado.\n",
        encoding="utf-8",
    )


def seed(path: Path) -> None:
    from homeoffice.db import Database

    db = Database(path)
    for desk, source, ext, title, prio, deadline in [
        ("academic", "inpa", "a1", "Bando AFAM023 Liuto — Conservatorio di Bologna", "urgent", "2026-12-20"),
        ("academic", "inpa", "a2", "Bando Chitarra CODI/02 — Rovigo", "high", "2026-12-14"),
        ("academic", "inpa", "a3", "Bando Violino AFAM006 — Milano", "low", "2026-12-18"),
        ("agency", "rema", "g1", "Open Call for Baroque Ensembles — Utrecht 2027", "high", "2026-12-31"),
        ("agency", "fest", "g2", "Barocktrompeten Festival — trumpet & timpani", "high", "2027-01-15"),
        ("agency", "luth", "g3", "Cours de théorbe — Theorbo audition", "normal", "2027-02-01"),
        ("mail", "gmail", "m1", "REPLY · Konzertanfrage Spandau", "high", ""),
    ]:
        db.upsert_item(
            {
                "desk": desk,
                "source": source,
                "external_id": ext,
                "url": f"https://example.org/{ext}",
                "title": title,
                "rule_priority": prio,
                "deadline_at": deadline,
            }
        )
    db.add_task("Task mit URL-Ziel", "AFAM", "2026-12-20", notes="https://example.org/bando-smoke")
    # `SHARED/...` from a cwd that already ends in SHARED must not become SHARED/SHARED
    db.add_task("Task mit Datei-Ziel", "BTEB", "2026-12-15", notes="SHARED/INBOX/handoff.md")
    db.add_task("Task ohne Ziel", "General", "2026-12-31")
    db.close()


class Driver:
    def __init__(self, cols: int = 120, rows: int = 40) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        seed(Path(self.tmp.name) / "smoke.db")
        seed_brain(Path(self.tmp.name) / "brain")
        env = dict(os.environ)
        env.update(
            TERM="xterm-256color",
            ESCDELAY="25",  # make a bare ESC return immediately (prompt cancel, help close)
            HOMEOFFICE_DB_PATH=str(Path(self.tmp.name) / "smoke.db"),
            HOMEOFFICE_TUI_NO_STATE="1",
            HOMEOFFICE_OUTPUT_DIR=str(Path(self.tmp.name) / "out"),  # never write into the Brain
            HOMEOFFICE_AI_GATEWAY="http://127.0.0.1:9",  # fail fast, no real AI calls
            HOMEOFFICE_BRAIN_SHARED=str(Path(self.tmp.name) / "brain" / "SHARED"),
            HOMEOFFICE_PI_BIN="/nonexistent-pi-for-smoke",  # `p` must fail loudly, never spawn a real session
            # `o` opens "the editor" without blocking; NixOS has no /usr/bin/true
            HOMEOFFICE_EDITOR=shutil.which("true") or "true",
            # Deterministic: these checks cover the *fallback* path (editor, pi, chat)
            # in the cockpit itself, so never let this machine's Rex open a real pane.
            HO_PANES="0",
            PYTHONPATH=str(REPO),
        )
        self.pid, self.fd = pty.fork()
        if self.pid == 0:  # child: the real TUI, unmodified
            os.chdir(REPO)
            os.execvpe(
                sys.executable,
                [sys.executable, "-c", "from homeoffice.cli import main; raise SystemExit(main(['tui']))"],
                env,
            )
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        self.raw = ""

    def pump(self, seconds: float) -> None:
        end = time.time() + seconds
        while time.time() < end:
            ready, _, _ = select.select([self.fd], [], [], 0.05)
            if not ready:
                continue
            try:
                data = os.read(self.fd, 1 << 16)
            except OSError:
                break
            if not data:
                break
            text = data.decode("utf-8", "replace")
            self.raw += text
            if len(self.raw) > 400_000:  # keep memory bounded on long runs
                self.raw = self.raw[-200_000:]

    def send(self, keys: str, wait: float = 0.45) -> None:
        for token in re.findall(r"<[a-z-]+>|.", keys, flags=re.S):
            raw = TOKENS.get(token)
            if raw is None and token.startswith("<"):
                raise ValueError(f"unknown token {token}")
            os.write(self.fd, raw if raw is not None else token.encode())
            self.pump(0.1)
        self.pump(wait)

    def screen(self, wait: float = 0.5) -> str:
        """Force a full repaint (Ctrl-L) and return the plain text of that frame."""
        mark = len(self.raw)
        os.write(self.fd, TOKENS["<ctrl-l>"])
        self.pump(wait)
        return ANSI.sub("", self.raw[mark:])

    def mark(self) -> int:
        return len(self.raw)

    def since(self, mark: int) -> str:
        return ANSI.sub("", self.raw[mark:])

    def close_modal(self) -> None:
        """ESC hasta que el modal desaparezca (un ESC suelto puede perderse)."""
        for _ in range(3):
            os.write(self.fd, TOKENS["<esc>"])
            self.pump(0.25)
            if "Esc/Espacio:Cerrar" not in ANSI.sub("", self.raw[-4000:]):
                return

    def close(self) -> None:
        try:
            os.write(self.fd, b"q")
            self.pump(0.5)
            os.kill(self.pid, 9)
        except OSError:
            pass
        try:
            os.waitpid(self.pid, 0)
        except OSError:
            pass
        self.tmp.cleanup()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-v", "--verbose", action="store_true", help="dump the final screen")
    args = ap.parse_args()

    failures: list[str] = []
    passed: list[str] = []
    frame = ""
    drv = Driver()

    last: dict[str, str] = {"frame": ""}

    def check(name: str, needle: str) -> None:
        if needle not in frame:
            # Un repintado puede llegar tarde: una segunda captura antes de fallar.
            retry = drv.since(drv.mark() - 1) + drv.screen()
            if needle in retry:
                passed.append(name)
                print(f"  ok  {name} (retry)")
                return
            last["frame"] = frame
            failures.append(f"{name}: expected {needle!r} on screen")
            return
        passed.append(name)
        print(f"  ok  {name}")

    try:
        drv.pump(2.0)
        frame = drv.screen()
        check("boot header", "HOMEOFFICE")
        check("boot tab bar", "1:Hoy")
        check("boot tab bar mail", "2:Correo")
        # TODAY tab: parsed page, decisions visible, `x` ticks the box + logs to Registro
        check("today tab boots", "1:Hoy")
        check("today row", "Pressefotos festlegen")
        check("today decisions", "DECISIONES PARA PEDRO")
        check("today preview due", "Plazo:")
        mark = drv.mark()
        drv.send("p", wait=0.8)
        frame = drv.since(mark)
        check("today pi handover does not crash", "pi not found")
        mark = drv.mark()
        drv.send("x")
        frame = drv.since(mark)
        check("today tick works", "Marcada:")
        todo_file = Path(drv.tmp.name) / "brain" / "SHARED" / "HOMEOFFICE" / "office"
        page = sorted(todo_file.glob("TODO-*.md"))[-1].read_text(encoding="utf-8")
        if "- [x] **[BTEB] Pressefotos" in page and "(ho tui)" in page:
            passed.append("today tick writes back")
            print("  ok  today tick writes back")
        else:
            failures.append("today tick did not write back to the TODO page")

        # Newsletter modal (`N`) & Contacts modal (`K`)
        drv.send("N")
        frame = drv.screen()
        check("newsletter modal opens", "BOLETÍN MATUTINO")
        drv.close_modal()
        drv.send("K")
        frame = drv.screen()
        check("contacts modal opens", "BÓVEDA GMAIL 15 AÑOS")
        drv.close_modal()

        # MAIL tab: read-only Gmail triage, filter `f` enabled + same review keys as desks
        drv.send("2")
        frame = drv.screen()
        check("mail tab", "2:Correo")
        check("mail row", "Konzertanfrage Spandau")
        check("mail preview", "MAIL")
        check("mail keybar", "Respondido")
        mark = drv.mark()
        drv.send("T")
        frame = drv.since(mark)
        check("promote mail to task pre-fills title", "Título nueva tarea")
        drv.send("<esc>")
        mark = drv.mark()
        drv.send("f", wait=0.5)
        frame = drv.since(mark) + drv.screen()
        check("mail filter works", "Filtro:")
        drv.send("f")
        drv.send("f")

        drv.send("3")                            # AFAM desk (3rd tab)
        frame = drv.screen()
        check("boot ranked list", "Bando AFAM023 Liuto")
        check("boot keybar", "Buscar")
        check("boot preview", "ÍTEM #")

        drv.send("/liuto<enter>")
        frame = drv.screen()
        check("search applies", "Buscar: 'liuto'")
        if "Bando Violino" in frame:
            failures.append("search: non-matching item still visible")
        else:
            passed.append("search hides non-matches")
            print("  ok  search hides non-matches")

        drv.send("/<ctrl-u><enter>")
        frame = drv.screen()
        check("search clears", "Búsqueda limpia.")
        check("search cleared restores list", "Bando Chitarra")

        drv.send("t")
        frame = drv.screen()
        check("sort cycles", "Orden: Plazo")
        check("sort shown in header", "Plazo")

        drv.send("f")
        frame = drv.screen()
        check("filter cycles", "Filtro: Todos")

        drv.send("v")
        frame = drv.screen()
        check("dismissed toggle", "incl.desc")

        drv.send("s")
        frame = drv.screen()
        check("star marks", "marcado ★")
        drv.send("U")
        frame = drv.screen()
        check("undo restores", "Deshecho")

        drv.send("?")
        frame = drv.screen()
        check("help overlay", "ATAJOS DE TECLADO")
        drv.send("<esc>")
        frame = drv.screen()
        if "ATAJOS DE TECLADO" in frame:
            failures.append("help overlay did not close")
        else:
            passed.append("help closes")
            print("  ok  help closes")

        mark = drv.mark()
        drv.send("n")
        frame = drv.since(mark)
        check("new task prompt", "Título nueva tarea")
        mark = drv.mark()
        drv.send("<esc>")
        frame = drv.since(mark)
        check("prompt cancels", "Cancelado.")

        drv.send("6")
        frame = drv.screen()
        check("tasks tab", "6:Tareas")
        check("tasks keybar", "Nueva")
        check("tasks keybar pi", "pi")
        check("tasks keybar open", "Abrir")
        # A task row must be actionable from the cockpit: target in preview,
        # `enter`/`o` opens it, `e` edits it, `p` hands it to pi and comes back.
        check("task preview shows target", "Destino (enter/o abre")
        check("task preview resolves SHARED path once", "brain/SHARED/INBOX/handoff.md")

        mark = drv.mark()
        drv.send("o", wait=0.6)                  # first row = file target
        frame = drv.since(mark)
        check("open file returns to cockpit", "De vuelta en el cockpit")

        drv.send("j")
        frame = drv.screen()
        check("task preview shows url", "https://example.org/bando-smoke")

        drv.send("j")
        mark = drv.mark()
        drv.send("o")
        frame = drv.since(mark)
        check("open without target explains itself", "sin destino")

        mark = drv.mark()
        drv.send("e")
        frame = drv.since(mark)
        check("edit task prompt", "Título")
        drv.send("<enter><enter><enter>", wait=0.4)   # title, project, due → target prompt
        frame = drv.since(mark)
        check("edit task target prompt", "Destino: ruta handoff / URL / paso")
        drv.send("<esc>")

        mark = drv.mark()
        drv.send("p", wait=1.2)
        frame = drv.since(mark)
        check("pi handover fails loudly when binary missing", "pi not found")
        frame = drv.screen()                     # the cockpit must be usable again
        check("cockpit recovers after pi", "6:Tareas")

        # In-cockpit Waiting-For lifecycle (`w` park -> `v` show parked -> `U` undo)
        mark = drv.mark()
        drv.send("w", wait=0.4)
        frame = drv.since(mark)
        check("wait task prompt", "Esperando a")
        drv.send("Anna", wait=0.3)
        drv.send("<enter>", wait=0.3)
        drv.send("2099-12-31", wait=0.3)
        drv.send("<enter>", wait=0.6)
        frame = drv.screen()
        check("wait parks task", "en En espera")
        drv.send("v")
        frame = drv.screen()
        check("tasks v shows parked waiting", "incl.espera")
        drv.send("v")
        drv.send("U")
        frame = drv.screen()
        check("undo restores waiting task to open", "abierta de nuevo")

        # Anotar (`a`): comentar la tarea sin reescribirla; queda en el historial.
        mark = drv.mark()
        drv.send("a", wait=0.4)
        frame = drv.since(mark)
        check("annotate prompt in tasks", "Anotar T#")
        drv.send("comentario smoke", wait=0.3)
        drv.send("<enter>", wait=0.6)
        frame = drv.screen()
        check("annotation saved", "Anotado en T#")
        check("annotation visible in preview", "comentario smoke")

        # In-cockpit Doctor modal (`D`), Spine tab (`6`), Doc search (`F`), Chat (`C`)
        drv.send("D")
        frame = drv.screen()
        check("doctor modal opens in cockpit", "HOMEOFFICE DOCTOR")
        drv.send("<esc>")
        frame = drv.screen()
        if "sqlite_integrity" in frame:
            failures.append("doctor modal did not close on Esc")
        else:
            passed.append("doctor modal closes")
            print("  ok  doctor modal closes")

        drv.send("7")
        frame = drv.screen()
        check("spine tab inside cockpit", "7:Espina")
        check("spine preview write-through status", "Espina write-through: OK")

        mark = drv.mark()
        drv.send("F")
        frame = drv.since(mark)
        check("doc search prompt in cockpit", "Buscar documento en Ryzen")
        drv.send("<esc>")

        mark = drv.mark()
        drv.send("C")
        frame = drv.since(mark)
        check("office chat prompt in cockpit", "Preguntar al Asistente")
        drv.send("<esc>")

        drv.send("L")
        frame = drv.screen()
        check("proposals modal opens", "PROPUESTAS PENDIENTES")
        drv.close_modal()

        # BRAIN tab (`9`): TASKS.md visible where the work happens
        drv.send("9")
        frame = drv.screen()
        check("brain tab", "9:Brain")
        check("brain lists old task", "Cap worker memory")
        check("brain lists today task", "RADAR BTEB")
        check("brain shows age", "30d")
        check("brain preview section", "SECCIÓN")
        mark = drv.mark()
        drv.send("p", wait=0.8)
        frame = drv.since(mark)
        check("brain pi handover does not crash", "pi not found")
        if "algo ya hecho" in frame:
            failures.append("brain tab shows completed items")
        else:
            passed.append("brain hides completed items")
            print("  ok  brain hides completed items")
        drv.send("f")
        frame = drv.screen()
        check("brain stale filter", "Vista:>14 días")
        if "RADAR BTEB" in frame:
            failures.append("stale filter did not hide the fresh item")
        else:
            passed.append("stale filter hides fresh items")
            print("  ok  stale filter hides fresh items")
        drv.send("f")
        mark = drv.mark()
        drv.send("x", wait=0.6)
        frame = drv.since(mark) + drv.screen()
        check("brain tick works", "marcada [x]")
        tasks_md = Path(drv.tmp.name) / "brain" / "SHARED" / "TASKS.md"
        text = tasks_md.read_text(encoding="utf-8")
        if "- [x] **Cap worker memory** en el Nextcloud antiguo (ho tui," in text:
            passed.append("brain tick writes back")
            print("  ok  brain tick writes back")
        else:
            failures.append("brain tick did not write back to TASKS.md")

        # Anotar en el brain (`a`): una línea indentada bajo el ítem, sin tocar su texto.
        mark = drv.mark()
        drv.send("a", wait=0.4)
        frame = drv.since(mark)
        check("annotate prompt in brain", "Nota bajo la línea")
        drv.send("nota smoke brain", wait=0.3)
        drv.send("<enter>", wait=0.6)
        frame = drv.screen() + drv.since(mark)
        check("brain annotation saved", "Nota añadida en la línea")
        text = tasks_md.read_text(encoding="utf-8")
        if "  - nota smoke brain (ho tui ·" in text:
            passed.append("brain annotation writes an indented bullet")
            print("  ok  brain annotation writes an indented bullet")
        else:
            failures.append("brain annotation did not write an indented bullet")
        check("annotation shown in brain preview", "nota smoke brain")

        drv.send("5")
        frame = drv.screen()
        check("aperto tab", "5:Aperto")
        check("aperto shows lute", "théorbe")
        if "Barocktrompeten Festival" in frame:
            failures.append("aperto tab leaked a BTEB item")
        else:
            passed.append("aperto hides BTEB items")
            print("  ok  aperto hides BTEB items")
        mark = drv.mark()
        drv.send("c")
        frame = drv.since(mark)
        check("classify prompt", "Proyecto de")
        drv.send("<esc>", wait=0.4)
        drv.send("4")
        frame = drv.screen()
        check("bteb tab", "4:BTEB")
        check("bteb shows trumpets", "Barocktrompeten Festival")
        if "théorbe" in frame:
            failures.append("bteb tab leaked an Aperto item")
        else:
            passed.append("bteb hides Aperto items")
            print("  ok  bteb hides Aperto items")
        mark = drv.mark()
        drv.send("P")
        frame = drv.since(mark)
        check("project scope cycles", "Foco de proyecto: BTEB")
        drv.send("M")
        frame = drv.screen()
        check("menu modal opens", "FUNCIONES ·")
        check("menu lists classify", "Proyecto")
        drv.send("<esc>")

        # Live update must answer immediately (worker thread) instead of freezing the UI.
        mark = drv.mark()
        drv.send("u", wait=0.5)
        frame = drv.since(mark)
        check("live update shows spinner", "Esc cancels")
        mark = drv.mark()
        drv.send("<esc>", wait=0.5)
        frame = drv.since(mark)
        if "Cancelling" not in frame and "Update cancelled" not in frame:
            failures.append("live update: Esc did not request a cancel")
        else:
            passed.append("live update cancels")
            print("  ok  live update cancels")
    finally:
        if "Traceback" in drv.raw:
            failures.append("the TUI raised a Python traceback")
            idx = drv.raw.find("Traceback")
            detail = ANSI.sub("", drv.raw[idx : idx + 2000])
            print("\n--- traceback from the cockpit ---", file=sys.stderr)
            print(detail, file=sys.stderr)
        frame = drv.screen()
        drv.close()

    if args.verbose:
        print("\n--- final screen ---")
        print(frame)
    if failures and last.get("frame"):
        print("\n--- last captured frame (tail) ---")
        print(last["frame"][-900:])
    if failures:
        print("\nFAILED:")
        for f in failures:
            print(f"  - {f}")
        return 1
    print(f"\nTUI smoke: all {len(passed)} checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
