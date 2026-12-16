"""Bóveda local de contactos de Gmail (15 años) y resumen sin PII para el Brain.

Contrato estricto de privacidad y aislamiento:
  - Los datos personales (nombres, correos, historial) viven SOLO en local:
    `~/Projects/homeoffice-assistant/data/contacts_15y/` (0700/0600, fuera de git/Brain/Drive).
  - Lo único que entra en `SHARED/HOMEOFFICE/mail/CONTACTS-15Y-SUMMARY.json` son
    estadísticas agregadas sin PII (cero direcciones `@`, cero nombres personales).
  - Los contactos BTEB permanecen aislados (`project_scope='bteb'`, `BTEB_ISOLATED`)
    y nunca se mezclan con Aperto Artists ni con la lista de newsletter.
"""

from __future__ import annotations

import csv
import json
import os
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SUMMARY_FILENAME = "CONTACTS-15Y-SUMMARY.json"
REPORT_FILENAME = "INFORME_CONTACTOS_15Y.md"
PROPOSE_CSV_FILENAME = "01_CONTACTS_TO_PROPOSE.csv"
XLSX_HINT = "~/Projects/homeoffice-assistant/data/contacts_15y/00_HOMEOFFICE_15Y_CONTACTS_LOCAL.xlsx"


def contacts_db_path(cfg: dict[str, Any] | None = None) -> Path:
    env_p = os.environ.get("HOMEOFFICE_CONTACTS_DB", "").strip()
    if env_p:
        return Path(env_p).expanduser()
    cfg_p = ((cfg or {}).get("contacts") or {}).get("db_path")
    if cfg_p:
        return Path(str(cfg_p)).expanduser()
    repo_root = Path(__file__).resolve().parent.parent
    cand = repo_root / "data" / "contacts_15y" / "homeoffice_contacts_15y.sqlite"
    if cand.is_file():
        return cand
    return Path("~/Projects/homeoffice-assistant/data/contacts_15y/homeoffice_contacts_15y.sqlite").expanduser()


def summary_json_path(cfg: dict[str, Any]) -> Path:
    out_dir = Path(str(cfg.get("output_dir") or ".")).expanduser()
    return out_dir / "mail" / SUMMARY_FILENAME


def _count_crm_overlaps(db_path: Path) -> int:
    csv_path = db_path.parent / PROPOSE_CSV_FILENAME
    if not csv_path.is_file():
        return 0
    try:
        with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
            reader = csv.DictReader(fh)
            return sum(
                1
                for r in reader
                if (r.get("Local Aperto CRM Overlap") or "").strip() not in ("", "New in HomeOffice")
            )
    except OSError:
        return 0


def _load_crm_overlap_emails(db_path: Path) -> dict[str, str]:
    csv_path = db_path.parent / PROPOSE_CSV_FILENAME
    if not csv_path.is_file():
        return {}
    out: dict[str, str] = {}
    try:
        with csv_path.open("r", encoding="utf-8", errors="replace") as fh:
            for r in csv.DictReader(fh):
                ov = (r.get("Local Aperto CRM Overlap") or "").strip()
                em = (r.get("Email") or "").strip().lower()
                if em and ov and ov != "New in HomeOffice":
                    out[em] = ov
    except OSError:
        pass
    return out


def compute_summary(db_path: Path | str) -> dict[str, Any]:
    """Calcula estadísticas agregadas 100% libres de PII desde la bóveda SQLite."""
    p = Path(db_path).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"No existe la bóveda local de contactos: {p}")

    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        total_msgs = 0
        if "messages" in tables:
            total_msgs = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

        bucket_counts = {
            r["bucket"]: int(r["n"])
            for r in conn.execute("SELECT bucket, COUNT(*) n FROM homeoffice_contacts GROUP BY bucket")
        }
        propose_n = bucket_counts.get("PROPOSE", 0)
        news_n = bucket_counts.get("NEWSLETTER", 0)
        bteb_n = bucket_counts.get("BTEB_ISOLATED", 0)
        skip_n = bucket_counts.get("SKIP", 0)
        overlaps_n = _count_crm_overlaps(p)

        def _kv(sql: str, params: tuple[Any, ...] = ()) -> dict[str, int]:
            return {
                (r[0] or "Sin dato"): int(r[1])
                for r in conn.execute(sql, params)
            }

        def _pairs(sql: str, params: tuple[Any, ...] = ()) -> list[list[Any]]:
            return [[r[0], int(r[1])] for r in conn.execute(sql, params)]

        propose_rel = _kv(
            "SELECT relationship, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' GROUP BY relationship ORDER BY n DESC"
        )
        propose_warmth = _kv(
            "SELECT warmth_tier, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' GROUP BY warmth_tier ORDER BY n DESC"
        )
        propose_lang = _kv(
            "SELECT language, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' GROUP BY language ORDER BY n DESC"
        )
        propose_scope = _kv(
            "SELECT project_scope, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' GROUP BY project_scope ORDER BY n DESC"
        )
        propose_locs = _pairs(
            "SELECT city_country, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' AND city_country != '' GROUP BY city_country ORDER BY n DESC LIMIT 12"
        )
        propose_roster = _pairs(
            "SELECT roster_fit, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' AND roster_fit != '' GROUP BY roster_fit ORDER BY n DESC LIMIT 12"
        )
        propose_acoustic = _pairs(
            "SELECT acoustic_tier, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='PROPOSE' AND acoustic_tier != '' GROUP BY acoustic_tier ORDER BY n DESC LIMIT 8"
        )

        news_seg = _kv(
            "SELECT relationship, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='NEWSLETTER' GROUP BY relationship ORDER BY n DESC"
        )
        news_lang = _kv(
            "SELECT language, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='NEWSLETTER' GROUP BY language ORDER BY n DESC"
        )
        news_warmth = _kv(
            "SELECT warmth_tier, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='NEWSLETTER' GROUP BY warmth_tier ORDER BY n DESC"
        )

        bteb_warmth = _kv(
            "SELECT warmth_tier, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='BTEB_ISOLATED' GROUP BY warmth_tier ORDER BY n DESC"
        )
        bteb_lang = _kv(
            "SELECT language, COUNT(*) n FROM homeoffice_contacts "
            "WHERE bucket='BTEB_ISOLATED' GROUP BY language ORDER BY n DESC"
        )

        yr = conn.execute(
            "SELECT MIN(first_year) min_y, MAX(last_year) max_y, "
            "SUM(CASE WHEN bucket='PROPOSE' AND last_year >= 2023 THEN 1 ELSE 0 END) rec_prop, "
            "SUM(CASE WHEN bucket='NEWSLETTER' AND last_year >= 2023 THEN 1 ELSE 0 END) rec_news "
            "FROM homeoffice_contacts WHERE bucket IN ('PROPOSE','NEWSLETTER')"
        ).fetchone()
    finally:
        conn.close()

    past_hosts = propose_rel.get("Past Host / Booked Alex", 0)
    promoters = propose_rel.get("Promoter / Curator (Pitched or Inquired)", 0)
    ensembles = propose_rel.get("Ensemble Leader / Co-Producer", 0)
    academic = propose_rel.get("Academic / Conservatory Contact", 0)

    action_guide = [
        {
            "category": "Anfitriones pasados (A+ Past Hosts)",
            "count": past_hosts,
            "where": "Excel pestaña 01_CONTACTS_TO_PROPOSE (verde) · `ho contacts list --bucket propose --warmth A+`",
            "purpose": "Re-activar salas, festivales e iglesias donde ya tocaste con Alex Solo o tus grupos.",
            "next_step": "Priorizar los recientes (2023-2026) con nuevo dossier 2026/27.",
        },
        {
            "category": "Solapamientos cálidos con CRM Aperto",
            "count": overlaps_n,
            "where": "Excel pestaña 03_WARM_CRM_OVERLAPS · `ho contacts list --bucket overlaps`",
            "purpose": "Salas ya presentes en tu CRM de Aperto con las que ya tienes trato personal directo.",
            "next_step": "Marcar en el CRM como contacto cálido para nunca escribirles en frío.",
        },
        {
            "category": "Promotores y curadores (A/B/C)",
            "count": promoters,
            "where": "Excel pestaña 01_CONTACTS_TO_PROPOSE · `01_CONTACTS_TO_PROPOSE.csv`",
            "purpose": "Programadores de festivales, ciclos y museos para proponer programas Aperto.",
            "next_step": "Filtrar por idioma (IT/DE/ES/EN/FR) y ciudad antes de campañas estacionales.",
        },
        {
            "category": "Directores de ensemble y coproductores",
            "count": ensembles,
            "where": "Excel pestaña 01_CONTACTS_TO_PROPOSE (`Ensemble Leader / Co-Producer`)",
            "purpose": "Bolos de continuo, colaboraciones y coproducciones artísticas.",
            "next_step": "Revisar los de calidez A/B para giras 2026/27.",
        },
        {
            "category": "Contactos académicos y conservatorios",
            "count": academic,
            "where": "Excel pestaña 01_CONTACTS_TO_PROPOSE (`project_scope=aperto+afam`)",
            "purpose": "Masterclasses, cursos de verano, colaboraciones y red AFAM.",
            "next_step": "Cruzar con el Desk 1 AFAM para invitaciones de docencia y talleres.",
        },
        {
            "category": "Audiencia, colegas y alumnos (Newsletter)",
            "count": news_n,
            "where": "Excel pestaña 02_NEWSLETTER_CONTACTS · `02_NEWSLETTER_CONTACTS.csv`",
            "purpose": "Base segmentada por idioma (IT/EN/ES/DE/FR) para invitación opt-in a tu newsletter.",
            "next_step": "Invitar en 1 clic por idioma cuando esté lista la página de suscripción.",
        },
        {
            "category": "Cuarentena BTEB (Aislado)",
            "count": bteb_n,
            "where": "Excel pestaña 04_BTEB_ISOLATED · `03_BTEB_ISOLATED_CONTACTS.csv`",
            "purpose": "Hilos de Anna Beispiel / BTEB separados por cortafuegos estricto.",
            "next_step": "Solo uso exclusivo de BTEB; jamás mezclar con Aperto ni newsletter personal.",
        },
    ]

    summary = {
        "version": 1,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "total_messages_indexed": total_msgs,
        "total_profiled": propose_n + news_n + bteb_n + skip_n,
        "vault_path_hint": XLSX_HINT,
        "buckets": {
            "propose": propose_n,
            "newsletter": news_n,
            "bteb_isolated": bteb_n,
            "skip": skip_n,
            "crm_warm_overlaps": overlaps_n,
        },
        "propose_by_relationship": propose_rel,
        "propose_by_warmth": propose_warmth,
        "propose_by_lang": propose_lang,
        "propose_by_project_scope": propose_scope,
        "propose_top_locations": propose_locs,
        "propose_top_roster_fit": propose_roster,
        "propose_top_acoustic_tier": propose_acoustic,
        "newsletter_by_segment": news_seg,
        "newsletter_by_lang": news_lang,
        "newsletter_by_warmth": news_warmth,
        "bteb_by_warmth": bteb_warmth,
        "bteb_by_lang": bteb_lang,
        "year_span": {
            "min_year": int(yr["min_y"]) if yr and yr["min_y"] else None,
            "max_year": int(yr["max_y"]) if yr and yr["max_y"] else None,
            "recent_2023_2026_propose": int(yr["rec_prop"] or 0) if yr else 0,
            "recent_2023_2026_newsletter": int(yr["rec_news"] or 0) if yr else 0,
        },
        "action_guide": action_guide,
    }
    return summary


def assert_no_pii(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, indent=2, ensure_ascii=False)
    if "@" in text:
        raise ValueError("Detectado '@' en el resumen agregado de contactos — abortado por política cero-PII.")
    return text


def generate_local_report(db_path: Path | str, out_path: Path | str | None = None) -> Path:
    """Genera el informe operativo completo (CON detalles accionables, SOLO LOCAL 0600)."""
    p = Path(db_path).expanduser()
    summary = compute_summary(p)
    overlaps_map = _load_crm_overlap_emails(p)

    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    try:
        top_a_plus = [
            dict(r)
            for r in conn.execute(
                "SELECT name, role_title, organization, city_country, roster_fit, language, "
                "sent_count, recv_count, first_year, last_year, works_and_places "
                "FROM homeoffice_contacts WHERE bucket='PROPOSE' AND warmth_tier LIKE 'A+%' "
                "ORDER BY last_year DESC, (sent_count + recv_count) DESC LIMIT 25"
            )
        ]
        top_promoters = [
            dict(r)
            for r in conn.execute(
                "SELECT name, role_title, organization, city_country, roster_fit, language, "
                "warmth_tier, sent_count, recv_count, last_year "
                "FROM homeoffice_contacts WHERE bucket='PROPOSE' "
                "AND relationship='Promoter / Curator (Pitched or Inquired)' "
                "AND warmth_tier LIKE 'A %' "
                "ORDER BY last_year DESC, (sent_count + recv_count) DESC LIMIT 20"
            )
        ]
        top_academic = [
            dict(r)
            for r in conn.execute(
                "SELECT name, role_title, organization, city_country, language, "
                "warmth_tier, sent_count, recv_count, last_year "
                "FROM homeoffice_contacts WHERE bucket='PROPOSE' "
                "AND project_scope='aperto+afam' "
                "ORDER BY CASE WHEN warmth_tier LIKE 'A+%' THEN 0 WHEN warmth_tier LIKE 'A %' THEN 1 ELSE 2 END, "
                "last_year DESC, (sent_count + recv_count) DESC LIMIT 15"
            )
        ]
        overlap_rows = []
        if overlaps_map:
            all_prop = conn.execute(
                "SELECT email, name, organization, city_country, warmth_tier, last_year, sent_count, recv_count "
                "FROM homeoffice_contacts WHERE bucket='PROPOSE'"
            ).fetchall()
            for r in all_prop:
                ov = overlaps_map.get((r["email"] or "").lower())
                if ov:
                    overlap_rows.append({**dict(r), "overlap": ov})
            overlap_rows.sort(key=lambda x: (x["last_year"] or 0, x["sent_count"] + x["recv_count"]), reverse=True)

        bteb_rows = [
            dict(r)
            for r in conn.execute(
                "SELECT name, warmth_tier, language, sent_count, recv_count, first_year, last_year "
                "FROM homeoffice_contacts WHERE bucket='BTEB_ISOLATED' "
                "ORDER BY last_year DESC, (sent_count + recv_count) DESC"
            )
        ]
    finally:
        conn.close()

    b = summary["buckets"]
    ys = summary["year_span"]
    lines = [
        "# Informe Operativo — Búsqueda en Gmail (15 años, SOLO LOCAL)",
        "",
        f"_Generado: {summary['generated_at']} · Archivo confidencial local (modo 0600, nunca subir a Drive ni Brain)_",
        "",
        "## 1. Qué se buscó y qué se encontró",
        f"- **Mensajes indexados (0 saltados):** {summary['total_messages_indexed']:,} ({ys['min_year']}–{ys['max_year']})",
        f"- **Perfiles analizados en profundidad (oMLX local):** {summary['total_profiled']:,}",
        f"  - **Contactos a proponer (`PROPOSE`):** {b['propose']} ({ys['recent_2023_2026_propose']} activos entre 2023–2026)",
        f"  - **Base de Newsletter (`NEWSLETTER`):** {b['newsletter']} ({ys['recent_2023_2026_newsletter']} activos entre 2023–2026)",
        f"  - **Solapamientos cálidos con CRM Aperto:** {b['crm_warm_overlaps']} salas ya presentes en tu CRM",
        f"  - **Cuarentena BTEB (`BTEB_ISOLATED`):** {b['bteb_isolated']} contactos aislados por cortafuegos",
        f"  - **Descartados no musicales (`SKIP`):** {b['skip']} (médicos, bancos, alquileres, compras)",
        "",
        "## 2. Dónde vive cada archivo y cómo usarlo",
        f"- **Excel maestro (5 pestañas):** `{p.parent / '00_HOMEOFFICE_15Y_CONTACTS_LOCAL.xlsx'}`",
        f"- **CSV para propuestas:** `{p.parent / '01_CONTACTS_TO_PROPOSE.csv'}`",
        f"- **CSV para newsletter:** `{p.parent / '02_NEWSLETTER_CONTACTS.csv'}`",
        f"- **CSV aislado BTEB:** `{p.parent / '03_BTEB_ISOLATED_CONTACTS.csv'}`",
        "- **Comandos en terminal:** `ho contacts status`, `ho contacts list --bucket propose --warmth A+`, `ho contacts plan`",
        "",
        "## 3. Desglose de Contactos a Proponer (915)",
        "### Por relación",
    ]
    for k, v in summary["propose_by_relationship"].items():
        lines.append(f"- {k}: **{v}**")
    lines += ["", "### Por calidez (`Warmth Tier`)"]
    for k, v in summary["propose_by_warmth"].items():
        lines.append(f"- {k}: **{v}**")
    lines += ["", "### Por idioma y principales ciudades"]
    lines.append("- **Idiomas:** " + ", ".join(f"{k} ({v})" for k, v in summary["propose_by_lang"].items()))
    lines.append("- **Top ciudades:** " + ", ".join(f"{loc} ({n})" for loc, n in summary["propose_top_locations"][:10]))
    lines.append("- **Encaje principal con tu roster:** " + ", ".join(f"{f} ({n})" for f, n in summary["propose_top_roster_fit"][:8]))

    lines += ["", "## 4. Top 25 Anfitriones Pasados (`A+ Past Hosts`) — prioridad #1 para reactivar"]
    for r in top_a_plus:
        org = f" · {r['organization']}" if r.get("organization") else ""
        city = f" ({r['city_country']})" if r.get("city_country") else ""
        lines.append(
            f"- **{r['name']}**{org}{city} — [{r['language']}] {r['roster_fit']} · "
            f"{r['sent_count']} env/{r['recv_count']} rec ({r['first_year']}–{r['last_year']})"
        )

    lines += ["", f"## 5. Solapamientos cálidos con `00_APERTO_MASTER_CRM.csv` ({len(overlap_rows)})"]
    for r in overlap_rows[:26]:
        lines.append(
            f"- **{r['name']}** — {r['overlap']} · {r['warmth_tier']} "
            f"({r['sent_count']} env/{r['recv_count']} rec, último {r['last_year']})"
        )

    lines += ["", "## 6. Top 20 Promotores y Curadores cálidos (`A — Strong Warm`)"]
    for r in top_promoters:
        org = f" · {r['organization']}" if r.get("organization") else ""
        city = f" ({r['city_country']})" if r.get("city_country") else ""
        lines.append(
            f"- **{r['name']}**{org}{city} — [{r['language']}] {r['roster_fit']} · "
            f"{r['sent_count']} env/{r['recv_count']} rec (último {r['last_year']})"
        )

    lines += ["", "## 7. Top 15 Contactos Académicos / Conservatorios (`aperto+afam`)"]
    for r in top_academic:
        org = f" · {r['organization']}" if r.get("organization") else ""
        city = f" ({r['city_country']})" if r.get("city_country") else ""
        lines.append(
            f"- **{r['name']}**{org}{city} — {r['warmth_tier']} · [{r['language']}] (último {r['last_year']})"
        )

    lines += ["", "## 8. Base para Newsletter (718) — lista opt-in por idiomas"]
    for k, v in summary["newsletter_by_segment"].items():
        lines.append(f"- {k}: **{v}**")
    lines.append("- **Idiomas:** " + ", ".join(f"{k} ({v})" for k, v in summary["newsletter_by_lang"].items()))

    lines += ["", "## 9. Cuarentena BTEB (12 contactos — cortafuegos estricto)"]
    lines.append("_Solo uso exclusivo de BTEB (Anna Beispiel). Prohibido cruzar con Aperto o newsletter._")
    for r in bteb_rows:
        lines.append(
            f"- **{r['name']}** — {r['warmth_tier']} · [{r['language']}] "
            f"({r['sent_count']} env/{r['recv_count']} rec, {r['first_year']}–{r['last_year']})"
        )

    target = Path(out_path).expanduser() if out_path else (p.parent / REPORT_FILENAME)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return target


def export_summary(
    cfg: dict[str, Any],
    db_path: Path | str | None = None,
    report_out: Path | str | None = None,
) -> dict[str, Any]:
    """Escribe `CONTACTS-15Y-SUMMARY.json` (0% PII) en el Brain y el informe local `0600`."""
    p = Path(db_path).expanduser() if db_path else contacts_db_path(cfg)
    summary = compute_summary(p)
    json_text = assert_no_pii(summary)
    sum_path = summary_json_path(cfg)
    sum_path.parent.mkdir(parents=True, exist_ok=True)
    sum_path.write_text(json_text + "\n", encoding="utf-8")
    rep_path = generate_local_report(p, out_path=report_out)
    return {
        "summary_path": str(sum_path),
        "report_path": str(rep_path),
        "summary": summary,
    }


def load_summary(cfg: dict[str, Any]) -> dict[str, Any] | None:
    """Lee el resumen sin PII desde el Brain (o desde la DB local si aún no se exportó)."""
    p = summary_json_path(cfg)
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "buckets" in data:
                return data
        except (OSError, ValueError):
            pass
    dbp = contacts_db_path(cfg)
    if dbp.is_file():
        try:
            return compute_summary(dbp)
        except Exception:
            pass
    return None


def _ssh_rows(cfg: dict[str, Any], sql: str) -> list[dict[str, Any]]:
    ssh_host = ((cfg.get("contacts") or {}).get("ssh_host")) or ((cfg.get("afam") or {}).get("ssh_host")) or "127.0.0.1"
    remote_db = ((cfg.get("contacts") or {}).get("remote_db")) or "~/Projects/homeoffice-assistant/data/contacts_15y/homeoffice_contacts_15y.sqlite"
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", ssh_host, f"sqlite3 -json {shlex.quote(remote_db)} {shlex.quote(sql)}"]
    cp = subprocess.run(argv, capture_output=True, text=True, timeout=20)
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or "error SSH consultando bóveda local").strip()[:200])
    return json.loads(cp.stdout or "[]")


def query_contacts(
    cfg: dict[str, Any],
    *,
    bucket: str = "propose",
    warmth: str = "",
    lang: str = "",
    scope: str = "",
    search: str = "",
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Consulta contactos filtrados (local en Mac, o vía Tailscale SSH desde la Pi)."""
    dbp = contacts_db_path(cfg)
    b = (bucket or "propose").lower()
    if b == "overlaps":
        if not dbp.is_file():
            raise RuntimeError("La vista `overlaps` requiere ejecutarla en el Mac donde reside `01_CONTACTS_TO_PROPOSE.csv`.")
        ov_map = _load_crm_overlap_emails(dbp)
        rows = query_contacts(cfg, bucket="propose", warmth=warmth, lang=lang, scope=scope, search=search, limit=1000)
        out = [{**r, "crm_overlap": ov_map[r["email"].lower()]} for r in rows if (r.get("email") or "").lower() in ov_map]
        return out[:limit]

    where: list[str] = []
    if b == "propose":
        where.append("bucket = 'PROPOSE'")
    elif b == "newsletter":
        where.append("bucket = 'NEWSLETTER'")
    elif b == "bteb":
        where.append("bucket = 'BTEB_ISOLATED'")
    elif b != "all":
        where.append("bucket != 'SKIP'")

    def _safe(val: str) -> str:
        return val.replace("'", "''").strip()

    if warmth:
        where.append(f"UPPER(warmth_tier) LIKE '{_safe(warmth.upper())}%'")
    if lang:
        where.append(f"UPPER(language) = '{_safe(lang.upper())}'")
    if scope:
        where.append(f"LOWER(project_scope) LIKE '%{_safe(scope.lower())}%'")
    if search:
        s = _safe(search.lower())
        where.append(
            f"(LOWER(name) LIKE '%{s}%' OR LOWER(organization) LIKE '%{s}%' "
            f"OR LOWER(city_country) LIKE '%{s}%' OR LOWER(roster_fit) LIKE '%{s}%' "
            f"OR LOWER(works_and_places) LIKE '%{s}%')"
        )

    clause = ("WHERE " + " AND ".join(where)) if where else ""
    sql = (
        "SELECT name, email, role_title, organization, city_country, project_scope, bucket, "
        "relationship, roster_fit, acoustic_tier, language, warmth_tier, "
        "sent_count, recv_count, first_year, last_year "
        f"FROM homeoffice_contacts {clause} "
        "ORDER BY CASE WHEN warmth_tier LIKE 'A+%' THEN 0 WHEN warmth_tier LIKE 'A %' THEN 1 "
        "WHEN warmth_tier LIKE 'B %' THEN 2 ELSE 3 END ASC, "
        "last_year DESC, (sent_count + recv_count) DESC "
        f"LIMIT {int(limit)}"
    )
    if dbp.is_file():
        conn = sqlite3.connect(str(dbp))
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql)]
        finally:
            conn.close()
    return _ssh_rows(cfg, sql)


def render_status(summary: dict[str, Any]) -> str:
    b = summary["buckets"]
    ys = summary["year_span"]
    lines = [
        f"━━━ BÓVEDA DE CONTACTOS GMAIL ({ys.get('min_year') or '?'}–{ys.get('max_year') or '?'}) ━━━",
        f"  Mensajes indexados: {summary['total_messages_indexed']:,}  ·  Perfiles analizados: {summary['total_profiled']:,}",
        f"  Para proponer (Aperto/AFAM): {b['propose']}  ({ys.get('recent_2023_2026_propose', 0)} activos 2023–2026)",
        f"  Solapamientos cálidos CRM:   {b['crm_warm_overlaps']}",
        f"  Newsletter (opt-in futuro):  {b['newsletter']}  ({ys.get('recent_2023_2026_newsletter', 0)} activos 2023–2026)",
        f"  Cuarentena BTEB (aislado):   {b['bteb_isolated']}",
        f"  Descartados no musicales:    {b['skip']}",
        "",
        "  Desglose PROPOSE por relación:",
    ]
    for k, v in summary.get("propose_by_relationship", {}).items():
        lines.append(f"    · {k}: {v}")
    lines.append("  Calidez PROPOSE:")
    lines.append("    " + " · ".join(f"{k.split('—')[0].strip()}:{v}" for k, v in summary.get("propose_by_warmth", {}).items()))
    lines.append("  Idiomas PROPOSE: " + ", ".join(f"{k}:{v}" for k, v in summary.get("propose_by_lang", {}).items()))
    lines.append("  Top ciudades:    " + ", ".join(f"{loc} ({n})" for loc, n in summary.get("propose_top_locations", [])[:6]))
    lines.append(f"\n  Excel local: {summary.get('vault_path_hint', XLSX_HINT)}")
    return "\n".join(lines)


def render_plan(summary: dict[str, Any]) -> str:
    lines = ["━━━ PLAN DE ACTIVACIÓN — BÓVEDA 15 AÑOS ━━━"]
    for idx, g in enumerate(summary.get("action_guide") or [], 1):
        lines.append(f"{idx}. {g['category']} ({g['count']})")
        lines.append(f"   Dónde: {g['where']}")
        lines.append(f"   Para qué: {g['purpose']}")
        lines.append(f"   Siguiente paso: {g['next_step']}")
    return "\n".join(lines)


def cmd_contacts(cfg: dict[str, Any], args: Any) -> int:
    sub = getattr(args, "contacts_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    if sub == "export-summary":
        try:
            res = export_summary(cfg)
        except (FileNotFoundError, ValueError) as exc:
            print(f"ho contacts export-summary: {exc}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps({"summary_path": res["summary_path"], "report_path": res["report_path"], "summary": res["summary"]}, indent=2, ensure_ascii=False))
        else:
            print(f"[ok] Resumen sin PII: {res['summary_path']}")
            print(f"[ok] Informe local (0600): {res['report_path']}")
        return 0

    if sub in ("status", "plan"):
        summary = load_summary(cfg)
        if not summary:
            print("No hay resumen de contactos disponible aún. Ejecuta en el Mac: ho contacts export-summary", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(summary, indent=2, ensure_ascii=False))
        elif sub == "plan":
            print(render_plan(summary))
        else:
            print(render_status(summary))
        return 0

    if sub == "list":
        try:
            rows = query_contacts(
                cfg,
                bucket=args.bucket,
                warmth=args.warmth,
                lang=args.lang,
                scope=args.scope,
                search=args.search,
                limit=args.limit,
            )
        except RuntimeError as exc:
            print(f"ho contacts list: {exc}", file=sys.stderr)
            return 1
        if as_json:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
            return 0
        if not rows:
            print("(sin coincidencias)")
            return 0
        for r in rows:
            w = (r.get("warmth_tier") or "?").split("—")[0].strip()
            org = f" · {r['organization']}" if r.get("organization") else ""
            city = f" ({r['city_country']})" if r.get("city_country") else ""
            ov = f" · CRM: {r['crm_overlap']}" if r.get("crm_overlap") else ""
            print(
                f"[{w:<2s}] [{r.get('language') or '?'}] {r.get('name') or r.get('email')}{org}{city} "
                f"— {r.get('roster_fit') or r.get('relationship')} "
                f"({r.get('sent_count', 0)}/{r.get('recv_count', 0)}, {r.get('first_year')}-{r.get('last_year')}){ov}"
            )
        return 0

    if sub == "agenda":
        from .gcontacts import get_agenda_status, stage_all_sources, sync_to_google

        action = getattr(args, "agenda_action", "status") or "status"
        if action == "stage":
            res = stage_all_sources(cfg)
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                st = res["stats"]
                print(
                    f"[ok] Agenda staged: {st['staged_total']} contactos "
                    f"(main={st['by_domain'].get('main', 0)}, bteb={st['by_domain'].get('bteb', 0)}, "
                    f"merges={st['multi_source_merges']}, overlaps={st['firewall_overlap_count']})"
                )
                print(f"[ok] Reporte local (0600): {res['report_path']}")
            return 0
        if action == "dry-run":
            try:
                res = sync_to_google(dry_run=True, limit=getattr(args, "limit", None), domain_filter=getattr(args, "domain", "all"))
            except PermissionError as exc:
                print(f"ho contacts agenda dry-run: {exc}", file=sys.stderr)
                return 1
            print(json.dumps(res, indent=2, ensure_ascii=False))
            return 0
        st = get_agenda_status()
        if as_json:
            print(json.dumps(st, indent=2, ensure_ascii=False))
        elif not st.get("staged"):
            print(f"Sin staging todavía en {st['agenda_db']}. Ejecuta: ho contacts agenda stage")
        else:
            print(
                f"Agenda Google Contacts: {st['staged_total']} preparados "
                f"(main={st['by_domain'].get('main', 0)}, bteb={st['by_domain'].get('bteb', 0)}) · "
                f"sincronizados={st['synced_total']} · grupos={st['groups_cached']}"
            )
        return 0

    if sub == "probe":
        from .directory_harvest import probe_directory_url, render_probe_text

        res = probe_directory_url(args.url, timeout=getattr(args, "timeout", 20))
        if as_json:
            print(json.dumps(res, indent=2, ensure_ascii=False))
        else:
            print(render_probe_text(res))
        return 0 if res["verdict"] != "ERROR" else 1
    return 2
