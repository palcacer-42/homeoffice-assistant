"""`ho project` — la pared de fuego, también desde la línea de órdenes.

Tres pasos, siempre en el mismo orden:

1. ``ho project pending``  — qué filas de la bandeja de agencia no tienen proyecto.
2. ``ho project propose``  — el agente (o una persona) propone BTEB/Aperto/ambos/sector
   **sin aplicarlo**; queda en el libro de aprendizaje con su razón y evidencia.
3. ``ho project approve``  — la persona acepta la propuesta y se escribe la marca.

``ho project set`` existe para cuando la persona no necesita proponerse nada a sí
misma (equivale a la tecla ``c`` del cockpit).
"""

from __future__ import annotations

import json
import os
import sqlite3
from typing import Any

from . import learn as learnmod
from . import projects as projmod
from .db import Database

VALID = projmod.PROJECT_KEYS + (projmod.BOTH, projmod.NONE_OF)


def _learning_conn(cfg: dict[str, Any], db: Database) -> sqlite3.Connection:
    from . import office_db as odb

    path = (cfg.get("office") or {}).get("db_path") or str(db.office_db_path)
    return odb.connect(path)


def _current(db: Database, cfg: dict[str, Any], item_id: int) -> tuple[dict[str, Any], str]:
    row = db.get_item(item_id)
    if row is None:
        raise LookupError(f"ítem no encontrado: {item_id}")
    return row, projmod.classify(cfg, row)


def _pending_rows(cfg: dict[str, Any], db: Database) -> list[dict[str, Any]]:
    rows = db.list_items(desk="agency", include_dismissed=False, limit=400)
    return [r for r in rows if projmod.classify(cfg, r) == projmod.UNCLASSIFIED]


def cmd_project(cfg: dict[str, Any], args: Any) -> int:
    db = Database(cfg["db_path"])
    try:
        action = getattr(args, "project_cmd", "") or "pending"

        if action == "pending":
            rows = _pending_rows(cfg, db)
            proposals = _pending_proposals(cfg, db)
            if args.json:
                print(json.dumps(
                    {
                        "pending": [
                            {
                                "id": r["id"],
                                "title": r["title"],
                                "source": r["source"],
                                "url": r["url"],
                                "state": r["user_state"],
                                "summary": (r.get("ai_summary") or "")[:200],
                            }
                            for r in rows
                        ],
                        "proposals": proposals,
                    },
                    ensure_ascii=False,
                ))
                return 0
            if not rows:
                print("Nada pendiente: todas las filas de agencia tienen proyecto.")
            else:
                print(f"{len(rows)} fila(s) sin proyecto:\n")
                for r in rows:
                    print(f"  #{r['id']:<4d} [{r['source']}] {r['title'][:88]}")
            if proposals:
                print(f"\n{len(proposals)} propuesta(s) esperando tu aprobación:")
                for p in proposals:
                    print(f"  {p['uid']}  #{p['item_id']} → {p['project']:<7s}  {p['reason'][:60]}")
            return 0

        if action == "set":
            target = (args.project or "").strip().lower()
            if target == "auto":
                target = ""
            if target not in VALID + ("",):
                print(f"proyecto inválido: {args.project} (usa {' · '.join(VALID)} · auto)")
                return 2
            value = target
            row, _ = _current(db, cfg, int(args.item_id))
            ok = db.set_item_project(int(args.item_id), value)
            print(f"#{row['id']} → {projmod.badge(value)}" if ok else "sin cambios")
            return 0 if ok else 1

        if action == "propose":
            target = (args.project or "").strip().lower()
            if target not in VALID:
                print(f"proyecto inválido: {target} (usa {' · '.join(VALID)})")
                return 2
            row, current = _current(db, cfg, int(args.item_id))
            if current == target:
                print(f"#{row['id']} ya está en {projmod.badge(target)}")
                return 0
            conn = _learning_conn(cfg, db)
            try:
                prop = learnmod.propose(
                    conn,
                    kind="classify",
                    subject=f"#{row['id']} {row['title'][:80]}",
                    original=f"proyecto actual: {projmod.badge(current)}",
                    project=target if target in projmod.PROJECT_KEYS else "personal",
                    target_uid=str(row.get("uid") or ""),
                    confidence="hypothesis",
                    evidence=[{
                        "kind": "classification",
                        "project": target,
                        "reason": (args.reason or "")[:300],
                        "title": row["title"],
                        "source": row["source"],
                        "url": row["url"],
                    }],
                    proposed_by=args.by,
                    notes=f"item_id={row['id']} · {args.reason}",
                )
            finally:
                conn.close()
            print(f"propuesta {prop['uid']}: #{row['id']} {projmod.badge(current)} → {projmod.badge(target)}")
            print("no aplicada: se aprueba con `ho project approve " + prop["uid"] + "`")
            return 0

        if action in ("approve", "reject"):
            conn = _learning_conn(cfg, db)
            try:
                prop = learnmod.get_proposal(conn, args.ref)
                if not prop:
                    print(f"propuesta no encontrada: {args.ref}")
                    return 1
                meta = _classification_of(prop)
                if not meta:
                    print(f"{prop['uid']} no es una propuesta de clasificación")
                    return 1
                if action == "reject":
                    learnmod.review(conn, ref=args.ref, verdict="rejected", reason=args.reason or "rechazada")
                    print(f"{prop['uid']} rechazada")
                    return 0
                ok = db.set_item_project(int(meta["item_id"]), meta["project"])
                learnmod.review(
                    conn,
                    ref=args.ref,
                    verdict="edited",
                    final=f"proyecto: {projmod.badge(meta['project'])}",
                    reason=args.reason or meta.get("reason", ""),
                    reviewer=args.reviewer or os.environ.get("USER", "homeoffice"),
                )
            finally:
                conn.close()
            print(
                f"{prop['uid']} aprobada · #{meta['item_id']} → {projmod.badge(meta['project'])}"
                if ok else "no se pudo aplicar la clasificación"
            )
            return 0 if ok else 1

        print("uso: ho project [pending | set ID PROYECTO | propose ID PROYECTO | approve REF | reject REF]")
        return 2
    finally:
        db.close()


def _pending_proposals(cfg: dict[str, Any], db: Database) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    try:
        conn = _learning_conn(cfg, db)
        try:
            rows = conn.execute(
                "SELECT uid, subject, evidence_json, notes, proposed_by FROM proposals"
                " WHERE verdict = 'pending' AND kind = 'classify' ORDER BY id DESC LIMIT 50"
            ).fetchall()
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 — sin espina no hay propuestas, y eso no es un error
        return out
    for r in rows:
        meta = _classification_of(dict(r))
        if not meta:
            continue
        out.append({
            "uid": r["uid"],
            "item_id": meta["item_id"],
            "project": meta["project"],
            "reason": meta.get("reason", ""),
            "by": r["proposed_by"],
            "subject": r["subject"],
        })
    return out


def _classification_of(prop: dict[str, Any]) -> dict[str, Any] | None:
    """Extrae item_id/project/razón de una propuesta del libro."""
    try:
        evidence = json.loads(prop.get("evidence_json") or "[]")
    except (ValueError, TypeError):
        evidence = []
    for entry in evidence if isinstance(evidence, list) else []:
        if isinstance(entry, dict) and entry.get("kind") == "classification":
            item_id = _item_id_from_notes(prop.get("notes") or "") or _item_id_from_subject(
                prop.get("subject") or ""
            )
            if item_id is None:
                return None
            return {
                "item_id": item_id,
                "project": str(entry.get("project") or ""),
                "reason": str(entry.get("reason") or ""),
            }
    return None


def _item_id_from_notes(notes: str) -> int | None:
    for part in notes.replace("·", " ").split():
        if part.startswith("item_id="):
            try:
                return int(part.split("=", 1)[1])
            except ValueError:
                return None
    return None


def _item_id_from_subject(subject: str) -> int | None:
    if subject.startswith("#"):
        head = subject[1:].split(" ", 1)[0]
        if head.isdigit():
            return int(head)
    return None
