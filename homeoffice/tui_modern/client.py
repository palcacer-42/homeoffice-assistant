"""Pure-stdlib HTTP JSON client for the HomeOffice :4003 API + path helpers."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any


class APIError(RuntimeError):
    """Raised when the HomeOffice :4003 API returns an HTTP or transport error."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


def local_brain_shared() -> Path | None:
    """Locate the local synced Antigravity_Brain/SHARED directory on this machine."""
    env = (os.environ.get("HOMEOFFICE_BRAIN_SHARED") or "").strip()
    if env:
        p = Path(env).expanduser()
        if p.is_dir():
            return p
    candidates = [
        Path.home() / "Antigravity_Brain" / "SHARED",
        Path.home() / "Desktop" / "Antigravity_Brain" / "SHARED",
    ]
    agents = Path.home() / "AGENTS.md"
    try:
        if agents.is_symlink():
            resolved = agents.resolve()
            if resolved.parent.name == "SHARED" and resolved.parent.is_dir():
                candidates.insert(0, resolved.parent)
    except OSError:
        pass
    for cand in candidates:
        if cand.is_dir():
            return cand
    return None


def map_remote_brain_path(raw_path: str) -> tuple[str, bool]:
    """Translate a Pi Brain path to the local Brain copy when present.

    Returns ``(resolved_path, is_local)``.
    """
    text = str(raw_path or "").strip()
    if not text:
        return "", False
    p = Path(text).expanduser()
    if p.exists():
        return str(p.resolve()), True

    shared = local_brain_shared()
    if shared is not None:
        for marker in ("/SHARED/", "SHARED/"):
            if marker in text:
                rel = text.split(marker, 1)[1].lstrip("/")
                cand = shared / rel
                if cand.exists():
                    return str(cand.resolve()), True
        if not text.startswith("/"):
            cand = shared / text
            if cand.exists():
                return str(cand.resolve()), True
    return text, False


class HomeOfficeAPI:
    """Thin JSON client talking to ``homeoffice-serve`` (:4003)."""

    def __init__(self, base_url: str = "http://127.0.0.1:4003", timeout: float = 6.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(
        self,
        path: str,
        *,
        method: str = "GET",
        payload: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
        headers = {"Accept": "application/json"}
        if payload is not None:
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(body)
                msg = parsed.get("error") or parsed.get("reply") or body
            except json.JSONDecodeError:
                msg = body or str(exc)
            raise APIError(str(msg)[:240], status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise APIError(f"{type(exc).__name__}: {exc}") from exc

    def get_status(self) -> dict[str, Any]:
        return dict(self._request("/api/status"))

    def get_today(self) -> dict[str, Any]:
        return dict(self._request("/api/today"))

    def toggle_today(self, row_id: int) -> dict[str, Any]:
        return dict(self._request("/api/today/toggle", method="POST", payload={"row_id": int(row_id)}))

    def add_today_note(self, body: str, author: str = "") -> dict[str, Any]:
        return dict(self._request("/api/today/note", method="POST", payload={"body": body, "author": author}))

    def get_items(
        self,
        desk: str | None = None,
        *,
        include_dismissed: bool = False,
        limit: int = 400,
        wrapped: bool = False,
    ) -> Any:
        params: dict[str, str] = {
            "include_dismissed": "1" if include_dismissed else "0",
            "limit": str(limit),
        }
        if desk:
            params["desk"] = desk
        if wrapped:
            params["wrapped"] = "1"
        q = urllib.parse.urlencode(params)
        return self._request(f"/api/items?{q}")

    def set_item_state(self, item_id: int, state: str) -> dict[str, Any]:
        return dict(
            self._request(f"/api/items/{int(item_id)}/state", method="POST", payload={"state": state})
        )

    def set_item_project(self, item_id: int, project: str) -> dict[str, Any]:
        return dict(
            self._request(f"/api/items/{int(item_id)}/project", method="POST", payload={"project": project})
        )

    def get_tasks(self) -> dict[str, Any]:
        return dict(self._request("/api/tasks"))

    def add_task(
        self,
        title: str,
        *,
        project: str = "General",
        due_date: str = "",
        notes: str = "",
        priority: str = "normal",
    ) -> dict[str, Any]:
        return dict(
            self._request(
                "/api/tasks",
                method="POST",
                payload={
                    "title": title,
                    "project": project,
                    "due_date": due_date,
                    "notes": notes,
                    "priority": priority,
                },
            )
        )

    def edit_task(self, task_id: int, **fields: str) -> dict[str, Any]:
        return dict(self._request(f"/api/tasks/{int(task_id)}/edit", method="POST", payload=fields))

    def done_task(self, task_id: int) -> dict[str, Any]:
        return dict(self._request(f"/api/tasks/{int(task_id)}/done", method="POST", payload={}))

    def reopen_task(self, task_id: int) -> dict[str, Any]:
        return dict(self._request(f"/api/tasks/{int(task_id)}/reopen", method="POST", payload={}))

    def wait_task(self, task_id: int, *, waiting_on: str = "", until_date: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"waiting_on": waiting_on}
        if until_date is not None:
            payload["until_date"] = until_date
        return dict(self._request(f"/api/tasks/{int(task_id)}/wait", method="POST", payload=payload))

    def add_task_note(self, task_id: int, body: str, author: str = "") -> dict[str, Any]:
        return dict(
            self._request(
                f"/api/tasks/{int(task_id)}/note",
                method="POST",
                payload={"body": body, "author": author},
            )
        )

    def get_spine(self, flt: str = "active") -> dict[str, Any]:
        q = urllib.parse.urlencode({"filter": flt})
        return dict(self._request(f"/api/spine?{q}"))

    def migrate_spine(self) -> dict[str, Any]:
        return dict(self._request("/api/spine/migrate", method="POST", payload={}, timeout=20.0))

    def set_spine_project(self, uid: str, current_project: str, target_project: str) -> dict[str, Any]:
        return dict(
            self._request(
                "/api/spine/project",
                method="POST",
                payload={
                    "uid": uid,
                    "current_project": current_project,
                    "target_project": target_project,
                },
            )
        )

    def get_dev(self) -> dict[str, Any]:
        return dict(self._request("/api/dev", timeout=10.0))

    def snapshot_dev(self) -> dict[str, Any]:
        return dict(self._request("/api/dev/snapshot", method="POST", payload={}, timeout=15.0))

    def get_doctor(self) -> dict[str, Any]:
        return dict(self._request("/api/doctor", timeout=10.0))

    def get_brain(self, *, stale_only: bool = False, query: str = "") -> dict[str, Any]:
        q = urllib.parse.urlencode({"stale": "1" if stale_only else "0", "q": query})
        return dict(self._request(f"/api/brain?{q}"))

    def done_brain(self, line: int) -> dict[str, Any]:
        return dict(self._request("/api/brain/done", method="POST", payload={"line": int(line)}))

    def add_brain_note(self, line: int, body: str, author: str = "") -> dict[str, Any]:
        return dict(
            self._request(
                "/api/brain/note",
                method="POST",
                payload={"line": int(line), "body": body, "author": author},
            )
        )

    def get_newsletter(self) -> dict[str, Any]:
        return dict(self._request("/api/newsletter"))

    def get_overview(self) -> dict[str, Any]:
        return dict(self._request("/api/overview", timeout=10.0))

    def get_mail_status(self) -> dict[str, Any]:
        return dict(self._request("/api/mail/status", timeout=6.0))

    def refresh_newsletter(self) -> dict[str, Any]:
        return dict(self._request("/api/newsletter/refresh", method="POST", payload={}, timeout=20.0))

    def get_contacts_summary(self) -> dict[str, Any]:
        return dict(self._request("/api/contacts/summary"))

    def get_chat_history(self, thread: str = "office", limit: int = 30) -> dict[str, Any]:
        q = urllib.parse.urlencode({"thread": thread, "limit": str(limit)})
        return dict(self._request(f"/api/chat/history?{q}"))

    def send_chat(self, message: str, thread: str = "office") -> dict[str, Any]:
        return dict(
            self._request(
                "/api/chat",
                method="POST",
                payload={"message": message, "thread": thread},
                timeout=60.0,
            )
        )

    def search_docs(self, query: str, top: int = 8, *, engine: str = "auto") -> dict[str, Any]:
        payload: dict[str, Any] = {"query": query, "top": int(top)}
        if engine and engine != "auto":
            payload["engine"] = engine
        return dict(
            self._request(
                "/api/docs/search",
                method="POST",
                payload=payload,
                timeout=45.0,
            )
        )

    def start_update(self, *, refresh_mail: bool = True) -> dict[str, Any]:
        return dict(
            self._request(
                "/api/update",
                method="POST",
                payload={"refresh_mail": refresh_mail},
            )
        )

    def get_update_status(self) -> dict[str, Any]:
        return dict(self._request("/api/update/status"))
