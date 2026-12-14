"""`ho afam tui` — a curses browser over the AFAM titles database.

Separate from `ho tui` on purpose: `ho tui` is a 1 400-line event loop for radar
items and tasks. The AFAM work needs another shape — title → evidence documents →
verbatim quote, with flags and points visible at the same time.

Data comes from the Mac (`~/afam-work/titles.db`) in ONE ssh round-trip: 324
titles + 348 evidence rows + ~1 100 flags is ~50 KB of JSON, so scrolling and
filtering cost nothing after start-up.

The evidence class is computed **on the Mac with the skill's own
`afam.source_kind()`**, so this view cannot disagree with what `rules.py` used to
set `status`.

Read-only by design: the Mac worker is the single writer of titles.db.
"""

from __future__ import annotations

import base64
import curses
import json
import os
import shlex
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

from .afam import afam_cfg

REMOTE_SCRIPT = r"""
import json, sqlite3, sys
from pathlib import Path
home = Path(sys.argv[1])
sys.path.insert(0, str(Path.home() / ".pi/agent/skills/document-rag/afam"))
import afam

conn = sqlite3.connect(str(home / "titles.db"))
conn.row_factory = sqlite3.Row

def rows(sql):
    return [dict(r) for r in conn.execute(sql)]

out = {}
out["titles"] = rows("SELECT * FROM titles ORDER BY category, year, id")
out["scores"] = {str(r["title_id"]): r for r in rows("SELECT * FROM scores")}
out["flags"] = rows("SELECT title_id, sha256, code, severity, message FROM flags ORDER BY severity DESC")
out["docs"] = rows("SELECT sha256, path, doc_type, pages, extractor, needs_ocr, owner FROM docs")
out["evidence"] = rows(
    "SELECT e.title_id, e.sha256, e.page, e.quote, e.is_primary,"
    " d.path, d.doc_type, d.pages, d.extractor, d.needs_ocr, d.owner"
    " FROM title_evidence e JOIN docs d ON d.sha256 = e.sha256")
try:
    run = rows("SELECT rubric_id, computed_at, summary_json FROM rubric_runs"
               " ORDER BY computed_at DESC LIMIT 1")
    out["run"] = run[0] if run else None
except sqlite3.Error:
    out["run"] = None

kinds = {}
for e in out["evidence"]:
    kinds.setdefault(e["title_id"], set()).add(afam.source_kind(e["path"], e["doc_type"]))
out["source_class"] = {
    str(tid): ("documentary" if "documentary" in ks
               else "self_declared" if "self_declared" in ks else "unknown")
    for tid, ks in kinds.items()}
print(json.dumps(out))
"""

FILTERS = ("all", "ok", "self", "needs", "excluded")
FILTER_LABELS = {
    "all": "tutti",
    "ok": "provati (documento)",
    "self": "solo autodichiarazione",
    "needs": "da documentare",
    "excluded": "esclusi",
}
CATS = ("all", "studio", "servizio", "artistico", "professionale")
HELP = [
    "  j / DOWN    riga successiva          k / UP     riga precedente",
    "  g / G       inizio / fine lista      J / K      scorri il dettaglio",
    "  1..5        tutti · studio · servizio · artistico · professionale",
    "  f           filtro stato (tutti → provati → solo CV → da documentare → esclusi)",
    "  /           cerca nel titolo/istituzione        Esc  annulla",
    "  c           copia l'id del titolo     d         copia il percorso del documento",
    "  o           apri il documento in Paperless (stampa URL)",
    "  r           ricarica dal Mac          ?         questo aiuto        q  esci",
    "",
    "  Il dettaglio a destra mostra: campi, punteggio e scomposizione,",
    "  TUTTI i flag, e OGNI documento di supporto con pagina e citazione.",
]


def _load(conf: dict[str, Any]) -> dict[str, Any]:
    local = Path(conf["work_dir"]).expanduser() / conf["db"]
    if local.is_file():   # the office owns the data now: read it in-process
        argv = [sys.executable, "-", str(local.parent)]
    else:
        argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
                conf["ssh_host"], f"python3 - {shlex.quote(conf['work_dir'])}"]
    cp = subprocess.run(argv, input=REMOTE_SCRIPT, capture_output=True, text=True,
                        timeout=int(conf["timeout_seconds"]))
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or "remote read failed").strip()[:300])
    return json.loads(cp.stdout)


def _osc52(text: str) -> None:
    if not text:
        return
    b64 = base64.b64encode(text.encode()).decode("ascii")
    sys.stdout.write(f"\033]52;c;{b64}\a")
    sys.stdout.flush()


def _put(win, y: int, x: int, text: str, attr: int = 0) -> None:
    """addstr that never raises on the last cell or on odd unicode."""
    try:
        height, width = win.getmaxyx()
        if y < 0 or y >= height or x >= width:
            return
        win.addstr(y, x, text[: max(0, width - x - 1)], attr)
    except (curses.error, UnicodeEncodeError, ValueError):
        pass


def _wrap(text: str, width: int) -> list[str]:
    out: list[str] = []
    for para in (text or "").split("\n"):
        out.extend(textwrap.wrap(para, max(20, width)) or [""])
    return out


class Browser:
    def __init__(self, data: dict[str, Any], conf: dict[str, Any]):
        self.data = data
        self.conf = conf
        self.cat = "all"
        self.filter = "all"
        self.query = ""
        self.sel = 0
        self.top = 0
        self.detail_top = 0
        self.detail_lines: list[tuple[str, int]] = []
        self.msg = ""
        self._index()

    # ------------------------------------------------------------------ data
    def _index(self) -> None:
        self.titles = {t["id"]: t for t in self.data["titles"]}
        self.ev: dict[int, list[dict]] = {}
        for e in self.data["evidence"]:
            self.ev.setdefault(e["title_id"], []).append(e)
        self.fl: dict[int, list[dict]] = {}
        for f in self.data["flags"]:
            if f["title_id"] is not None:
                self.fl.setdefault(f["title_id"], []).append(f)
        self.cls = {int(k): v for k, v in self.data.get("source_class", {}).items()}

    def rows(self) -> list[dict]:
        out = []
        q = self.query.lower()
        for t in self.data["titles"]:
            if self.cat != "all" and t["category"] != self.cat:
                continue
            cls = self.cls.get(t["id"], "unknown")
            st = t["status"]
            if self.filter == "ok" and st != "ok":
                continue
            if self.filter == "self" and cls != "self_declared":
                continue
            if self.filter == "needs" and st != "needs_evidence":
                continue
            if self.filter == "excluded" and st != "excluded":
                continue
            if q and q not in (t["title"] or "").lower() and q not in (t["institution"] or "").lower():
                continue
            s = self.data["scores"].get(str(t["id"])) or {}
            out.append({**t, "_pts": s.get("points") or 0.0,
                        "_cnt": s.get("counted") or 0, "_why": s.get("breakdown") or "",
                        "_cls": cls})
        out.sort(key=lambda r: (-r["_cnt"], -r["_pts"], r["category"], r["id"]))
        return out

    # --------------------------------------------------------------- drawing
    def draw(self, win) -> None:
        win.erase()
        height, width = win.getmaxyx()
        stack = width < 96
        rows = self.rows()
        run = self.data.get("run") or {}
        summary = json.loads(run["summary_json"]) if run.get("summary_json") else {}
        proven = summary.get("total", 0.0)
        potential = round(sum(c.get("points_potential", 0)
                              for c in summary.get("categories", {}).values()), 2)

        head = (f"AFAM · provato {proven:.2f} · potenziale {potential:.2f}"
                f" · {FILTER_LABELS[self.filter]}")
        if self.cat != "all":
            head += f" · {self.cat}"
        if self.query:
            head += f" · /{self.query}"
        _put(win, 0, 0, head.ljust(width - 1), curses.A_REVERSE)

        keys = "j/k move  J/K detail  f filter  1-5 cat  / search  c id  d doc  r reload  ? help  q quit"
        _put(win, height - 1, 0, (self.msg or keys).ljust(width - 1), curses.A_REVERSE)
        body_h = height - 2
        if not rows:
            _put(win, 2, 2, "nessun titolo con questo filtro")
            win.refresh()
            return
        self.sel = max(0, min(self.sel, len(rows) - 1))
        if self.sel < self.top:
            self.top = self.sel
        if self.sel >= self.top + body_h:
            self.top = self.sel - body_h + 1

        if stack:
            self._draw_list(win, rows, 1, 0, body_h, width)
            _put(win, height - 2, 0, "[Enter] dettaglio   [r] ricarica".ljust(width - 1),
                 curses.A_DIM)
        else:
            lw = max(52, width // 2)
            self._draw_list(win, rows, 1, 0, body_h, lw)
            self._draw_detail(win, rows[self.sel], 1, lw + 1, body_h, width - lw - 1)
        win.refresh()

    def _draw_list(self, win, rows, y0, x0, h, w) -> None:
        for i in range(self.top, min(len(rows), self.top + h)):
            r = rows[i]
            attr = curses.A_REVERSE if i == self.sel else 0
            src = {"documentary": "doc", "self_declared": "CV!", "unknown": "?"}[r["_cls"]]
            mark = "*" if r["_cnt"] else " "
            line = (f"{mark}{r['id']:>4} {r['category'][:4]:4s} {r['status'][:6]:6s} "
                    f"{r['_pts']:5.2f} {src:4s} {(r['title'] or '')[:max(6, w - 30)]}")
            _put(win, y0 + (i - self.top), x0, line, attr)

    def _detail_rows(self, r) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []
        t = r
        out.append((f"#{t['id']}  {t['title'] or '(senza titolo)'}", curses.A_BOLD))
        facts = [
            ("categoria", f"{t['category']} / {t['subtype']}"),
            ("istituzione", t["institution"] or "—"),
            ("data", (t["date_iso"] or t["date_text"] or str(t["year"] or "—"))),
            ("voto", t["grade"] or t["grade_norm"] or "—"),
            ("ore/giorni", f"{t['hours'] or '—'} / {t['days'] or '—'}"),
            ("contratto", t["contract_type"] or "—"),
            ("livello corso", t["course_level"] or "—"),
            ("disciplina", t["discipline"] or "—"),
            ("ruolo", t["role"] or "—"),
            ("luogo", t["venue"] or "—"),
            ("ente", t["organizer"] or "—"),
            ("etichetta/editore", t["label"] or t["publisher"] or "—"),
        ]
        for k, v in facts:
            out.append((f"  {k:17s} {v}", 0))
        score = self.data["scores"].get(str(t["id"])) or {}
        out.append(("", 0))
        out.append((f"PUNTI {score.get('points') or 0:.2f}   "
                    f"conteggiato: {'SÌ' if score.get('counted') else 'no'}   "
                    f"rank {score.get('rank') or '—'}", curses.A_BOLD))
        if score.get("breakdown"):
            for ln in _wrap(score["breakdown"], 100):
                out.append(("  " + ln, 0))
        out.append(("", 0))
        cls = {"documentary": "DOCUMENTO di terzi (dichiarabile)",
               "self_declared": "SOLO AUTODICHIARAZIONE (CV/lettera) — non provato",
               "unknown": "fonte non classificata — da guardare a mano"}[r["_cls"]]
        out.append((f"FONTE: {cls}", curses.A_BOLD))
        if t["notes"]:
            for ln in _wrap(t["notes"], 100):
                out.append(("  " + ln, 0))
        flags = self.fl.get(t["id"], [])
        out.append(("", 0))
        out.append((f"FLAG ({len(flags)})", curses.A_BOLD))
        for f in flags:
            out.append((f"  [{f['severity']}] {f['code']}: {f['message']}", 0))
        ev = self.ev.get(t["id"], [])
        out.append(("", 0))
        out.append((f"DOCUMENTI DI SUPPORTO ({len(ev)})", curses.A_BOLD))
        for e in ev:
            name = os.path.basename(e["path"] or "?")
            prim = "PRIMARIO" if e["is_primary"] else "secondario"
            owner = " · ALTRA PERSONA" if e["owner"] == "other" else ""
            out.append((f"  · {name}  p.{e['page'] or '?'}/{e['pages'] or '?'}"
                        f"  [{prim}] {e.get('extractor') or ''}{owner}", curses.A_BOLD))
            out.append((f"    sha {e['sha256'][:16]}…  {e['path']}", curses.A_DIM))
            for ln in _wrap(e["quote"] or "(nessuna citazione)", 96):
                out.append(("    " + ln, 0))
        return out

    def _draw_detail(self, win, r, y0, x0, h, w) -> None:
        lines = self._detail_rows(r)
        total = len(lines)
        self.detail_top = max(0, min(self.detail_top, max(0, total - h)))
        for i in range(h):
            idx = self.detail_top + i
            if idx >= total:
                break
            text, attr = lines[idx]
            _put(win, y0 + i, x0, text, attr)
        if total > h:
            _put(win, y0 + h - 1, x0 + w - 12, f"{self.detail_top + 1}-{min(total, self.detail_top + h)}/{total}",
                 curses.A_DIM)

    # ------------------------------------------------------------- actions
    def act(self, key: str, win) -> bool:
        rows = self.rows()
        cur = rows[self.sel] if rows else None
        if key in ("j", "KEY_DOWN"):
            self.sel += 1
            self.detail_top = 0
        elif key in ("k", "KEY_UP"):
            self.sel = max(0, self.sel - 1)
            self.detail_top = 0
        elif key == "g":
            self.sel = 0
        elif key == "G":
            self.sel = len(rows) - 1
        elif key == "J":
            self.detail_top += 5
        elif key == "K":
            self.detail_top = max(0, self.detail_top - 5)
        elif key in ("1", "2", "3", "4", "5"):
            self.cat = CATS[int(key) - 1]
            self.sel = 0
        elif key == "f":
            self.filter = FILTERS[(FILTERS.index(self.filter) + 1) % len(FILTERS)]
            self.sel = 0
        elif key == "/":
            self.query = self._prompt(win, "cerca: ")
            self.sel = 0
        elif key == "c" and cur:
            _osc52(str(cur["id"]))
            self.msg = f"id {cur['id']} copiato"
        elif key == "d" and cur:
            ev = self.ev.get(cur["id"], [])
            if ev:
                _osc52(ev[0]["path"] or "")
                self.msg = f"percorso copiato: {os.path.basename(ev[0]['path'] or '')}"
        elif key == "o" and cur:
            ev = self.ev.get(cur["id"], [])
            self.msg = f"file: {ev[0]['path']}" if ev else "nessun documento"
        elif key == "r":
            self.msg = "ricarico dal Mac…"
            try:
                self.data = _load(self.conf)
                self._index()
                self.msg = "ricaricato"
            except Exception as exc:  # noqa: BLE001 - surface any failure in the bar
                self.msg = f"errore: {exc}"
        elif key in ("q", "Q"):
            return False
        return True

    def _prompt(self, win, label: str) -> str:
        height, width = win.getmaxyx()
        buf = ""
        while True:
            _put(win, height - 1, 0, (label + buf).ljust(width - 1), curses.A_REVERSE)
            win.refresh()
            ch = win.get_wch()
            if ch in ("\n", "\r"):
                return buf
            if ch == "\x1b":
                return buf
            if ch in ("\x7f", "\b"):
                buf = buf[:-1]
            elif isinstance(ch, str) and ch.isprintable():
                buf += ch


def run(cfg: dict[str, Any]) -> int:
    conf = afam_cfg(cfg)
    try:
        data = _load(conf)
    except Exception as exc:  # noqa: BLE001 - no curses screen yet, plain message
        print(f"ho afam tui: {exc}", file=sys.stderr)
        return 1
    app = Browser(data, conf)

    def main(win):
        win.keypad(True)
        try:
            curses.curs_set(0)
        except (curses.error, AttributeError):
            pass
        while True:
            app.draw(win)
            try:
                ch = win.get_wch()
            except curses.error:
                continue
            key = ch if isinstance(ch, str) else str(ch)
            if key == "?":
                app.msg = "aiuto: vedi sotto (q per tornare)"
                win.erase()
                for i, line in enumerate(HELP):
                    _put(win, i + 1, 1, line)
                _put(win, len(HELP) + 2, 1, "premi un tasto per tornare")
                win.refresh()
                win.get_wch()
                app.msg = ""
                continue
            if not app.act(key, win):
                return

    curses.wrapper(main)
    return 0
