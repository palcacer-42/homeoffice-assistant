"""`ho office` — the single spine: migration, status, cross-domain inbox.

Migrations are idempotent (upsert on uid) and each one records its stats in
`migrations`, so "what came from where" is answerable later.

Sources:
  tasks   /srv/homeoffice/homeoffice.db  `office_tasks`
  leads   /srv/homeoffice/homeoffice.db  `items`
  afam    Mac ~/afam-work/titles.db (titles + evidence + flags + scores)
  crm     brain markdown — NOT parsed here: fuzzy headings, human-signed. Only
          registered as a source, so the spine never invents contacts.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import office_db as odb
from .afam import afam_cfg

# project registry — projects are data, not code
PROJECTS = [
    ("bteb", "BTEB / Management Agency", "agency",
     {"isolated_from": ["aperto"],
      "approval_required": ["send", "publish", "pay"],
      "crm_source": "PROJECTS/ManagementAgency-CRM.md"}),
    ("aperto", "Aperto Artists", "agency",
     {"isolated_from": ["bteb"],
      "approval_required": ["send", "publish", "pay"],
      "crm_source": "PROJECTS/ApertoArtists-CRM.md"}),
    ("afam", "AFAM — titles, bandi, dossiers", "academic",
     {"approval_required": ["submit_application", "pay", "sign"],
      "evidence_required_for": ["title"]}),
    ("personal", "Personal admin", "admin",
     {"approval_required": ["pay", "sign", "send"]}),
    ("homecloud", "HomeCloud / fleet", "infra", {"approval_required": ["destructive"]}),
    ("webpage", "Webpage / example.com", "infra", {}),
    ("gaming", "Gaming rig", "infra", {}),
    ("newsletter", "Pedroalcacer Newsletter", "editorial",
     {"isolated_from": ["bteb", "aperto"],
      "approval_required": ["send", "publish", "contact", "pay"],
      "pii": "contacts-vault-local-only",
      "cadence": "quincenal",
      "workspace": "PROJECTS/PedroalcacerNewsletter/",
      "brain_doc": "PROJECTS/PedroalcacerNewsletter.md"}),
]

# the mapping lives in spine.py: the mirror and the migration must agree
from .spine import TASK_PROJECT, mirror_errors  # noqa: E402


def _p(conf: dict[str, Any], key: str, default: str) -> str:
    return str((conf.get("office") or {}).get(key) or os.environ.get(default, ""))


def _safe_url_title(title: str) -> str:
    return (title or "").strip() or "(sin título)"


def migrate_projects(conn) -> dict[str, Any]:
    for key, name, domain, policy in PROJECTS:
        odb.upsert_project(conn, key, name, domain, policy)
    return {"projects": len(PROJECTS), "keys": [p[0] for p in PROJECTS]}


def migrate_tasks(conn, homeoffice_db: str) -> dict[str, Any]:
    src = sqlite3.connect(homeoffice_db)
    src.row_factory = sqlite3.Row
    rows = list(src.execute("SELECT * FROM office_tasks"))
    done = open_ = 0
    for r in rows:
        proj = TASK_PROJECT.get((r["project"] or "general").strip().lower(), "personal")
        status = (r["status"] or "open").lower()
        if status in ("done", "completed", "closed"):
            done += 1
        else:
            open_ += 1
        odb.upsert_entity(
            conn, uid=f"task:{r['id']}", project=proj, kind="task",
            title=_safe_url_title(r["title"]), status=status,
            due_date=r["due_date"] or "", priority=r["priority"] or "",
            payload={"source_project": r["project"]},
            source="homeoffice.db:office_tasks", external_id=str(r["id"]),
            notes=r["notes"] or "",
        )
    src.close()
    return {"rows": len(rows), "open": open_, "done": done}


def migrate_leads(conn, homeoffice_db: str) -> dict[str, Any]:
    src = sqlite3.connect(homeoffice_db)
    src.row_factory = sqlite3.Row
    rows = list(src.execute("SELECT * FROM items"))
    for r in rows:
        proj = "afam" if (r["desk"] or "") == "academic" else "bteb"
        state = (r["user_state"] or "new") if "user_state" in r.keys() else "new"
        score = r["ai_score"] if "ai_score" in r.keys() else None
        odb.upsert_entity(
            conn, uid=f"lead:{r['uid']}", project=proj, kind="lead",
            title=_safe_url_title(r["title"]), subtype=r["desk"] or "",
            status=state, due_date=r["deadline_at"] or "",
            score=float(score) if score is not None else None,
            payload={"url": r["url"], "institution": r["institution"],
                     "location": r["location"], "source": r["source"],
                     "published_at": r["published_at"]},
            source="homeoffice.db:items", external_id=str(r["id"]),
            notes=" ".join(x for x in [
                (r["ai_summary"] if "ai_summary" in r.keys() else "") or "",
                (r["ai_next_action"] if "ai_next_action" in r.keys() else "") or ""] if x),
        )
    src.close()
    return {"rows": len(rows)}


def migrate_afam(conn, conf: dict[str, Any]) -> dict[str, Any]:
    """Titles + evidence + flags + scores from the Mac. Reuses the TUI loader,
    which computes the evidence class on the Mac with the skill's own rule."""
    from .afam_tui import _load

    data = _load(afam_cfg(conf))
    scores = data.get("scores") or {}
    cls = {int(k): v for k, v in (data.get("source_class") or {}).items()}
    ev: dict[int, list[dict]] = {}
    for e in data["evidence"]:
        ev.setdefault(e["title_id"], []).append(
            {**e, "source_class": cls.get(e["title_id"], "unknown")})
    fl_by_title: dict[int, list[dict]] = {}
    fl_by_sha: dict[str, list[dict]] = {}
    for f in data["flags"]:
        if f["title_id"] is not None:
            fl_by_title.setdefault(f["title_id"], []).append(f)
        elif f.get("sha256"):
            fl_by_sha.setdefault(str(f["sha256"]), []).append(f)

    title_fields = ("institution", "date_iso", "date_text", "year", "grade", "grade_norm",
                    "hours", "days", "contract_type", "course_level", "discipline", "role",
                    "venue", "organizer", "label", "publisher", "isbn_issn", "pages",
                    "prestige", "confidence", "dedupe_key")
    evid_rows = 0
    for t in data["titles"]:
        s = scores.get(str(t["id"])) or {}
        payload = {k: t.get(k) for k in title_fields if t.get(k) not in (None, "")}
        payload["source_class"] = cls.get(t["id"], "unknown")
        payload["breakdown"] = s.get("breakdown")
        eid = odb.upsert_entity(
            conn, uid=f"title:{t['id']}", project="afam", kind="title",
            subtype=t["subtype"], title=_safe_url_title(t["title"]), status=t["status"],
            score=s.get("points"), counted=int(s.get("counted") or 0),
            payload=payload, source="titles.db:titles", external_id=str(t["id"]),
            notes=t.get("notes") or "",
        )
        evid_rows += odb.replace_evidence(conn, eid, ev.get(t["id"], []))
        odb.replace_flags(conn, eid, fl_by_title.get(t["id"], []))

    doc_count = 0
    orphan_flag_count = 0
    docs_list = list(data.get("docs") or [])
    if not docs_list and fl_by_sha:
        docs_list = [{"sha256": sha, "path": sha[:12], "doc_type": "unknown"} for sha in fl_by_sha]
    for d in docs_list:
        sha = str(d.get("sha256") or "")
        if not sha:
            continue
        doc_title = Path(str(d.get("path") or sha[:12])).name
        doc_eid = odb.upsert_entity(
            conn, uid=f"doc:{sha}", project="afam", kind="document",
            subtype=str(d.get("doc_type") or ""), title=_safe_url_title(doc_title),
            status="active", payload=d, source="titles.db:docs", external_id=sha,
        )
        doc_count += 1
        d_flags = fl_by_sha.get(sha, [])
        if d_flags:
            orphan_flag_count += odb.replace_flags(conn, doc_eid, d_flags)

    return {"titles": len(data["titles"]), "documents": doc_count,
            "evidence": evid_rows, "flags": len(data["flags"]),
            "orphan_doc_flags": orphan_flag_count}


def cmd_migrate(cfg: dict[str, Any], which: str = "all", homeoffice_db: str = "") -> int:
    conn = odb.connect(odb.db_path(cfg))
    ho_db = homeoffice_db or _p(cfg, "homeoffice_db", "") or "/srv/homeoffice/homeoffice.db"
    stats: dict[str, Any] = {}
    try:
        if which in ("all", "projects"):
            stats["projects"] = migrate_projects(conn)
        if which in ("all", "tasks"):
            stats["tasks"] = migrate_tasks(conn, ho_db)
        if which in ("all", "leads"):
            stats["leads"] = migrate_leads(conn, ho_db)
        if which in ("all", "afam"):
            stats["afam"] = migrate_afam(conn, cfg)
    except Exception as exc:  # noqa: BLE001 - report, do not lose the run
        conn.commit()
        print(f"ho office migrate: {exc}", file=sys.stderr)
        return 1
    for name, st in stats.items():
        odb.log_migration(conn, f"migrate:{name}", st)
    conn.commit()
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    return 0


def cmd_status(cfg: dict[str, Any], as_json: bool = False) -> int:
    conn = odb.connect(odb.db_path(cfg))
    rows = [dict(r) for r in conn.execute(
        "SELECT project, kind, status, COUNT(*) n FROM entities GROUP BY project, kind, status"
        " ORDER BY project, kind, status")]
    proj = [dict(r) for r in conn.execute("SELECT key, name, domain FROM projects ORDER BY key")]
    if as_json:
        print(json.dumps({"projects": proj, "grid": rows}, indent=2, ensure_ascii=False))
        return 0
    print(f"office.db: {odb.db_path(cfg)}\n")
    if not rows:
        print("  (vacío) — ejecuta: ho office migrate")
        return 0
    print(f"  {'project':10s} {'kind':12s} {'status':16s} n")
    for r in rows:
        print(f"  {r['project']:10s} {r['kind']:12s} {r['status']:16s} {r['n']}")
    print(f"\n  proyectos registrados: {', '.join(p['key'] for p in proj)}")
    errs, last = mirror_errors()
    if errs:
        print(f"\n  ⚠ write-through: {errs} error(es) — último: {last[:110]}")
        print("    (las escrituras primarias están a salvo: ver /srv/homeoffice/mirror-errors.log)")
    else:
        print("\n  write-through: ok (sin errores registrados)")
    return 0


def cmd_inbox(cfg: dict[str, Any], limit: int = 25, as_json: bool = False) -> int:
    """One queue across every domain: open things, soonest due first."""
    conn = odb.connect(odb.db_path(cfg))
    rows = [dict(r) for r in conn.execute(
        "SELECT project, kind, id, title, status, due_date, priority, score"
        " FROM entities WHERE status NOT IN ('done','dropped','excluded','dismissed','applied')"
        " ORDER BY (due_date IS NULL), due_date, kind, project LIMIT ?", (limit,))]
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("cola vacía.")
        return 0
    print(f"{'vence':10s} {'project':9s} {'kind':8s} {'estado':16s} título")
    for r in rows:
        due = (r["due_date"] or "—")[:10]
        print(f"{due:10s} {r['project']:9s} {r['kind']:8s} {r['status'][:16]:16s} "
              f"{(r['title'] or '')[:52]}")
    return 0


def cmd_projects(cfg: dict[str, Any]) -> int:
    conn = odb.connect(odb.db_path(cfg))
    for p in conn.execute("SELECT * FROM projects ORDER BY domain, key"):
        pol = json.loads(p["policy_json"] or "{}")
        bits = []
        if pol.get("isolated_from"):
            bits.append("aislado de: " + ",".join(pol["isolated_from"]))
        if pol.get("approval_required"):
            bits.append("aprobación: " + ",".join(pol["approval_required"]))
        print(f"{p['key']:10s} {p['name']:42s} [{p['domain']}]")
        if bits:
            print(f"           {' · '.join(bits)}")
    return 0


def cmd_op(cfg: dict[str, Any], args: Any) -> int:
    """Cola `ops` del escritor único en `office.db`."""
    conn = odb.connect(odb.db_path(cfg))
    sub = getattr(args, "op_cmd", None) or "list"
    as_json = bool(getattr(args, "json", False))
    try:
        if sub == "list":
            rows = odb.list_ops(conn, status=getattr(args, "status", "") or "")
            if as_json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
            elif not rows:
                print("(sin operaciones en la cola `ops`)")
            else:
                for r in rows:
                    print(f"op#{r['id']} [{r['status']}] {r['action']} {r['target_uid']} (proj={r['project']}) -> {r.get('result') or ''}")
            return 0
        if sub == "add":
            try:
                parsed_args = json.loads(args.args_json or "{}")
            except json.JSONDecodeError as exc:
                print(f"args_json inválido: {exc}", file=sys.stderr)
                return 2
            oid = odb.enqueue_op(
                conn,
                project=args.project,
                action=args.action,
                target_uid=args.target_uid,
                args=parsed_args,
            )
            out = {"op_id": oid, "status": "pending"}
            if as_json:
                print(json.dumps(out, indent=2))
            else:
                print(f"op#{oid} encolada (pending)")
            return 0
        if sub == "apply":
            res = odb.apply_pending_ops(conn)
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"ops aplicadas: {res['applied']} · rechazadas(firewall): {res['rejected']} · errores: {res['errors']}")
            return 0 if res["errors"] == 0 else 1
    finally:
        conn.close()
    return 2
