"""Bridge `ho` to the document corpora that live on the Ryzen (`workstation`).

Design rules
------------
- **The Pi holds no index.** Every query is a Tailscale SSH call to the Ryzen,
  where the corpora and the `.venv` live. `ho` stays pure stdlib: no pypdf, no
  tesseract, no embeddings.
- **Read-only.** `find`/`show`/`open` never write. The only mutating action is
  `sync`, which triggers the *existing* `paperless-rag-sync.service` — the same
  unit the daily timer runs.
- **Muscle gate, same philosophy as the office shifts:** if the Ryzen is asleep
  or the DBs are missing, say so explicitly and exit non-zero. Never fall back
  to a stale or partial answer — that is how a document "disappears".
- **Paperless is a search convenience, not the index of record.** Anything that
  must be declared (titles, contracts) is proved from the files themselves.

Corpora on the Ryzen (`~/llm-rag/`):
  corpus-paperless.db  every non-sheet-music Paperless document, taxonomy-aware
  corpus-afam.db       the AFAM/liuto pack (documents, not Paperless)
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_RAG = {
    "ssh_host": "workstation",
    "work_dir": "~/llm-rag",
    "python": ".venv/bin/python3",
    "db": "corpus-paperless.db",
    "paperless_url": "http://workstation:8000",
    "timeout_seconds": 120,
}

DEFAULT_RAGU = {
    "bin": "~/.local/bin/ragu",
    "ssh_host": "mac",
    "ragu_home": "~/ragu",
    "timeout_seconds": 45,
}


def rag_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve the [rag] config block, filling defaults for older config files."""
    import os

    out = dict(DEFAULT_RAG)
    out.update({k: v for k, v in (cfg.get("rag") or {}).items() if v not in (None, "")})
    env_map = {
        "HOMEOFFICE_RAG_HOST": "ssh_host",
        "HOMEOFFICE_RAG_DB": "db",
        "HOMEOFFICE_RAG_DIR": "work_dir",
        "HOMEOFFICE_RAG_URL": "paperless_url",
    }
    for env_key, cfg_key in env_map.items():
        val = os.environ.get(env_key, "").strip()
        if val:
            out[cfg_key] = val
    return out


def _ssh_bin() -> str | None:
    return shutil.which("ssh") or (
        "/run/current-system/sw/bin/ssh" if Path("/run/current-system/sw/bin/ssh").exists() else None
    )


def _ssh(rag: dict[str, Any], remote_cmd: str, timeout: int | None = None) -> tuple[int, str, str]:
    """Run one command on the corpus host. Returns (rc, stdout, stderr)."""
    ssh = _ssh_bin()
    if not ssh:
        return 127, "", "ssh not found on this host"
    argv = [
        ssh,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=10",
        rag["ssh_host"],
        remote_cmd,
    ]
    try:
        cp = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout or int(rag["timeout_seconds"]),
        )
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout or rag['timeout_seconds']}s"
    except FileNotFoundError:
        return 127, "", "ssh not found on this host"
    return cp.returncode, cp.stdout, cp.stderr


def _explain_failure(rag: dict[str, Any], rc: int, err: str) -> str:
    if rc == 255:
        return (
            f"cannot reach {rag['ssh_host']} over Tailscale ({err.strip().splitlines()[-1] if err.strip() else 'ssh error'}).\n"
            f"  Documents live there, not on this machine. Wake it, then retry."
        )
    return err.strip() or f"remote command failed (rc={rc})"


def _dir_expr(rag: dict[str, Any]) -> str:
    """Shell expression for the corpus dir that survives zsh: `~/x` must become
    "$HOME/x" (quoted tildes are literal in zsh and sh)."""
    wd = str(rag["work_dir"])
    if wd.startswith("~"):
        rest = wd[1:].lstrip("/")
        return f'"$HOME/{rest}"'
    return shlex.quote(wd)


def _rag_argv(rag: dict[str, Any], *args: str) -> str:
    """Build the remote shell line for ask.py, safely quoted."""
    parts = [f"cd {_dir_expr(rag)}", shlex.quote(rag["python"]), "ask.py", shlex.quote(rag["db"])]
    parts += [shlex.quote(a) for a in args]
    return " && ".join([parts[0], " ".join(parts[1:])])


# ---------------------------------------------------------------------------
# find
# ---------------------------------------------------------------------------


def ragu_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve the [ragu] config block (multimodal archive on Mac)."""
    import os

    out = dict(DEFAULT_RAGU)
    out.update({k: v for k, v in (cfg.get("ragu") or {}).items() if v not in (None, "")})
    for env_key, cfg_key in (
        ("HOMEOFFICE_RAGU_BIN", "bin"),
        ("HOMEOFFICE_RAGU_HOST", "ssh_host"),
        ("HOMEOFFICE_RAGU_HOME", "ragu_home"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            out[cfg_key] = val
    return out


def _normalize_ragu_hits(data: dict[str, Any], top: int) -> list[dict[str, Any]]:
    docs = data.get("documents") or []
    results: list[dict[str, Any]] = []
    for doc in docs[: max(1, top)]:
        raw_path = str(doc.get("path") or "")
        pages = list(doc.get("pages") or [])
        best = pages[0] if pages else {}
        excerpt = ""
        for pg in pages:
            txt = str(pg.get("text") or "").strip()
            if txt:
                excerpt = txt[:240]
                break
        if not excerpt and best.get("image"):
            excerpt = f"[visual match · page {best.get('page') or '?'} · Qwen3-VL image embedding]"
        results.append({
            "doc_id": doc.get("rank") or len(results) + 1,
            "paperless_id": None,
            "engine": "ragu",
            "title": raw_path.rsplit("/", 1)[-1] if raw_path else "(documento)",
            "path": raw_path,
            "created_date": "",
            "correspondent": str(doc.get("kind") or "ragu"),
            "document_type": str(best.get("source") or "visual-embed"),
            "score": float(doc.get("score") or 0.0),
            "best_page": best.get("page"),
            "pages": len(pages) or 1,
            "excerpt": excerpt,
        })
    return results


def search_ragu(
    cfg: dict[str, Any],
    query: str,
    *,
    scope: str = "documents",
    top: int = 8,
) -> tuple[bool, list[dict[str, Any]], str]:
    """Query `ragu ask <scope> <query>` locally (Mac) or via Tailscale SSH."""
    from pathlib import Path

    rcfg = ragu_cfg(cfg)
    local_bin = Path(str(rcfg["bin"])).expanduser()
    local_db = Path(str(rcfg["ragu_home"])).expanduser() / "ragu.db"
    timeout = int(rcfg.get("timeout_seconds") or 45)
    sc = scope if scope in ("documents", "mail") else "documents"

    if local_bin.exists() and local_db.is_file():
        try:
            cp = subprocess.run(
                [str(local_bin), "ask", sc, query],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            rc, out, err = cp.returncode, cp.stdout, cp.stderr
        except subprocess.TimeoutExpired:
            return False, [], f"ragu timeout after {timeout}s"
        except OSError as exc:
            return False, [], str(exc)
    else:
        host = str(rcfg.get("ssh_host") or "").strip()
        if not host:
            return False, [], "ragu not local and ragu.ssh_host not configured"
        remote = f"{rcfg['bin']} ask {shlex.quote(sc)} {shlex.quote(query)}"
        rc, out, err = _ssh({**rcfg, "ssh_host": host, "timeout_seconds": timeout}, remote, timeout=timeout)

    if rc != 0:
        return False, [], (err or out or f"ragu failed (rc={rc})").strip()[:240]
    try:
        parsed = json.loads(out)
    except json.JSONDecodeError:
        return False, [], "unparseable JSON output from ragu"
    return True, _normalize_ragu_hits(parsed if isinstance(parsed, dict) else {}, top), ""


def search_documents(
    cfg: dict[str, Any],
    query: str,
    top: int = 5,
    *,
    engine: str = "auto",
) -> tuple[bool, list[dict[str, Any]], str]:
    """Corpus search for `ho tui` / web UI (`engine`: auto | ragu | paperless)."""
    eng = (engine or "auto").strip().lower()
    if eng == "ragu":
        return search_ragu(cfg, query, top=top)
    if eng == "auto":
        ok_r, res_r, err_r = search_ragu(cfg, query, top=top)
        if ok_r and res_r:
            return True, res_r, ""
        # Fallback to Paperless if Ryzen is reachable
        ok_p, res_p, err_p = _search_paperless(cfg, query, top=top)
        if ok_p:
            return True, res_p, ""
        return False, [], err_r or err_p
    return _search_paperless(cfg, query, top=top)


def _search_paperless(cfg: dict[str, Any], query: str, top: int = 5) -> tuple[bool, list[dict[str, Any]], str]:
    """Programmatic Ryzen corpus search (`corpus-paperless.db`)."""
    rag = rag_cfg(cfg)
    rc, out, err = _ssh(rag, _rag_argv(rag, query, str(top), "--json"))
    if rc != 0:
        return False, [], _explain_failure(rag, rc, err)
    try:
        results = json.loads(out)
    except json.JSONDecodeError:
        return False, [], f"unparseable output from {rag['ssh_host']}"
    return True, (results if isinstance(results, list) else []), ""


def cmd_find(
    cfg: dict[str, Any],
    query: str,
    top: int = 5,
    tag: list[str] | None = None,
    correspondent: list[str] | None = None,
    doc_type: list[str] | None = None,
    year: list[str] | None = None,
    after: str = "",
    before: str = "",
    as_json: bool = False,
) -> int:
    rag = rag_cfg(cfg)
    args = [query, str(top), "--json"]
    for t in tag or []:
        args += ["--tag", t]
    for c in correspondent or []:
        args += ["--correspondent", c]
    if doc_type:
        args += ["--type", doc_type]
    for y in year or []:
        args += ["--year", y]
    if after:
        args += ["--after", after]
    if before:
        args += ["--before", before]

    rc, out, err = _ssh(rag, _rag_argv(rag, *args))
    if rc != 0:
        print(f"ho doc find: {_explain_failure(rag, rc, err)}", file=sys.stderr)
        return 1
    try:
        results = json.loads(out)
    except json.JSONDecodeError:
        print(f"ho doc find: unparseable output from {rag['ssh_host']}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(results, indent=2, ensure_ascii=False))
        return 0
    if not results:
        print(f"No document matches {query!r} in {rag['db']}.")
        print("  Note: this is a search index, not a proof of absence. Check the files tree if it must be proved.")
        return 0

    print(f"{len(results)} hit(s) in {rag['db']} · {rag['ssh_host']} · query={query!r}\n")
    for i, r in enumerate(results, 1):
        pid = r.get("paperless_id")
        print(f"{i}. {r.get('title') or '(untitled)'}")
        meta = [
            r.get("created_date") or str(r.get("year") or "—"),
            r.get("correspondent") or "—",
            r.get("document_type") or "—",
        ]
        tags = r.get("tags") or []
        if tags:
            meta.append(",".join(tags))
        print(f"   {' · '.join(meta)}")
        ident = f"paperless:{pid}" if pid else f"doc:{r.get('doc_id')}"
        print(f"   {ident} · score {r.get('score', 0):.3f} · page {r.get('best_page') or '—'} · {r.get('pages') or '?'}p")
        excerpt = (r.get("excerpt") or "").replace("\n", " ").strip()
        if excerpt:
            print(f"   {excerpt[:220]}{'…' if len(excerpt) > 220 else ''}")
        print()
    print("Next: ho doc show <paperless_id>   |   ho doc open <paperless_id>")
    return 0


# ---------------------------------------------------------------------------
# show / open
# ---------------------------------------------------------------------------


def cmd_show(cfg: dict[str, Any], ident: str, page: int = 0, chars: int = 1200) -> int:
    rag = rag_cfg(cfg)
    if not ident.isdigit():
        print("ho doc show: give a numeric paperless_id or doc id", file=sys.stderr)
        return 2
    num = int(ident)

    sql = (
        "select id, paperless_id, title, created_date, doc_year, correspondent, document_type, "
        "tags, pages, ocr, source, path, sha256 from documents "
        f"where paperless_id = {num} or id = {num} limit 1"
    )
    remote = f"cd {_dir_expr(rag)} && sqlite3 -json {shlex.quote(rag['db'])} {shlex.quote(sql)}"
    rc, out, err = _ssh(rag, remote)
    if rc != 0:
        print(f"ho doc show: {_explain_failure(rag, rc, err)}", file=sys.stderr)
        return 1
    rows = json.loads(out or "[]")
    if not rows:
        print(f"No document {num} in {rag['db']}.", file=sys.stderr)
        return 1
    d = rows[0]
    doc_id = d["id"]

    print(f"{d.get('title') or '(untitled)'}")
    print(f"  paperless_id : {d.get('paperless_id') or '—'}")
    print(f"  date         : {d.get('created_date') or '—'}   year {d.get('doc_year') or '—'}")
    print(f"  correspondent: {d.get('correspondent') or '—'}")
    print(f"  type         : {d.get('document_type') or '—'}")
    print(f"  tags         : {d.get('tags') or '[]'}")
    print(f"  pages        : {d.get('pages') or '?'}{'  (OCR)' if d.get('ocr') else '  (text layer)'}")
    print(f"  source       : {d.get('source') or '—'}   {d.get('path') or ''}")
    print(f"  sha256       : {(d.get('sha256') or '')[:16]}…")
    if d.get("paperless_id"):
        print(f"  url          : {rag['paperless_url']}/documents/{d['paperless_id']}/details")

    where = f"where doc_id = {doc_id}" + (f" and page = {int(page)}" if page else "")
    sql2 = f"select page, ord, substr(text,1,{int(chars)}) as text from chunks {where} order by page, ord limit 3"
    remote2 = f"cd {_dir_expr(rag)} && sqlite3 -json {shlex.quote(rag['db'])} {shlex.quote(sql2)}"
    rc2, out2, _ = _ssh(rag, remote2)
    if rc2 == 0 and out2.strip():
        for c in json.loads(out2):
            print(f"\n--- page {c.get('page')} · chunk {c.get('ord')} ---")
            print((c.get("text") or "").strip())
    return 0


def cmd_open(cfg: dict[str, Any], ident: str) -> int:
    rag = rag_cfg(cfg)
    if not ident.isdigit():
        print("ho doc open: give a numeric paperless_id", file=sys.stderr)
        return 2
    url = f"{rag['paperless_url']}/documents/{int(ident)}/details"
    print(url)
    return 0


# ---------------------------------------------------------------------------
# sync
# ---------------------------------------------------------------------------


def cmd_sync(cfg: dict[str, Any], wait: bool = False) -> int:
    """Trigger the existing user timer unit on the corpus host (no new machinery)."""
    rag = rag_cfg(cfg)
    unit = "paperless-rag-sync.service"
    before_rc, before_out, before_err = _ssh(rag, "systemctl --user list-timers paperless-rag-sync.timer --no-pager")
    if before_rc != 0:
        print(f"ho doc sync: {_explain_failure(rag, before_rc, before_err)}", file=sys.stderr)
        return 1

    rc, out, err = _ssh(rag, f"systemctl --user start {unit}", timeout=180)
    if rc != 0:
        print(f"ho doc sync: could not start {unit}: {_explain_failure(rag, rc, err)}", file=sys.stderr)
        return 1
    if wait:
        rc, out, err = _ssh(
            rag,
            f"systemctl --user is-active {unit}; journalctl --user -u {unit} -n 15 --no-pager -o cat",
            timeout=900,
        )
        print(out.strip())

    print("Timer state on the corpus host:")
    print(before_out.strip())
    rc2, out2, _ = _ssh(rag, "systemctl --user list-timers paperless-rag-sync.timer --no-pager")
    if rc2 == 0:
        print("\nAfter the run:")
        print(out2.strip())
    return 0
