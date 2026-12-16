"""The office spine: one database for every domain.

Seven kinds of entity, one provenance rule, projects as data.

    task         something to do            (ho task, office agent TODO)
    lead         something to evaluate      (radar items: bandi, festivals, promoters)
    title        something to declare       (AFAM titles, credits, CV rows)
    contact      a person or institution    (CRM)
    interaction  a touchpoint with contact  (email, call, meeting)
    document     a file worth keeping       (contract, certificate, programme)
    decision     a choice with a rationale  (DECISIONS.md entries)

Everything carries `project` (a row in `projects`, never code) and evidence as
`document + page + verbatim quote` — the same shape for a CRM lead and a diploma,
because both are claims that must survive an audit.

Single-writer rule: views never write here directly. Decisions go to `ops` and
one writer applies them.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS projects (
  key          TEXT PRIMARY KEY,
  name         TEXT NOT NULL,
  domain       TEXT NOT NULL,             -- agency | academic | admin | infra
  status       TEXT NOT NULL DEFAULT 'active',
  policy_json  TEXT NOT NULL DEFAULT '{}',
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
  id           INTEGER PRIMARY KEY,
  uid          TEXT NOT NULL UNIQUE,
  project      TEXT NOT NULL REFERENCES projects(key),
  kind         TEXT NOT NULL,
  subtype      TEXT,
  title        TEXT NOT NULL,
  status       TEXT NOT NULL,
  due_date     TEXT,
  priority     TEXT,
  owner        TEXT,
  approval     TEXT NOT NULL DEFAULT 'none',
  score        REAL,
  counted      INTEGER,
  payload_json TEXT NOT NULL DEFAULT '{}',
  source       TEXT,
  external_id  TEXT,
  notes        TEXT,
  created_at   TEXT NOT NULL,
  updated_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS entities_proj   ON entities(project, kind, status);
CREATE INDEX IF NOT EXISTS entities_due    ON entities(due_date);
CREATE INDEX IF NOT EXISTS entities_kind   ON entities(kind, status);

CREATE TABLE IF NOT EXISTS evidence (
  id           INTEGER PRIMARY KEY,
  entity_id    INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  sha256       TEXT,
  path         TEXT,
  page         INTEGER,
  quote        TEXT,
  source_class TEXT,                      -- documentary | self_declared | unknown
  is_primary   INTEGER NOT NULL DEFAULT 0,
  created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS evidence_entity ON evidence(entity_id);

CREATE TABLE IF NOT EXISTS flags (
  id         INTEGER PRIMARY KEY,
  entity_id  INTEGER REFERENCES entities(id) ON DELETE CASCADE,
  code       TEXT NOT NULL,
  severity   TEXT NOT NULL,
  message    TEXT NOT NULL,
  created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS flags_entity ON flags(entity_id, severity);

CREATE TABLE IF NOT EXISTS links (
  id      INTEGER PRIMARY KEY,
  from_id INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  to_id   INTEGER NOT NULL REFERENCES entities(id) ON DELETE CASCADE,
  rel     TEXT NOT NULL,
  UNIQUE(from_id, to_id, rel)
);

CREATE TABLE IF NOT EXISTS ops (
  id         INTEGER PRIMARY KEY,
  ts         TEXT NOT NULL,
  project    TEXT,
  action     TEXT NOT NULL,
  target_uid TEXT,
  args_json  TEXT NOT NULL DEFAULT '{}',
  status     TEXT NOT NULL DEFAULT 'pending',
  applied_at TEXT,
  result     TEXT
);

CREATE TABLE IF NOT EXISTS chat_messages (
  id         INTEGER PRIMARY KEY,
  ts         TEXT NOT NULL,
  thread     TEXT NOT NULL DEFAULT 'office',
  role       TEXT NOT NULL,          -- user | assistant | system
  text       TEXT NOT NULL,
  model      TEXT,
  seconds    REAL,
  ok         INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS chat_thread ON chat_messages(thread, id);

CREATE TABLE IF NOT EXISTS migrations (
  name       TEXT PRIMARY KEY,
  ran_at     TEXT NOT NULL,
  stats_json TEXT NOT NULL DEFAULT '{}'
);

-- ── learning loop (homeoffice/learn.py) ──────────────────────────────────────
-- The ledger: every proposal the office made, the human's final version, the
-- diff between them, and what happened afterwards. The diff is the training
-- signal; the outcome is the ground truth. Mirrored as kind='decision' entities.
CREATE TABLE IF NOT EXISTS proposals (
  id            INTEGER PRIMARY KEY,
  uid           TEXT NOT NULL UNIQUE,
  project       TEXT,
  kind          TEXT NOT NULL,                 -- lead | pitch | source | rule | plan | reply
  subject       TEXT,
  target_uid    TEXT,
  original      TEXT NOT NULL,
  final         TEXT DEFAULT '',
  diff_json     TEXT DEFAULT '[]',
  verdict       TEXT NOT NULL DEFAULT 'pending', -- pending | approved | edited | rejected | expired
  reasons       TEXT DEFAULT '',
  confidence    TEXT NOT NULL DEFAULT 'hypothesis', -- hypothesis | verified | corroborated
  evidence_json TEXT DEFAULT '[]',
  proposed_by   TEXT DEFAULT 'ho',
  reviewed_by   TEXT DEFAULT '',
  outcome       TEXT DEFAULT '',                -- replied | silence | declined | booked | corrected
  outcome_note  TEXT DEFAULT '',
  created_at    TEXT NOT NULL,
  decided_at    TEXT DEFAULT '',
  outcome_at    TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS proposals_verdict ON proposals(verdict, kind);
CREATE INDEX IF NOT EXISTS proposals_project ON proposals(project, created_at);

-- Distilled lessons with evidence counters (1x = note, 3x = rule, contradicted = retired).
CREATE TABLE IF NOT EXISTS rules (
  id            INTEGER PRIMARY KEY,
  uid           TEXT NOT NULL UNIQUE,
  scope         TEXT NOT NULL DEFAULT 'global',  -- global | project:<key> | contact:<email> | source:<name>
  text          TEXT NOT NULL,
  rationale     TEXT DEFAULT '',
  evidence_json TEXT DEFAULT '[]',
  counter_json  TEXT DEFAULT '[]',
  support       INTEGER NOT NULL DEFAULT 0,
  against       INTEGER NOT NULL DEFAULT 0,
  status        TEXT NOT NULL DEFAULT 'candidate', -- active | candidate | retired
  weight        REAL NOT NULL DEFAULT 0,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL,
  last_used_at  TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS rules_status ON rules(status, weight);

-- A source URL is only a candidate after it resolves; this remembers the verdict.
CREATE TABLE IF NOT EXISTS source_checks (
  url         TEXT PRIMARY KEY,
  verdict     TEXT NOT NULL,   -- ok | dns_fail | http_error | tls_error | empty
  detail      TEXT DEFAULT '',
  content_len INTEGER DEFAULT 0,
  checked_at  TEXT NOT NULL
);
"""

DEFAULT_DB = "/srv/homeoffice/office.db"


def db_path(cfg: dict[str, Any] | None = None) -> str:
    # The environment override wins over config (2026-12-15): a machine-local
    # config pointing at the Pi path must not shadow HOMEOFFICE_OFFICE_DB.
    env_db = os.environ.get("HOMEOFFICE_OFFICE_DB", "").strip()
    if env_db:
        return env_db
    if cfg and (cfg.get("office") or {}).get("db_path"):
        return str(cfg["office"]["db_path"])
    if cfg and cfg.get("db_path"):
        return str(Path(str(cfg["db_path"])).expanduser().parent / "office.db")
    return DEFAULT_DB


def connect(path: str | None = None) -> sqlite3.Connection:
    p = Path(path or db_path())
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.executescript(SCHEMA)
    return conn


def now() -> str:
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def upsert_project(conn: sqlite3.Connection, key: str, name: str, domain: str,
                   policy: dict[str, Any] | None = None) -> None:
    conn.execute(
        "INSERT INTO projects (key,name,domain,status,policy_json,created_at,updated_at)"
        " VALUES (?,?,?,'active',?,?,?)"
        " ON CONFLICT(key) DO UPDATE SET name=excluded.name, domain=excluded.domain,"
        " policy_json=excluded.policy_json, updated_at=excluded.updated_at",
        (key, name, domain, json.dumps(policy or {}, ensure_ascii=False), now(), now()),
    )


def upsert_entity(conn: sqlite3.Connection, *, uid: str, project: str, kind: str,
                  title: str, status: str, subtype: str = "", due_date: str = "",
                  priority: str = "", owner: str = "", approval: str = "none",
                  score: float | None = None, counted: int | None = None,
                  payload: dict[str, Any] | None = None, source: str = "",
                  external_id: str = "", notes: str = "") -> int:
    """Idempotent on uid: re-running a migration updates, never duplicates."""
    conn.execute(
        "INSERT INTO entities (uid,project,kind,subtype,title,status,due_date,priority,owner,"
        " approval,score,counted,payload_json,source,external_id,notes,created_at,updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
        " ON CONFLICT(uid) DO UPDATE SET project=excluded.project, kind=excluded.kind,"
        " subtype=excluded.subtype, title=excluded.title, status=excluded.status,"
        " due_date=excluded.due_date, priority=excluded.priority, owner=excluded.owner,"
        " approval=excluded.approval, score=excluded.score, counted=excluded.counted,"
        " payload_json=excluded.payload_json, notes=excluded.notes, updated_at=excluded.updated_at",
        (uid, project, kind, subtype, title, status, due_date or None, priority or None,
         owner or None, approval, score, counted,
         json.dumps(payload or {}, ensure_ascii=False, default=str),
         source, external_id or None, notes or None, now(), now()),
    )
    row = conn.execute("SELECT id FROM entities WHERE uid = ?", (uid,)).fetchone()
    return int(row["id"])


def replace_evidence(conn: sqlite3.Connection, entity_id: int,
                     rows: list[dict[str, Any]]) -> int:
    conn.execute("DELETE FROM evidence WHERE entity_id = ?", (entity_id,))
    for e in rows:
        conn.execute(
            "INSERT INTO evidence (entity_id,sha256,path,page,quote,source_class,is_primary,created_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (entity_id, e.get("sha256"), e.get("path"), e.get("page"), e.get("quote"),
             e.get("source_class"), int(e.get("is_primary") or 0), now()),
        )
    return len(rows)


def replace_flags(conn: sqlite3.Connection, entity_id: int, rows: list[dict[str, Any]]) -> int:
    conn.execute("DELETE FROM flags WHERE entity_id = ?", (entity_id,))
    for f in rows:
        conn.execute(
            "INSERT INTO flags (entity_id,code,severity,message,created_at) VALUES (?,?,?,?,?)",
            (entity_id, f.get("code"), f.get("severity", "info"), f.get("message", ""), now()),
        )
    return len(rows)


def drop_entity(conn: sqlite3.Connection, uid: str) -> None:
    conn.execute("DELETE FROM entities WHERE uid = ?", (uid,))


def log_migration(conn: sqlite3.Connection, name: str, stats: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO migrations (name,ran_at,stats_json) VALUES (?,?,?)"
        " ON CONFLICT(name) DO UPDATE SET ran_at=excluded.ran_at, stats_json=excluded.stats_json",
        (name, now(), json.dumps(stats, ensure_ascii=False, default=str)),
    )


def _isolated_projects(conn: sqlite3.Connection, proj_key: str) -> set[str]:
    row = conn.execute("SELECT policy_json FROM projects WHERE key = ?", (proj_key,)).fetchone()
    if not row:
        return set()
    try:
        pol = json.loads(row["policy_json"] or "{}")
    except json.JSONDecodeError:
        return set()
    return {str(x).lower() for x in (pol.get("isolated_from") or [])}


def enqueue_op(
    conn: sqlite3.Connection,
    *,
    project: str,
    action: str,
    target_uid: str,
    args: dict[str, Any] | None = None,
) -> int:
    """Encola una operación para el escritor único de `office.db`."""
    cur = conn.execute(
        "INSERT INTO ops (ts, project, action, target_uid, args_json, status)"
        " VALUES (?, ?, ?, ?, ?, 'pending')",
        (now(), project, action, target_uid, json.dumps(args or {}, ensure_ascii=False)),
    )
    conn.commit()
    return int(cur.lastrowid or 0)


def list_ops(conn: sqlite3.Connection, status: str = "") -> list[dict[str, Any]]:
    if status:
        rows = conn.execute("SELECT * FROM ops WHERE status = ? ORDER BY id DESC LIMIT 100", (status,)).fetchall()
    else:
        rows = conn.execute("SELECT * FROM ops ORDER BY id DESC LIMIT 100").fetchall()
    return [dict(r) for r in rows]


def apply_pending_ops(conn: sqlite3.Connection) -> dict[str, Any]:
    """Aplica las operaciones pendientes respetando el cortafuegos `isolated_from`."""
    pending = [dict(r) for r in conn.execute("SELECT * FROM ops WHERE status = 'pending' ORDER BY id ASC")]
    applied = rejected = errors = 0
    for op in pending:
        oid = int(op["id"])
        op_proj = (op.get("project") or "").strip().lower()
        target_uid = (op.get("target_uid") or "").strip()
        try:
            args = json.loads(op.get("args_json") or "{}")
        except json.JSONDecodeError:
            args = {}

        ent = conn.execute("SELECT * FROM entities WHERE uid = ?", (target_uid,)).fetchone() if target_uid else None
        if ent is None:
            conn.execute(
                "UPDATE ops SET status='error', applied_at=?, result=? WHERE id=?",
                (now(), f"entidad no encontrada: {target_uid}", oid),
            )
            errors += 1
            continue

        ent_proj = (ent["project"] or "").strip().lower()
        # Cortafuegos estricto entre proyectos aislados (p.ej. bteb <-> aperto)
        check_projs = {p for p in (op_proj, str(args.get("target_project") or "").strip().lower()) if p}
        into_uid = str(args.get("into_uid") or "").strip()
        into_ent = conn.execute("SELECT * FROM entities WHERE uid = ?", (into_uid,)).fetchone() if into_uid else None
        if into_ent is not None:
            check_projs.add((into_ent["project"] or "").strip().lower())

        blocked_by: str | None = None
        ent_iso = _isolated_projects(conn, ent_proj)
        for cp in check_projs:
            if cp != ent_proj and (cp in ent_iso or ent_proj in _isolated_projects(conn, cp)):
                blocked_by = f"firewall: {ent_proj} <-> {cp}"
                break
        if blocked_by:
            conn.execute(
                "UPDATE ops SET status='rejected', applied_at=?, result=? WHERE id=?",
                (now(), blocked_by, oid),
            )
            rejected += 1
            continue

        act = (op.get("action") or "").strip().lower()
        res_msg = "ok"
        if act == "set_status":
            new_st = str(args.get("status") or "").strip()
            if not new_st:
                conn.execute("UPDATE ops SET status='error', applied_at=?, result='falta status' WHERE id=?", (now(), oid))
                errors += 1
                continue
            conn.execute("UPDATE entities SET status=?, updated_at=? WHERE id=?", (new_st, now(), ent["id"]))
            res_msg = f"status -> {new_st}"
        elif act == "set_notes":
            conn.execute("UPDATE entities SET notes=?, updated_at=? WHERE id=?", (str(args.get("notes") or ""), now(), ent["id"]))
            res_msg = "notes actualizadas"
        elif act == "mark_verified":
            counted = int(args.get("counted") if args.get("counted") is not None else 1)
            conn.execute("UPDATE entities SET status='ok', counted=?, updated_at=? WHERE id=?", (counted, now(), ent["id"]))
            res_msg = f"verificado (counted={counted})"
        elif act == "set_project":
            target = str(args.get("target_project") or "").strip().lower()
            valid = {r["key"] for r in conn.execute("SELECT key FROM projects").fetchall()}
            if target not in valid:
                conn.execute(
                    "UPDATE ops SET status='error', applied_at=?, result=? WHERE id=?",
                    (now(), f"proyecto desconocido: {target or '—'}", oid),
                )
                errors += 1
                continue
            conn.execute(
                "UPDATE entities SET project=?, updated_at=? WHERE id=?", (target, now(), ent["id"])
            )
            res_msg = f"proyecto -> {target}"
        elif act == "merge_duplicate":
            conn.execute("UPDATE entities SET status='excluded', updated_at=? WHERE id=?", (now(), ent["id"]))
            if into_ent is not None:
                conn.execute(
                    "INSERT OR IGNORE INTO links (from_id, to_id, rel) VALUES (?, ?, 'duplicate_of')",
                    (ent["id"], into_ent["id"]),
                )
            res_msg = f"excluido como duplicado de {into_uid or '—'}"
        else:
            conn.execute("UPDATE ops SET status='error', applied_at=?, result=? WHERE id=?", (now(), f"acción desconocida: {act}", oid))
            errors += 1
            continue

        conn.execute("UPDATE ops SET status='applied', applied_at=?, result=? WHERE id=?", (now(), res_msg, oid))
        applied += 1

    conn.commit()
    return {"pending": len(pending), "applied": applied, "rejected": rejected, "errors": errors}

