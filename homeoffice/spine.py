"""Write-through from `homeoffice.db` into the office spine (`office.db`).

Why here and not in the CLI: every action in this app funnels through
`homeoffice/db.py` — `ho task add/done/edit`, the TUI keys (`n`, `e`, `x`, `d`),
the phone web form (`POST /api/tasks`), and the office agent's shifts. Mirroring
at this layer means the interface can do anything the CLI can, with no extra
commands to remember.

Rules:
- **Never break the primary write.** A mirror failure is logged and swallowed;
  the user's action already succeeded in `homeoffice.db`.
- **Idempotent on `uid`**, exactly like the migration, so re-running a mirror or a
  full `ho office migrate` converges instead of duplicating.
- Failures are visible: `ho office status` reports them, so a silent divergence
  cannot hide for weeks.
"""

from __future__ import annotations

import os
from typing import Any, Callable

from . import office_db as odb

# project mapping lives here so `office.py` and the mirror cannot disagree
TASK_PROJECT = {
    "bteb": "bteb",
    "afam": "afam",
    "aperto": "aperto",
    "general": "personal",
    "personal": "personal",
    "homecloud": "homecloud",
    "webpage": "webpage",
    "gaming": "gaming",
    "newsletter": "newsletter",
    "personal-newsletter": "newsletter",
    "personal-newsletter": "newsletter",
}

MIRROR_LOG = os.environ.get("HOMEOFFICE_MIRROR_LOG", "/srv/homeoffice/mirror-errors.log")


def project_key(raw: str | None) -> str:
    return TASK_PROJECT.get((raw or "general").strip().lower(), "personal")


def _record_failure(where: str, exc: BaseException, log_path: str | None = None) -> None:
    target = log_path or MIRROR_LOG
    try:
        with open(target, "a", encoding="utf-8") as fh:
            fh.write(f"{odb.now()}\t{where}\t{exc!r}\n")
    except OSError:
        pass


def guarded(fn: Callable[..., Any]) -> Callable[..., Any]:
    def wrapper(*args: Any, **kwargs: Any) -> bool:
        try:
            return bool(fn(*args, **kwargs))
        except Exception as exc:  # noqa: BLE001 - mirrors must never break action
            _record_failure(fn.__name__, exc, kwargs.get("mirror_log_path"))
            return False
    wrapper.__name__ = fn.__name__
    return wrapper


def _conn(office_db_path: str | None = None):
    return odb.connect(office_db_path)


def _ensure_project(conn: Any, key: str) -> None:
    """Guarantee FK target exists even on a fresh/test office.db prior to full migrate."""
    now_ts = odb.now()
    conn.execute(
        "INSERT OR IGNORE INTO projects (key, name, domain, status, policy_json, created_at, updated_at)"
        " VALUES (?, ?, 'auto', 'active', '{}', ?, ?)",
        (key, key, now_ts, now_ts),
    )


@guarded
def task_upsert(
    row: dict[str, Any],
    office_db_path: str | None = None,
    mirror_log_path: str | None = None,
) -> bool:
    """Mirror one `office_tasks` row (any status, including waiting) into the spine."""
    tid = int(row["id"])
    proj = project_key(row.get("project"))
    payload: dict[str, Any] = {"source_project": row.get("project")}
    if (row.get("waiting_on") or "").strip():
        payload["waiting_on"] = row["waiting_on"].strip()
    conn = _conn(office_db_path)
    try:
        _ensure_project(conn, proj)
        odb.upsert_entity(
            conn,
            uid=f"task:{tid}",
            project=proj,
            kind="task",
            title=(row.get("title") or "").strip() or "(senza titolo)",
            status=(row.get("status") or "open").lower(),
            due_date=row.get("due_date") or "",
            priority=row.get("priority") or "",
            payload=payload,
            source="homeoffice.db:office_tasks",
            external_id=str(tid),
            notes=row.get("notes") or "",
        )
        conn.commit()
        return True
    finally:
        conn.close()


@guarded
def task_remove(
    task_id: int,
    office_db_path: str | None = None,
    mirror_log_path: str | None = None,
) -> bool:
    conn = _conn(office_db_path)
    try:
        odb.drop_entity(conn, f"task:{int(task_id)}")
        conn.commit()
        return True
    finally:
        conn.close()


@guarded
def lead_upsert(
    row: dict[str, Any],
    office_db_path: str | None = None,
    mirror_log_path: str | None = None,
) -> bool:
    """Mirror one radar `items` row; used on state changes from TUI/web."""
    uid = row.get("uid") or f"id{row.get('id')}"
    desk = row.get("desk") or ""
    proj = "afam" if desk == "academic" else "bteb"
    conn = _conn(office_db_path)
    try:
        _ensure_project(conn, proj)
        score = row.get("ai_score")
        odb.upsert_entity(
            conn,
            uid=f"lead:{uid}",
            project=proj,
            kind="lead",
            subtype=desk,
            title=(row.get("title") or "").strip() or "(senza titolo)",
            status=(row.get("user_state") or "new"),
            due_date=row.get("deadline_at") or "",
            score=float(score) if score is not None else None,
            payload={"url": row.get("url"), "institution": row.get("institution"),
                     "location": row.get("location"), "source": row.get("source")},
            source="homeoffice.db:items",
            external_id=str(row.get("id")),
            notes=row.get("ai_summary") or "",
        )
        conn.commit()
        return True
    finally:
        conn.close()


def mirror_errors(mirror_log_path: str | None = None) -> tuple[int, str]:
    """(count, last line) for `ho office status` and `ho doctor`. Absent log = healthy."""
    target = mirror_log_path or MIRROR_LOG
    try:
        with open(target, "r", encoding="utf-8") as fh:
            lines = [ln.strip() for ln in fh if ln.strip()]
    except OSError:
        return 0, ""
    return len(lines), (lines[-1] if lines else "")
