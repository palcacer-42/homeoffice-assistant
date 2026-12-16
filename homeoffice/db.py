"""SQLite persistence layer for deduplication, hybrid AI queueing, snapshots, and tasks."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import unicodedata
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any


SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    uid                 TEXT NOT NULL UNIQUE,
    desk                TEXT NOT NULL,          -- 'academic' | 'agency'
    source              TEXT NOT NULL,
    external_id         TEXT,
    url                 TEXT NOT NULL,
    title               TEXT NOT NULL,
    institution         TEXT DEFAULT '',
    location            TEXT DEFAULT '',
    published_at        TEXT DEFAULT '',
    deadline_at         TEXT DEFAULT '',
    raw_text            TEXT DEFAULT '',
    rule_priority       TEXT NOT NULL DEFAULT 'normal', -- urgent | high | normal | low
    matched_keywords    TEXT DEFAULT '[]',
    ai_status           TEXT NOT NULL DEFAULT 'pending', -- pending | done | skipped | error
    ai_attempts         INTEGER NOT NULL DEFAULT 0,
    ai_score            INTEGER,
    ai_category         TEXT DEFAULT '',
    ai_summary          TEXT DEFAULT '',
    ai_next_action      TEXT DEFAULT '',
    ai_matched_projects TEXT DEFAULT '[]',
    ai_project          TEXT DEFAULT '',           -- bteb | aperto | both | '' (decisión del triaje)
    item_project        TEXT DEFAULT '',           -- override humano del cockpit (tecla `c`)
    ai_deadline         TEXT DEFAULT '',
    ai_error            TEXT DEFAULT '',
    user_state          TEXT NOT NULL DEFAULT 'new', -- new | starred | approved | dismissed | applied
    notified_at         TEXT DEFAULT '',
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_desk_state ON items(desk, user_state);
CREATE INDEX IF NOT EXISTS idx_items_ai_queue ON items(ai_status, ai_attempts, rule_priority);
CREATE INDEX IF NOT EXISTS idx_items_deadline ON items(deadline_at);

CREATE TABLE IF NOT EXISTS page_snapshots (
    source_name     TEXT PRIMARY KEY,
    url             TEXT NOT NULL,
    content_hash    TEXT NOT NULL,
    text_len        INTEGER NOT NULL,
    last_snippet    TEXT DEFAULT '',
    checked_at      TEXT NOT NULL,
    changed_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS office_tasks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    title           TEXT NOT NULL,
    project         TEXT DEFAULT 'General',
    due_date        TEXT DEFAULT '',
    priority        TEXT NOT NULL DEFAULT 'normal', -- urgent | high | normal | low
    status          TEXT NOT NULL DEFAULT 'open',   -- open | done
    notes           TEXT DEFAULT '',
    owner           TEXT DEFAULT '',                -- quién la tiene (agente o persona), ver AGENTS.md §Protocol 4
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_notes (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id         INTEGER NOT NULL,
    author          TEXT DEFAULT '',            -- máquina (agente) o persona que anota
    body            TEXT NOT NULL,
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    command         TEXT NOT NULL,
    started_at      TEXT NOT NULL,
    finished_at     TEXT NOT NULL,
    muscle_used     TEXT DEFAULT '',
    stats_json      TEXT DEFAULT '{}'
);

-- Generic read/unread marks for any cockpit row (mail, radar, task, project,
-- recent work, brain line). `mark_key` is the canonical entity key
-- (`item:12`, `task:7`, `project:PROJECTS/ApertoArtists.md`, ...).
CREATE TABLE IF NOT EXISTS read_marks (
    mark_key    TEXT PRIMARY KEY,
    state       TEXT NOT NULL,          -- read | unread
    marked_at   TEXT NOT NULL
);

-- Editable per-row work plan ("qué hay que hacer con esta tarea"): free text,
-- one row per cockpit entity key. Unlike task_notes (append-only history),
-- this is the current working brief pi reads before acting.
CREATE TABLE IF NOT EXISTS row_plans (
    plan_key    TEXT PRIMARY KEY,
    body        TEXT NOT NULL DEFAULT '',
    updated_at  TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_uid(source: str, external_id: str | None, url: str) -> str:
    key = f"{source}::{external_id or url}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:24]


def _match_norm(text: Any) -> str:
    """Lowercase, accent-folded token text for Waiting-For ↔ mail matching."""
    raw = str(text or "").replace("ß", "ss")
    raw = unicodedata.normalize("NFKD", raw)
    raw = "".join(ch for ch in raw if not unicodedata.combining(ch))
    return re.sub(r"[^a-z0-9]+", " ", raw.lower()).strip()


def _contains_phrase(hay: str, needle: str) -> bool:
    """True only when `needle` appears as whole normalized tokens in `hay`."""
    h = hay.split()
    n = needle.split()
    if not n or len(n) > len(h):
        return False
    width = len(n)
    return any(h[i : i + width] == n for i in range(len(h) - width + 1))


class Database:
    def __init__(self, db_path: str | Path) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.office_db_path = os.environ.get("HOMEOFFICE_OFFICE_DB") or str(self.path.parent / "office.db")
        self.mirror_log_path = os.environ.get("HOMEOFFICE_MIRROR_LOG") or str(self.path.parent / "mirror-errors.log")
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        """Additive, idempotent migrations (existing DBs must keep working)."""
        cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(office_tasks)").fetchall()}
        if "dedupe_key" not in cols:
            self.conn.execute("ALTER TABLE office_tasks ADD COLUMN dedupe_key TEXT DEFAULT ''")
        if "waiting_on" not in cols:
            self.conn.execute("ALTER TABLE office_tasks ADD COLUMN waiting_on TEXT DEFAULT ''")
        if "owner" not in cols:
            self.conn.execute("ALTER TABLE office_tasks ADD COLUMN owner TEXT DEFAULT ''")
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_tasks_dedupe ON office_tasks(status, dedupe_key)"
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_task_notes_task ON task_notes(task_id, id)"
        )
        # BTEB / Aperto separados: dos columnas aditivas, nunca destructivas.
        item_cols = {r["name"] for r in self.conn.execute("PRAGMA table_info(items)").fetchall()}
        if "ai_project" not in item_cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN ai_project TEXT DEFAULT ''")
        if "item_project" not in item_cols:
            self.conn.execute("ALTER TABLE items ADD COLUMN item_project TEXT DEFAULT ''")
        self.conn.commit()

    def set_read_mark(self, mark_key: str, state: str) -> bool:
        """Persist a read/unread override for one cockpit row ('' clears it)."""
        key = str(mark_key or "").strip()[:300]
        if not key:
            return False
        val = str(state or "").strip().lower()
        if val in ("read", "unread"):
            self.conn.execute(
                "INSERT INTO read_marks (mark_key, state, marked_at) VALUES (?, ?, ?) "
                "ON CONFLICT(mark_key) DO UPDATE SET state = excluded.state, marked_at = excluded.marked_at",
                (key, val, utc_now()),
            )
        else:
            self.conn.execute("DELETE FROM read_marks WHERE mark_key = ?", (key,))
        self.conn.commit()
        return True

    def set_read_marks(self, mark_keys: list[str], state: str) -> int:
        """Batch variant used by multi-select in the cockpit."""
        n = 0
        for key in mark_keys:
            if self.set_read_mark(str(key), state):
                n += 1
        return n

    def read_marks_map(self) -> dict[str, str]:
        rows = self.conn.execute("SELECT mark_key, state FROM read_marks").fetchall()
        return {str(r["mark_key"]): str(r["state"]) for r in rows}

    def set_plan(self, plan_key: str, body: str) -> bool:
        """Store the editable work plan of one cockpit row (empty body clears)."""
        key = str(plan_key or "").strip()[:300]
        if not key:
            return False
        text = str(body or "")
        if not text.strip():
            self.conn.execute("DELETE FROM row_plans WHERE plan_key = ?", (key,))
        else:
            self.conn.execute(
                "INSERT INTO row_plans (plan_key, body, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(plan_key) DO UPDATE SET body = excluded.body, updated_at = excluded.updated_at",
                (key, text[:20000], utc_now()),
            )
        self.conn.commit()
        return True

    def get_plan(self, plan_key: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            "SELECT * FROM row_plans WHERE plan_key = ?", (str(plan_key or "").strip()[:300],)
        ).fetchone()
        return dict(row) if row else None

    def plans_map(self) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute("SELECT plan_key, body, updated_at FROM row_plans").fetchall()
        return {
            str(r["plan_key"]): {"body": str(r["body"] or ""), "updated_at": str(r["updated_at"] or "")}
            for r in rows
        }

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *args: Any) -> None:
        self.close()

    def upsert_item(self, item: dict[str, Any]) -> tuple[int, bool]:
        """Insert a collected item if unseen; return (row_id, is_new)."""
        uid = make_uid(item["source"], item.get("external_id"), item["url"])
        cur = self.conn.execute("SELECT id FROM items WHERE uid = ?", (uid,))
        existing = cur.fetchone()
        now = utc_now()
        if existing:
            # Refresh deadline if newly discovered and previously empty
            if item.get("deadline_at"):
                self.conn.execute(
                    "UPDATE items SET deadline_at = COALESCE(NULLIF(deadline_at, ''), ?), updated_at = ? WHERE id = ?",
                    (item["deadline_at"], now, existing["id"]),
                )
                self.conn.commit()
            return int(existing["id"]), False

        ai_status = item.get("ai_status")
        if not ai_status:
            # Low-priority items skip LLM triage to save tokens/cycles
            ai_status = "skipped" if item.get("rule_priority") == "low" else "pending"

        cur = self.conn.execute(
            """
            INSERT INTO items (
                uid, desk, source, external_id, url, title, institution, location,
                published_at, deadline_at, raw_text, rule_priority, matched_keywords,
                ai_status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                item["desk"],
                item["source"],
                item.get("external_id", ""),
                item["url"],
                item["title"].strip(),
                item.get("institution", "").strip(),
                item.get("location", "").strip(),
                item.get("published_at", ""),
                item.get("deadline_at", ""),
                item.get("raw_text", "")[:8000],
                item.get("rule_priority", "normal"),
                json.dumps(item.get("matched_keywords", []), ensure_ascii=False),
                ai_status,
                now,
                now,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid), True

    def check_page_snapshot(self, source_name: str, url: str, text: str) -> tuple[bool, bool]:
        """Return (is_first_seen, has_changed) and update the snapshot."""
        h = hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()
        now = utc_now()
        snippet = text[:500]
        row = self.conn.execute(
            "SELECT content_hash FROM page_snapshots WHERE source_name = ?",
            (source_name,),
        ).fetchone()
        if not row:
            self.conn.execute(
                """
                INSERT INTO page_snapshots (source_name, url, content_hash, text_len, last_snippet, checked_at, changed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (source_name, url, h, len(text), snippet, now, now),
            )
            self.conn.commit()
            return True, False

        changed = row["content_hash"] != h
        self.conn.execute(
            """
            UPDATE page_snapshots
            SET url = ?, content_hash = ?, text_len = ?, last_snippet = ?, checked_at = ?,
                changed_at = CASE WHEN ? THEN ? ELSE changed_at END
            WHERE source_name = ?
            """,
            (url, h, len(text), snippet, now, 1 if changed else 0, now, source_name),
        )
        self.conn.commit()
        return False, changed

    def fetch_pending_ai(self, limit: int = 12, max_attempts: int = 3) -> list[dict[str, Any]]:
        """Order by urgency first, then fewest attempts (prevents broken items starving queue)."""
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE ai_status IN ('pending', 'error')
              AND ai_attempts < ?
              AND user_state != 'dismissed'
            ORDER BY
              CASE rule_priority
                WHEN 'urgent' THEN 0
                WHEN 'high' THEN 1
                WHEN 'normal' THEN 2
                ELSE 3
              END ASC,
              ai_attempts ASC,
              id DESC
            LIMIT ?
            """,
            (max_attempts, limit),
        ).fetchall()
        return [dict(r) for r in rows]

    def save_ai_result(self, item_id: int, result: dict[str, Any]) -> None:
        now = utc_now()
        self.conn.execute(
            """
            UPDATE items SET
                ai_status = 'done',
                ai_attempts = ai_attempts + 1,
                ai_score = ?,
                ai_category = ?,
                ai_summary = ?,
                ai_next_action = ?,
                ai_matched_projects = ?,
                ai_project = CASE WHEN COALESCE(item_project, '') = '' THEN ? ELSE ai_project END,
                ai_deadline = ?,
                ai_error = '',
                updated_at = ?
            WHERE id = ?
            """,
            (
                int(result.get("score", 0)),
                str(result.get("category", "")),
                str(result.get("summary_short", "")),
                str(result.get("next_action", "")),
                json.dumps(result.get("matched_projects", []), ensure_ascii=False),
                str(result.get("project") or ""),
                str(result.get("deadline") or ""),
                now,
                item_id,
            ),
        )
        self.conn.commit()

    def mark_ai_error(self, item_id: int, error_msg: str) -> None:
        now = utc_now()
        self.conn.execute(
            """
            UPDATE items SET
                ai_status = 'error',
                ai_attempts = ai_attempts + 1,
                ai_error = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (error_msg[:500], now, item_id),
        )
        self.conn.commit()

    def fetch_unnotified_urgent(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT * FROM items
            WHERE notified_at = ''
              AND user_state != 'dismissed'
              AND (rule_priority = 'urgent' OR (ai_status = 'done' AND ai_score >= 80))
            ORDER BY id DESC
            LIMIT 10
            """
        ).fetchall()
        return [dict(r) for r in rows]

    def mark_notified(self, item_ids: list[int]) -> None:
        if not item_ids:
            return
        now = utc_now()
        q = ",".join("?" for _ in item_ids)
        self.conn.execute(f"UPDATE items SET notified_at = ?, updated_at = ? WHERE id IN ({q})", [now, now, *item_ids])
        self.conn.commit()

    def list_items(
        self,
        desk: str | None = None,
        include_dismissed: bool = False,
        min_score: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if desk:
            clauses.append("desk = ?")
            params.append(desk)
        if not include_dismissed:
            clauses.append("user_state != 'dismissed'")
        if min_score is not None:
            clauses.append("(ai_score >= ? OR rule_priority IN ('urgent', 'high'))")
            params.append(min_score)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = self.conn.execute(
            f"""
            SELECT * FROM items
            {where}
            ORDER BY
              CASE user_state WHEN 'starred' THEN 0 WHEN 'approved' THEN 1 ELSE 2 END ASC,
              CASE rule_priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END ASC,
              COALESCE(ai_score, -1) DESC,
              id DESC
            LIMIT ?
            """,
            [*params, limit],
        ).fetchall()
        return [dict(r) for r in rows]

    def get_item(self, item_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
        return dict(row) if row else None

    def set_item_project(self, item_id: int, project: str) -> bool:
        """Marca humana del proyecto (`c` en el cockpit): fija `item_project`."""
        if project not in ("bteb", "aperto", "both", "none", ""):
            raise ValueError(f"Invalid project: {project}")
        cur = self.conn.execute(
            "UPDATE items SET item_project = ?, updated_at = ? WHERE id = ?",
            (project, utc_now(), item_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def set_ai_project(self, item_id: int, project: str) -> bool:
        """Proyecto que decidió el triaje; nunca pisa una marca humana."""
        if project not in ("bteb", "aperto", "both", "none", ""):
            return False
        cur = self.conn.execute(
            "UPDATE items SET ai_project = ?, updated_at = ? "
            "WHERE id = ? AND COALESCE(item_project, '') = ''",
            (project, utc_now(), item_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def set_task_owner(self, task_id: int, owner: str) -> bool:
        """Quién tiene la tarea (agente o persona). '' la devuelve al pozo común."""
        cur = self.conn.execute(
            "UPDATE office_tasks SET owner = ?, updated_at = ? WHERE id = ?",
            (owner.strip()[:60], utc_now(), task_id),
        )
        self.conn.commit()
        return cur.rowcount > 0

    def set_user_state(self, item_id: int, state: str) -> bool:
        if state not in ("new", "starred", "approved", "dismissed", "applied"):
            raise ValueError(f"Invalid state: {state}")
        cur = self.conn.execute(
            "UPDATE items SET user_state = ?, updated_at = ? WHERE id = ?",
            (state, utc_now(), item_id),
        )
        self.conn.commit()
        ok = cur.rowcount > 0
        if ok:
            self._mirror_item(item_id)
        return ok

    # --- write-through to the office spine (office.db) ---------------------
    # Every action in this app goes through this class: `ho task`, the TUI keys
    # (n/e/x/d), the phone web form and the agent shifts. Mirroring here means the
    # interface needs no extra commands, and the spine cannot silently drift.
    def _mirror_task(self, task_id: int) -> None:
        try:
            from . import spine
            row = self.conn.execute("SELECT * FROM office_tasks WHERE id = ?", (task_id,)).fetchone()
            if row:
                spine.task_upsert(
                    dict(row),
                    office_db_path=self.office_db_path,
                    mirror_log_path=self.mirror_log_path,
                )
        except Exception:  # noqa: BLE001 - spine.py logs; never break the action
            pass

    def _mirror_item(self, item_id: int) -> None:
        try:
            from . import spine
            row = self.conn.execute("SELECT * FROM items WHERE id = ?", (item_id,)).fetchone()
            if row:
                spine.lead_upsert(
                    dict(row),
                    office_db_path=self.office_db_path,
                    mirror_log_path=self.mirror_log_path,
                )
        except Exception:  # noqa: BLE001
            pass

    def add_task(
        self,
        title: str,
        project: str = "General",
        due_date: str = "",
        priority: str = "normal",
        notes: str = "",
        dedupe_key: str = "",
        owner: str = "",
    ) -> int:
        """Insert an office task; returns the row id.

        With `dedupe_key`, an existing **open** or **waiting** task carrying the same
        key is reused instead of creating a second row — this is what makes the office
        agent's daily `ho task add` idempotent without resurrecting delegated items.
        """
        key = (dedupe_key or "").strip().lower()
        if key:
            row = self.conn.execute(
                "SELECT id FROM office_tasks WHERE status IN ('open', 'waiting') AND dedupe_key = ? ORDER BY id LIMIT 1",
                (key,),
            ).fetchone()
            if row:
                self._mirror_task(int(row["id"]))
                return int(row["id"])
        now = utc_now()
        cur = self.conn.execute(
            """
            INSERT INTO office_tasks (title, project, due_date, priority, status, notes, owner, dedupe_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'open', ?, ?, ?, ?, ?)
            """,
            (title.strip(), project.strip(), due_date.strip(), priority, notes.strip(),
             owner.strip(), key, now, now),
        )
        self.conn.commit()
        tid = int(cur.lastrowid)
        self._mirror_task(tid)
        return tid

    def task_exists(self, dedupe_key: str) -> bool:
        key = (dedupe_key or "").strip().lower()
        if not key:
            return False
        row = self.conn.execute(
            "SELECT 1 FROM office_tasks WHERE status IN ('open', 'waiting') AND dedupe_key = ? LIMIT 1", (key,)
        ).fetchone()
        return row is not None

    def list_tasks(self, status: str = "open") -> list[dict[str, Any]]:
        if status == "active":
            where = "WHERE status IN ('open', 'waiting')"
            params: tuple[Any, ...] = ()
        else:
            where = "WHERE status = ?"
            params = (status,)
        rows = self.conn.execute(
            f"""
            SELECT * FROM office_tasks
            {where}
            ORDER BY
              CASE status WHEN 'open' THEN 0 WHEN 'waiting' THEN 1 ELSE 2 END ASC,
              CASE WHEN due_date = '' THEN 1 ELSE 0 END ASC,
              due_date ASC,
              CASE priority WHEN 'urgent' THEN 0 WHEN 'high' THEN 1 WHEN 'normal' THEN 2 ELSE 3 END ASC,
              id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def list_waiting_tasks(self, due_on_or_before: str | None = None) -> list[dict[str, Any]]:
        """List Waiting-For tasks, optionally limited to follow-ups due on/before YYYY-MM-DD."""
        if due_on_or_before:
            rows = self.conn.execute(
                """
                SELECT * FROM office_tasks
                WHERE status = 'waiting' AND due_date != '' AND due_date <= ?
                ORDER BY due_date ASC, id DESC
                """,
                (due_on_or_before,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                """
                SELECT * FROM office_tasks
                WHERE status = 'waiting'
                ORDER BY CASE WHEN due_date = '' THEN 1 ELSE 0 END ASC, due_date ASC, id DESC
                """
            ).fetchall()
        return [dict(r) for r in rows]

    # --- task notes (annotate a task without rewriting it) ------------------
    # `office_tasks.notes` is the task's working memory and holds a *target* (the
    # handoff path / URL the cockpit opens). Comments need the opposite property:
    # append-only, attributed, never destroying the previous line. Hence a table.
    def add_task_note(self, task_id: int, body: str, author: str = "") -> int:
        """Append one annotation to a task. Returns the note id (0 = empty body)."""
        text = " ".join(str(body or "").split()).strip()
        if not text:
            return 0
        cur = self.conn.execute(
            "INSERT INTO task_notes (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (int(task_id), str(author or "").strip()[:60], text[:4000], utc_now()),
        )
        self.conn.execute(
            "UPDATE office_tasks SET updated_at = ? WHERE id = ?", (utc_now(), int(task_id))
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def list_task_notes(self, task_id: int, limit: int = 100) -> list[dict[str, Any]]:
        """Notes of one task, oldest first (a thread read top-down)."""
        rows = self.conn.execute(
            "SELECT * FROM task_notes WHERE task_id = ? ORDER BY id ASC LIMIT ?",
            (int(task_id), int(limit)),
        ).fetchall()
        return [dict(r) for r in rows]

    def task_notes_map(self, task_ids: list[int], limit: int = 2) -> dict[int, list[dict[str, Any]]]:
        """Last `limit` notes per task, for list previews. One query, no N+1."""
        ids = [int(t) for t in task_ids]
        if not ids:
            return {}
        marks = ",".join("?" for _ in ids)
        rows = self.conn.execute(
            f"SELECT * FROM task_notes WHERE task_id IN ({marks}) ORDER BY id DESC", ids
        ).fetchall()
        out: dict[int, list[dict[str, Any]]] = {}
        for row in rows:
            bucket = out.setdefault(int(row["task_id"]), [])
            if len(bucket) < limit:
                bucket.append(dict(row))
        for bucket in out.values():
            bucket.reverse()
        return out

    def stale_open_tasks(self, days: int = 30, *, today: "date | None" = None) -> list[dict[str, Any]]:
        """Tareas abiertas cuya última anotación ya tiene más de `days` días.

        Es la propuesta semanal de limpieza: una nota vieja y la tarea todavía en
        `open`/`waiting` significa que la decisión quedó a medias. Devuelve la
        tarea con su última nota (`last_note_at`, `last_note_body`, `last_note_author`).
        """
        cutoff = ((today or date.today()) - timedelta(days=int(days))).isoformat()
        rows = self.conn.execute(
            """
            SELECT t.*, n.created_at AS last_note_at, n.body AS last_note_body,
                   n.author AS last_note_author
            FROM office_tasks t
            JOIN (SELECT task_id, MAX(id) AS max_id FROM task_notes GROUP BY task_id) m
              ON m.task_id = t.id
            JOIN task_notes n ON n.id = m.max_id
            WHERE t.status IN ('open', 'waiting')
              AND substr(n.created_at, 1, 10) <= ?
            ORDER BY n.created_at ASC
            """,
            (cutoff,),
        ).fetchall()
        return [dict(r) for r in rows]

    def recent_task_notes(self, limit: int = 20) -> list[dict[str, Any]]:
        """Newest notes across every task, with the task title (agent + CLI view)."""
        rows = self.conn.execute(
            """
            SELECT n.*, t.title AS task_title, t.project AS task_project, t.status AS task_status
            FROM task_notes n LEFT JOIN office_tasks t ON t.id = n.task_id
            ORDER BY n.id DESC LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        return [dict(r) for r in rows]

    def update_task(self, task_id: int, **fields: str) -> bool:
        """Update whitelisted task fields; returns True when a row changed.

        `notes` is the task's working memory: the TUI, the office agent and `pi`
        all read it for the target (handoff path / URL / next step).
        """
        allowed = {"title", "project", "due_date", "priority", "notes", "waiting_on", "owner"}
        patch = {k: (v or "").strip() for k, v in fields.items() if k in allowed}
        if not patch:
            return False
        sets = ", ".join(f"{k} = ?" for k in patch)
        values = list(patch.values()) + [utc_now(), int(task_id)]
        cur = self.conn.execute(f"UPDATE office_tasks SET {sets}, updated_at = ? WHERE id = ?", values)
        self.conn.commit()
        ok = cur.rowcount > 0
        if ok:
            self._mirror_task(int(task_id))
        return ok

    def wait_task(self, task_id: int, waiting_on: str = "", until_date: str | None = None) -> bool:
        """Park a task in Waiting-For state with an optional follow-up date (`due_date`)."""
        sets = ["status = 'waiting'", "waiting_on = ?", "updated_at = ?"]
        params: list[Any] = [(waiting_on or "").strip(), utc_now()]
        if until_date is not None:
            sets.insert(2, "due_date = ?")
            params.insert(1, until_date.strip())
        params.append(int(task_id))
        cur = self.conn.execute(
            f"UPDATE office_tasks SET {', '.join(sets)} WHERE id = ? AND status != 'done'",
            params,
        )
        self.conn.commit()
        ok = cur.rowcount > 0
        if ok:
            self._mirror_task(int(task_id))
        return ok

    def complete_task(self, task_id: int) -> bool:
        cur = self.conn.execute(
            "UPDATE office_tasks SET status = 'done', updated_at = ? WHERE id = ?",
            (utc_now(), task_id),
        )
        self.conn.commit()
        ok = cur.rowcount > 0
        if ok:
            self._mirror_task(int(task_id))
        return ok

    def reopen_task(self, task_id: int) -> bool:
        """Reopen a completed or waiting task (TUI `U` or `ho task reopen`)."""
        cur = self.conn.execute(
            "UPDATE office_tasks SET status = 'open', waiting_on = '', updated_at = ? WHERE id = ? AND status IN ('done', 'waiting')",
            (utc_now(), task_id),
        )
        self.conn.commit()
        ok = cur.rowcount > 0
        if ok:
            self._mirror_task(int(task_id))
        return ok

    def reactivate_waiting_tasks_for_mail(
        self,
        *,
        sender: str = "",
        subject: str = "",
        url: str = "",
        received_at: str = "",
    ) -> list[dict[str, Any]]:
        """Reopen Waiting-For tasks whose `waiting_on` matches an incoming mail.

        Never completes a task: it moves `waiting` → `open`, clears `waiting_on`
        and appends a task note with the reply metadata so the human/agent can
        evaluate the answer. Matching is accent/case-insensitive on whole tokens
        of the sender only (so “Anna” never matches “Annabelle” and a random
        subject mention cannot reopen a task); tasks without `waiting_on` are
        never touched.
        """
        hay = _match_norm(sender)
        if not hay:
            return []
        rows = self.conn.execute(
            "SELECT * FROM office_tasks WHERE status = 'waiting' AND trim(waiting_on) != '' ORDER BY id"
        ).fetchall()
        matched: list[dict[str, Any]] = []
        marker = (url or subject or "").strip()[:90]
        now = utc_now()
        for row in rows:
            needle = _match_norm(row["waiting_on"])
            if len(needle) < 3 or not _contains_phrase(hay, needle):
                continue
            tid = int(row["id"])
            if marker:
                duplicate = self.conn.execute(
                    "SELECT 1 FROM task_notes WHERE task_id = ? AND body LIKE ? LIMIT 1",
                    (tid, f"%{marker}%"),
                ).fetchone()
                if duplicate:
                    continue
            who = str(row["waiting_on"] or "").strip()
            self.conn.execute(
                "UPDATE office_tasks SET status = 'open', waiting_on = '', updated_at = ? WHERE id = ?",
                (now, tid),
            )
            note = f"Respuesta recibida de {who}: {str(subject or '').strip() or '(sin asunto)'}"
            if received_at:
                note += f" · {str(received_at)[:10]}"
            if url:
                note += f" · {url}"
            note = note[:4000]
            self.conn.execute(
                "INSERT INTO task_notes (task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                (tid, "ho·mail", note, now),
            )
            matched.append({"id": tid, "title": row["title"], "waiting_on": who, "note": note})
        if matched:
            self.conn.commit()
            for item in matched:
                self._mirror_task(int(item["id"]))
        return matched

    def log_run(self, command: str, started_at: str, muscle_used: str, stats: dict[str, Any]) -> None:
        self.conn.execute(
            "INSERT INTO runs (command, started_at, finished_at, muscle_used, stats_json) VALUES (?, ?, ?, ?, ?)",
            (command, started_at, utc_now(), muscle_used, json.dumps(stats, ensure_ascii=False)),
        )
        self.conn.commit()

    def summary_counts(self) -> dict[str, Any]:
        total = self.conn.execute("SELECT COUNT(*) FROM items WHERE user_state != 'dismissed'").fetchone()[0]
        pending_ai = self.conn.execute(
            "SELECT COUNT(*) FROM items WHERE ai_status IN ('pending', 'error') AND ai_attempts < 3 AND user_state != 'dismissed'"
        ).fetchone()[0]
        urgent = self.conn.execute(
            "SELECT COUNT(*) FROM items WHERE user_state != 'dismissed' AND (rule_priority = 'urgent' OR COALESCE(ai_score, 0) >= 80)"
        ).fetchone()[0]
        by_desk = {
            r["desk"]: r["c"]
            for r in self.conn.execute(
                "SELECT desk, COUNT(*) AS c FROM items WHERE user_state != 'dismissed' GROUP BY desk"
            ).fetchall()
        }
        today_iso = date.today().isoformat()
        open_tasks = self.conn.execute("SELECT COUNT(*) FROM office_tasks WHERE status = 'open'").fetchone()[0]
        waiting_tasks = self.conn.execute("SELECT COUNT(*) FROM office_tasks WHERE status = 'waiting'").fetchone()[0]
        due_waiting = self.conn.execute(
            "SELECT COUNT(*) FROM office_tasks WHERE status = 'waiting' AND due_date != '' AND due_date <= ?",
            (today_iso,),
        ).fetchone()[0]
        last_run = self.conn.execute("SELECT command, finished_at, muscle_used FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return {
            "total_items": total,
            "pending_ai": pending_ai,
            "urgent_or_high_score": urgent,
            "by_desk": by_desk,
            "open_office_tasks": open_tasks,
            "waiting_office_tasks": waiting_tasks,
            "due_waiting_tasks": due_waiting,
            "last_run": dict(last_run) if last_run else None,
        }
