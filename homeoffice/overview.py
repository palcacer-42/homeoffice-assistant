"""Rich project-by-project analysis, ragu intelligence, and unified office overview.

Pure Python 3 stdlib, fast (<150 ms on the Pi), read-only:
  - `analyze_recent_work()`: mines yesterday + overnight results across ALL
    `PROJECTS/*.md`, `DECISIONS.md`, `NOTES/*/*.md`, `INBOX/*.md`, `TODO-<prev>.md`,
    and completed `office_tasks` — extracting actual outcomes & metrics instead of
    bare filenames or host signatures.
  - `collect_ragu_intel()`: parses `ragu-night-*.md`, `ragu-review-sheet-*.md`,
    `ragu-architecture-*.md`, and `afam-punteggio-research-plan-*.md` for index
    counts, multimodal embedding findings, naming verdicts, and open decisions.
  - `collect_project_states()`: computes live per-project cards for BTEB (tasks +
    Johann shared TODOs + BTEB mail + radar, strictly isolated), Aperto (tasks +
    mail + radar, isolated), AFAM (Liuto verdict + bandi + tasks), ragu, and
    Newsletter.
  - `build_overview()`: single structured payload consumed by `newsletter.py`,
    `/api/overview`, and `tui_modern` (`0:Noticias` + project workspaces).
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

from . import mail as mailmod
from . import projects as projmod
from . import today as todaymod
from .contacts import load_summary as load_contacts_summary
from .desks.briefing import read_bteb_shared_todos

CATEGORY_ORDER: tuple[str, ...] = (
    "BTEB (Aislado)",
    "Aperto Artists",
    "AFAM y Academia",
    "ragu & Embeddings",
    "HomeOffice / Dev",
    "Newsletter & Editorial",
    "Sonate / Proyectos Artísticos",
    "Infraestructura / HomeCloud",
    "Personal / General",
)

_SIGNATURE_ONLY_RE = re.compile(
    r"^(?:[\w.\-]+(?:\s*\([^)]+\))?|(?:\d{1,3}\.){3}\d{1,3}(?:\s*\([^)]+\))?)$"
)

_PROJECT_FILE_CATEGORY = {
    "ManagementAgency.md": "BTEB (Aislado)",
    "ManagementAgency-CRM.md": "BTEB (Aislado)",
    "ManagementAgency-MANUAL.md": "BTEB (Aislado)",
    "ManagementAgency-MANUAL-DE.md": "BTEB (Aislado)",
    "ManagementAgency-Johann-Todo.md": "BTEB (Aislado)",
    "ManagementAgency-Todo-Shared.md": "BTEB (Aislado)",
    "ManagementAgency-Italien-DB.md": "BTEB (Aislado)",
    "ApertoArtists.md": "Aperto Artists",
    "ApertoArtists-CRM.md": "Aperto Artists",
    "ApertoArtists-Grants-2027.md": "Aperto Artists",
    "ApertoArtists-MANUAL.md": "Aperto Artists",
    "ApertoArtists-PRESENTACION.md": "Aperto Artists",
    "ApertoArtists-PROMPT.md": "Aperto Artists",
    "ApertoArtists-Lead-SuccedeSoloABologna.md": "Aperto Artists",
    "ApertoArtists-Venue-MIM-Berlin.md": "Aperto Artists",
    "ApertoArtists-Venue-MuseoMusica-Bologna.md": "Aperto Artists",
    "ApertoArtists-Venue-SanColombano-Bologna.md": "Aperto Artists",
    "PedroalcacerNewsletter.md": "Newsletter & Editorial",
    "SonateInStileBolognese.md": "Sonate / Proyectos Artísticos",
    "HomeOfficeAssistant.md": "HomeOffice / Dev",
    "Office.md": "HomeOffice / Dev",
    "Webpage.md": "HomeOffice / Dev",
    "pedroalcacer-com.md": "HomeOffice / Dev",
    "HomeCloud.md": "Infraestructura / HomeCloud",
    "TraditionalAnimationCourse.md": "Personal / General",
    "Gaming.md": "Personal / General",
    "OsmAnd.md": "Personal / General",
}


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _de_md(text: str) -> str:
    s = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    s = re.sub(r"`(.+?)`", r"\1", s)
    s = re.sub(r"\[(.+?)\]\((.+?)\)", r"\1", s)
    return re.sub(r"\s+", " ", s).strip()


def _short(text: str, limit: int = 160) -> str:
    s = re.sub(r"\s+", " ", text).strip()
    return s if len(s) <= limit else s[: limit - 1].rstrip() + "…"


def categorize_text(text: str, project_hint: str = "") -> str:
    """Classify a task, note, or log entry into one of CATEGORY_ORDER."""
    low = f"{project_hint} {text}".lower()
    if any(k in low for k in ("bteb", "johann", "plietzsch", "schütz", "bode-museum", "managementagency", "anna", "beispiel")):
        return "BTEB (Aislado)"
    if any(k in low for k in ("aperto", "bologna", "mazzacorati", "succede solo", "bal'danza", "insula", "rema", "quadri", "genus bononiae")):
        return "Aperto Artists"
    if any(k in low for k in ("afam", "latina", "venezia", "punteggio", "conservator", "liuto", "mascardi", "ferrara", "alessandria", "inpa", "graduatoria")):
        return "AFAM y Academia"
    if any(k in low for k in ("ragu", "qwen3-vl", "chandra", "embedding", "review-sheet", "name-proposals")):
        return "ragu & Embeddings"
    if any(k in low for k in ("newsletter", "boletín semanal", "quincenal", "pedroalcacernewsletter")):
        return "Newsletter & Editorial"
    if any(k in low for k in ("sonate", "stile bolognese", "san vitale")):
        return "Sonate / Proyectos Artísticos"
    if any(k in low for k in ("homecloud", "nextcloud", "syncthing", "paperless", "immich", "nixos", "usb", "hdd", "borg")):
        return "Infraestructura / HomeCloud"
    if any(k in low for k in ("homeoffice", "ho ", "office", "spine", "tui", "keep-watch", "mail", "postfach", "morgenpost", "boletín", "gws", "rex", "dev", "webpage", "pedroalcacer-com")):
        return "HomeOffice / Dev"
    return "Personal / General"


def _extract_highlights(lines: list[str], *, limit: int = 4) -> list[str]:
    """Extract factual bullet lines or lead paragraphs from markdown body lines."""
    out: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s or s.startswith(("#", "---", "|", "```", "<!--", ">", "**Status", "**Date", "**Domain", "**Related", "Status:", "Date:", "Fonti:")):
            continue
        if s.startswith(("- ", "* ")):
            cleaned = _short(_de_md(s[2:].strip()), 155)
            if cleaned and not cleaned.startswith("—"):
                out.append(cleaned)
        elif re.match(r"^\d+[.)]\s+", s):
            cleaned = _short(_de_md(re.sub(r"^\d+[.)]\s+", "", s)), 155)
            if cleaned:
                out.append(cleaned)
        elif not out and len(s) >= 24:
            out.append(_short(_de_md(s), 155))
        if len(out) >= limit:
            break
    return out


def _dated_sections(md: str, day_iso: str) -> list[tuple[str, list[str]]]:
    """Return [(headline, body_lines)] for all `## YYYY-MM-DD — ...` blocks matching `day_iso`."""
    prefix = f"## {day_iso}"
    blocks: list[tuple[str, list[str]]] = []
    cur_head: str | None = None
    cur_lines: list[str] = []
    for raw in md.splitlines():
        if raw.startswith("## "):
            if cur_head is not None:
                blocks.append((cur_head, cur_lines))
            if raw.startswith(prefix):
                rest = raw[len(prefix):].lstrip(" —-:")
                cur_head = rest.strip()
                cur_lines = []
            else:
                cur_head = None
                cur_lines = []
        elif cur_head is not None:
            cur_lines.append(raw)
    if cur_head is not None:
        blocks.append((cur_head, cur_lines))
    return blocks


def analyze_recent_work(shared_dir: Path, db: Any = None, day: date | None = None) -> dict[str, Any]:
    """Deep project-by-project synthesis of yesterday + overnight activity."""
    day = day or date.today()
    prev = day - timedelta(days=1)
    by_cat: dict[str, list[dict[str, Any]]] = {c: [] for c in CATEGORY_ORDER}
    seen_keys: set[str] = set()

    def _add(cat: str, headline: str, highlights: list[str] | None = None, *, source: str = "", when: str = "ayer") -> None:
        clean_head = _short(_de_md(headline), 140)
        if not clean_head:
            return
        key = f"{cat}|{clean_head.lower()[:55]}"
        if key in seen_keys:
            return
        seen_keys.add(key)
        by_cat.setdefault(cat, []).append({
            "headline": clean_head,
            "highlights": [h for h in (highlights or []) if h and h.lower()[:45] != clean_head.lower()[:45]][:4],
            "source": source,
            "when": when,
        })

    # 1. Completed office tasks (prev + today)
    if db is not None:
        for d_target, when_lbl in ((prev, "ayer"), (day, "hoy")):
            try:
                rows = db.conn.execute(
                    "SELECT id, title, project FROM office_tasks "
                    "WHERE status = 'done' AND substr(updated_at, 1, 10) = ? "
                    "ORDER BY updated_at DESC LIMIT 20",
                    (d_target.isoformat(),),
                ).fetchall()
            except Exception:
                rows = []
            for r in rows:
                proj = str(r["project"] or "General")
                title = str(r["title"] or "")
                _add(categorize_text(title, proj), f"T#{r['id']} [{proj}] {title}", source="office_tasks", when=when_lbl)

    # 2. Checked TODO items & Registro from yesterday
    office_dir = shared_dir / "HOMEOFFICE" / "office"
    prev_todo = _read(office_dir / f"TODO-{prev.isoformat()}.md")
    if prev_todo:
        for ln in prev_todo.splitlines():
            s = ln.strip()
            if s.lower().startswith("- [x]"):
                body = _de_md(re.sub(r"^-\s*\[[xX]\]\s*", "", s)).split(" — ")[0]
                _add(categorize_text(s), f"Completado TODO: {body}", source=f"HOMEOFFICE/office/TODO-{prev.isoformat()}.md")
        in_reg = False
        for ln in prev_todo.splitlines():
            if ln.startswith("## "):
                in_reg = ln[3:].strip().lower().startswith(("registro", "verlauf"))
                continue
            if in_reg and ln.strip().startswith("- ") and "✓" not in ln and not ln.strip().startswith("- —"):
                txt = _de_md(ln.strip()[2:])
                _add(categorize_text(txt), txt, source=f"HOMEOFFICE/office/TODO-{prev.isoformat()}.md")

    # 3. Dated entries across ALL PROJECTS/*.md (prev + today)
    proj_dir = shared_dir / "PROJECTS"
    if proj_dir.is_dir():
        for pf in sorted(proj_dir.glob("*.md")):
            txt = _read(pf)
            if not txt:
                continue
            default_cat = _PROJECT_FILE_CATEGORY.get(pf.name, "")
            for d_target, when_lbl in ((prev, "ayer"), (day, "hoy")):
                for head, body in _dated_sections(txt, d_target.isoformat()):
                    highlights = _extract_highlights(body, limit=4)
                    topic = head
                    if not topic or _SIGNATURE_ONLY_RE.match(topic):
                        topic = highlights[0] if highlights else pf.stem
                    elif " — " in topic:
                        left, right = topic.split(" — ", 1)
                        if _SIGNATURE_ONLY_RE.match(left.strip()) and right.strip():
                            topic = right.strip()
                    cat = default_cat or categorize_text(f"{pf.stem} {topic} {' '.join(highlights)}")
                    _add(cat, topic, highlights, source=f"PROJECTS/{pf.name}", when=when_lbl)

    # 4. Recent decisions in DECISIONS.md
    dec_path = shared_dir / "DECISIONS.md"
    dec_txt = _read(dec_path)
    if dec_txt:
        for d_target, when_lbl in ((prev, "ayer"), (day, "hoy")):
            for head, body in _dated_sections(dec_txt, d_target.isoformat()):
                highlights = _extract_highlights(body, limit=3)
                topic = head or (highlights[0] if highlights else "Decisión registrada")
                if _SIGNATURE_ONLY_RE.match(topic) and highlights:
                    topic = highlights[0]
                cat = categorize_text(f"{topic} {' '.join(highlights)}")
                _add(cat, f"Decisión: {topic}", highlights, source="DECISIONS.md", when=when_lbl)

    # 5. NOTES/*/*.md created or dated yesterday / today
    notes_root = shared_dir / "NOTES"
    if notes_root.is_dir():
        prev_s = prev.isoformat()
        day_s = day.isoformat()
        compact_prev = prev_s.replace("-", "")
        compact_day = day_s.replace("-", "")
        for dom in ("01-fleet", "02-agents", "03-desktop", "04-incidents", "05-guides"):
            dpath = notes_root / dom
            if not dpath.is_dir():
                continue
            for f in sorted(dpath.glob("*.md")):
                if f.name.startswith("_"):
                    continue
                txt = _read(f)
                head_chunk = txt[:1600]
                when_lbl = ""
                if f"**Date:** {day_s}" in head_chunk or day_s in f.name or compact_day in f.name:
                    when_lbl = "hoy"
                elif f"**Date:** {prev_s}" in head_chunk or prev_s in f.name or compact_prev in f.name:
                    when_lbl = "ayer"
                else:
                    try:
                        m_day = datetime.fromtimestamp(f.stat().st_mtime).date()
                        if m_day == day:
                            when_lbl = "hoy"
                        elif m_day == prev:
                            when_lbl = "ayer"
                    except OSError:
                        pass
                if not when_lbl:
                    continue
                lines = txt.splitlines()
                h1 = next((ln.lstrip("# ").strip() for ln in lines if ln.startswith("# ")), f.stem)
                highlights = _extract_highlights(lines[1:45], limit=3)
                cat = categorize_text(f"{f.name} {h1} {' '.join(highlights)}", dom)
                _add(cat, h1, highlights, source=f"NOTES/{dom}/{f.name}", when=when_lbl)

    # 6. INBOX handoffs created or updated yesterday/today
    inbox_dir = shared_dir / "INBOX"
    if inbox_dir.is_dir():
        for f in sorted(inbox_dir.glob("*.md")):
            if f.name.endswith("-reply.md"):
                continue
            when_lbl = ""
            if day.isoformat() in f.name:
                when_lbl = "hoy"
            elif prev.isoformat() in f.name:
                when_lbl = "ayer"
            else:
                try:
                    m_day = datetime.fromtimestamp(f.stat().st_mtime).date()
                    if m_day == day:
                        when_lbl = "hoy"
                    elif m_day == prev:
                        when_lbl = "ayer"
                except OSError:
                    continue
            if not when_lbl:
                continue
            txt = _read(f)[:2000]
            m_st = re.search(r"(?m)^status:\s*([a-zA-Z_-]+)\s*$", txt)
            st = m_st.group(1).lower() if m_st else "open"
            body = re.sub(r"\A---\s*\n.*?\n---\s*\n?", "", txt, count=1, flags=re.S)
            h1 = next((ln.lstrip("# ").strip() for ln in body.splitlines() if ln.startswith("# ")), f.stem)
            highlights = _extract_highlights(body.splitlines()[1:25], limit=2)
            cat = categorize_text(f"{f.name} {h1}")
            _add(cat, f"Handoff [{st}]: {h1}", highlights, source=f"INBOX/{f.name}", when=when_lbl)

    active_order = [c for c in CATEGORY_ORDER if by_cat.get(c)]
    for c in sorted(by_cat):
        if by_cat[c] and c not in active_order:
            active_order.append(c)
    total_items = sum(len(by_cat[c]) for c in active_order)
    return {
        "day": day.isoformat(),
        "prev": prev.isoformat(),
        "total_items": total_items,
        "active_categories": len(active_order),
        "order": active_order,
        "by_category": {c: by_cat[c] for c in active_order},
    }


def collect_ragu_intel(shared_dir: Path, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Synthesize ragu + multimodal embedding status, verdicts, and capabilities."""
    fleet_dir = shared_dir / "NOTES" / "01-fleet"
    night_files = sorted(fleet_dir.glob("ragu-night-*.md")) if fleet_dir.is_dir() else []
    sheet_files = sorted(fleet_dir.glob("ragu-review-sheet-*.md")) if fleet_dir.is_dir() else []
    plan_files = sorted(fleet_dir.glob("afam-punteggio-research-plan-*.md")) if fleet_dir.is_dir() else []
    arch_file = fleet_dir / "ragu-architecture-20261213.md"

    latest_night = night_files[-1] if night_files else None
    latest_sheet = sheet_files[-1] if sheet_files else None
    latest_plan = plan_files[-1] if plan_files else None

    night_txt = _read(latest_night) if latest_night else ""
    sheet_txt = _read(latest_sheet) if latest_sheet else ""
    plan_txt = _read(latest_plan) if latest_plan else ""
    arch_txt = _read(arch_file) if arch_file.is_file() else ""

    def _int_match(rx: str, text: str) -> int | None:
        m = re.search(rx, text, re.I)
        if not m:
            return None
        try:
            return int(re.sub(r"[\s,.]", "", m.group(1)))
        except ValueError:
            return None

    mirrored_files = _int_match(r"mirrored tree:[^\n]*?\((\d+)\s+files\)", night_txt)
    docs_indexed = (
        _int_match(r"documents in the index:\s*\*\*(\d+)\*\*", night_txt)
        or _int_match(r"index:\s*\*\*([\d\s]+)\s+documents", plan_txt)
    )
    pages_indexed = _int_match(r"documents\s*/\s*([\d\s]+)\s+pages\*\*", plan_txt)
    proposals_total = _int_match(r"page-1 proposals:\s*\*\*(\d+)\*\*", night_txt)
    docs_read = _int_match(r"^(\d+)\s+documents read\b", sheet_txt)

    verdicts: dict[str, int] = {"yes": 0, "partial": 0, "ambiguous": 0, "no": 0}
    by_area: dict[str, dict[str, int]] = {}
    for m in re.finditer(r"^\|\s*(yes|partial|ambiguous|no)\s*\|\s*([^|]+?)\s*\|\s*(\d+)\s*\|$", sheet_txt, re.M | re.I):
        v = m.group(1).lower()
        area = m.group(2).strip()
        cnt = int(m.group(3))
        verdicts[v] = verdicts.get(v, 0) + cnt
        by_area.setdefault(area, {})[v] = cnt

    sample_yes: list[str] = []
    in_yes = False
    for ln in sheet_txt.splitlines():
        if ln.startswith("## yes"):
            in_yes = True
            continue
        if ln.startswith("## ") and in_yes:
            break
        if in_yes and ln.startswith("|") and not ln.startswith(("| area", "|---")):
            cols = [c.strip() for c in ln.strip("|").split("|")]
            if len(cols) >= 5 and cols[1]:
                issuer = _de_md(cols[2]) or "—"
                dt = cols[3] or "—"
                title = cols[4] or cols[1]
                sample_yes.append(f"[{cols[0]}] {issuer} ({dt}) — {title}")
                if len(sample_yes) >= 6:
                    break

    local_bin = Path(str(((cfg or {}).get("ragu") or {}).get("bin") or "~/.local/bin/ragu")).expanduser()
    local_db = Path(str(((cfg or {}).get("ragu") or {}).get("ragu_home") or "~/ragu")).expanduser() / "ragu.db"

    capabilities = [
        "Embeddings multimodales Qwen3-VL-Embedding-8B-8bit-mlx (4096 dims en Mac oMLX :8001): texto y páginas escaneadas en el mismo espacio vectorial.",
        "Encuentra documentos escaneados sin capa OCR previa (por ejemplo contratos de Ferrara o diplomados) mediante búsqueda visual de página.",
        "OCR bajo demanda con chandra-ocr-2-oQ8 (tablas/celdas intactas) + deduplicación por contenido SHA-256.",
        "Ya localiza documentos reales AFAM (Graduatorie_istituto_2015_bando.pdf, Ferrara DD 1334/2020) con cita de página e imagen.",
    ]
    open_decisions = []
    in_open = False
    for ln in arch_txt.splitlines():
        if ln.startswith("## 9. Open questions"):
            in_open = True
            continue
        if in_open and ln.startswith("---"):
            break
        if in_open and re.match(r"^\d+\.\s+", ln.strip()):
            open_decisions.append(_short(_de_md(re.sub(r"^\d+\.\s+", "", ln.strip())), 140))

    return {
        "present": bool(latest_night or latest_sheet or arch_file.is_file()),
        "mirrored_files": mirrored_files or 0,
        "docs_indexed": docs_indexed or 0,
        "pages_indexed": pages_indexed or 0,
        "proposals_total": proposals_total or 0,
        "docs_read": docs_read or 0,
        "verdicts": verdicts,
        "by_area": by_area,
        "sample_yes": sample_yes,
        "capabilities": capabilities,
        "open_decisions": open_decisions,
        "local_ready": local_bin.exists() and local_db.is_file(),
        "sources": {
            "night": f"NOTES/01-fleet/{latest_night.name}" if latest_night else "",
            "review_sheet": f"NOTES/01-fleet/{latest_sheet.name}" if latest_sheet else "",
            "architecture": f"NOTES/01-fleet/{arch_file.name}" if arch_file.is_file() else "",
            "research_plan": f"NOTES/01-fleet/{latest_plan.name}" if latest_plan else "",
        },
    }


def collect_project_states(shared_dir: Path, db: Any, cfg: dict[str, Any], mstatus: dict[str, Any]) -> dict[str, Any]:
    """Build live, firewall-clean project health cards for BTEB, Aperto, and AFAM."""
    open_tasks = db.list_tasks(status="open") if db is not None else []
    waiting_tasks = db.list_waiting_tasks() if db is not None else []
    agency_items = db.list_items(desk="agency", limit=300) if db is not None else []
    acad_items = db.list_items(desk="academic", limit=150) if db is not None else []
    mail_items = db.list_items(desk="mail", limit=200) if db is not None else []
    today_iso = date.today().isoformat()

    def _task_row(t: dict[str, Any]) -> dict[str, Any]:
        due = str(t.get("due_date") or "")
        return {
            "id": t["id"],
            "title": str(t.get("title") or ""),
            "project": str(t.get("project") or ""),
            "due_date": due,
            "status": str(t.get("status") or "open"),
            "waiting_on": str(t.get("waiting_on") or ""),
            "overdue": bool(due and due <= today_iso),
        }

    # BTEB (strict firewall: never include Aperto rows)
    bteb_tasks = [_task_row(t) for t in open_tasks if projmod.normalize_name(t.get("project")) == "bteb"]
    bteb_waiting = [_task_row(t) for t in waiting_tasks if projmod.normalize_name(t.get("project")) == "bteb"]
    bteb_shared = read_bteb_shared_todos(str(shared_dir))
    bteb_shared_counts: dict[str, int] = {}
    for s in bteb_shared:
        bteb_shared_counts[s["owner"]] = bteb_shared_counts.get(s["owner"], 0) + 1
    bteb_radar = [it for it in agency_items if projmod.classify(cfg, it) in ("bteb", projmod.BOTH)]
    bteb_mail_rows = [
        it for it in mail_items
        if str(it.get("source") or "") == "bteb" or projmod.normalize_name(it.get("location")) == "bteb"
    ]

    # Aperto (strict firewall: never include BTEB rows)
    aperto_tasks = [_task_row(t) for t in open_tasks if projmod.normalize_name(t.get("project")) == "aperto"]
    aperto_waiting = [_task_row(t) for t in waiting_tasks if projmod.normalize_name(t.get("project")) == "aperto"]
    aperto_radar = [it for it in agency_items if projmod.classify(cfg, it) in ("aperto", projmod.BOTH)]
    aperto_mail_rows = [
        it for it in mail_items
        if str(it.get("source") or "") != "bteb" and projmod.normalize_name(it.get("location")) == "aperto"
    ]

    # AFAM
    afam_tasks = [_task_row(t) for t in open_tasks if str(t.get("project") or "").strip().lower() == "afam"]
    liuto_md = _read(shared_dir / "HOMEOFFICE" / "office" / "AFAM-LIUTO.md")
    liuto_verdict = ""
    for ln in liuto_md.splitlines():
        if "veredicto" in ln.lower() or "puntuación" in ln.lower():
            liuto_verdict = _short(_de_md(ln.lstrip("- ").strip()), 160)
            break

    return {
        "bteb": {
            "open_tasks": bteb_tasks,
            "overdue_count": sum(1 for t in bteb_tasks if t["overdue"]),
            "waiting_tasks": bteb_waiting,
            "shared_todos": bteb_shared,
            "shared_counts": bteb_shared_counts,
            "radar_count": len(bteb_radar),
            "mail_count": len(bteb_mail_rows),
            "mailbox": mstatus.get("bteb") or {},
        },
        "aperto": {
            "open_tasks": aperto_tasks,
            "overdue_count": sum(1 for t in aperto_tasks if t["overdue"]),
            "waiting_tasks": aperto_waiting,
            "radar_count": len(aperto_radar),
            "mail_count": len(aperto_mail_rows),
        },
        "afam": {
            "open_tasks": afam_tasks,
            "radar_count": len(acad_items),
            "verdict": liuto_verdict,
        },
    }


def build_overview(cfg: dict[str, Any], db: Any = None, *, day: date | None = None) -> dict[str, Any]:
    """Assemble the complete office overview payload for API, TUI, and Newsletter."""
    day = day or date.today()
    shared_dir = Path(str(cfg.get("brain_shared_dir") or Path(cfg.get("output_dir") or ".").parent)).expanduser()
    mstatus = mailmod.mail_status(cfg, db)
    recent = analyze_recent_work(shared_dir, db, day)
    ragu = collect_ragu_intel(shared_dir, cfg)
    projects = collect_project_states(shared_dir, db, cfg, mstatus)
    contacts = load_contacts_summary(cfg)

    try:
        today_page = todaymod.load(shared_dir, day.isoformat())
    except Exception:
        today_page = {"day": day.isoformat(), "path": "", "items": [], "decisions": [], "waiting": [], "open": 0}

    return {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "day": day.isoformat(),
        "mail_status": mstatus,
        "today": {
            "day": today_page.get("day"),
            "open": int(today_page.get("open") or 0),
            "decisions": list(today_page.get("decisions") or []),
            "waiting": list(today_page.get("waiting") or []),
        },
        "yesterday_by_project": recent,
        "ragu": ragu,
        "projects": projects,
        "contacts": contacts or {},
    }
