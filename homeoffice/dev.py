"""Desk 4: Software Development, Coding Repositories & Server Fleet Health (`ho dev`).

Pure Python 3 stdlib, offline-safe (<1s), works identically on NixOS Pi, macOS, and CachyOS:
  1. Server & HomeCloud Health: disk usage, memory/load, systemd failed units & core timers/services,
     Syncthing local ping, AI gateway muscle, and HomeOffice Doctor summary.
  2. Coding & Software Projects: live git state (branch, HEAD SHA, last commit date/subject,
     clean vs dirty/untracked counts) when local repos exist, seamlessly merged with
     `HOMEOFFICE/dev-repos-snapshot.json` (synced from Mac) + Brain `PROJECTS/*.md` logs.
  3. Health & Engineering News: newest fleet/agent/desktop updates & active incident reports
     from `SHARED/NOTES/{04-incidents,01-fleet,02-agents,03-desktop}/`.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .ai import check_muscle
from .db import Database
from .term import BOLD, CYAN, DIM, GREEN, MAGENTA, RED, YELLOW, _c

# NOTE: `.doctor` is imported lazily inside `collect_dev_status()` on purpose.
# doctor -> term -> desks.briefing -> dev is a real cycle; a module-level import
# here makes `import homeoffice.cli` fail outright.

SNAPSHOT_FILENAME = "dev-repos-snapshot.json"

# Canonical coding & infrastructure project catalog (paths resolved dynamically per host)
PROJECT_SPECS: list[dict[str, Any]] = [
    {
        "key": "homeoffice-assistant",
        "name": "HomeOffice Assistant (ho + Spine)",
        "area": "HomeOffice",
        "repo_candidates": [
            "~/Projects/homeoffice-assistant",
            "/media/naranja/homeoffice/app",
            "/srv/homeoffice/app",
        ],
        "brain_doc": "PROJECTS/HomeOfficeAssistant.md",
    },
    {
        "key": "ragu-embeddings",
        "name": "ragu & Multimodal Embeddings (Qwen3-VL + chandra)",
        "area": "HomeCloud",
        "repo_candidates": [
            "~/Projects/ragu",
        ],
        "brain_doc": "NOTES/01-fleet/ragu-architecture-20261213.md",
    },
    {
        "key": "office-spine-afam",
        "name": "Office Spine & AFAM Evidence Engine",
        "area": "AFAM",
        "repo_candidates": [
            "~/afam-work",
            "/media/naranja/homeoffice/afam-work",
            "~/Projects/homeoffice-assistant",
        ],
        "brain_doc": "PROJECTS/Office.md",
    },
    {
        "key": "personal-site",
        "name": "pedroalcacer.com (Website & 6-Lang PDFs)",
        "area": "Webpage",
        "repo_candidates": [
            "~/Sites/pedroalcacer-com",
            "~/Projects/pedroalcacer-com",
            "~/Projects/personal-site",
            "~/Sites/personal-site",
        ],
        "brain_doc": "PROJECTS/pedroalcacer-com.md",
        "brain_doc_fallbacks": ["PROJECTS/Webpage.md", "PROJECTS/personal-site.md"],
    },
    {
        "key": "aperto-artists-management",
        "name": "[Aperto] Agency Automation & Italy Map",
        "area": "Aperto",
        "repo_candidates": [
            "~/Projects/aperto-artists-management",
        ],
        "brain_doc": "PROJECTS/ApertoArtists.md",
    },
    {
        "key": "bteb-management-agency",
        "name": "[BTEB] CRM, Calendar & Agent Bridge",
        "area": "BTEB",
        "repo_candidates": [
            "~/Projects/bteb-management-agency",
        ],
        "brain_doc": "PROJECTS/ManagementAgency.md",
    },
    {
        "key": "bteb-mail-telegram",
        "name": "[BTEB] Postfach IMAP & Telegram Service",
        "area": "BTEB",
        "repo_candidates": [
            "~/Projects/bteb-mail",
            "~/Projects/bteb-telegram",
        ],
        "brain_doc": "NOTES/02-agents/bteb-korrespondenz-stil.md",
    },
    {
        "key": "pedroalcacer-newsletter",
        "name": "Pedroalcacer Newsletter (Quincenal)",
        "area": "Newsletter",
        "repo_candidates": [],
        "brain_doc": "PROJECTS/PedroalcacerNewsletter.md",
    },
    {
        "key": "sonate-bolognese",
        "name": "Sonate in stile Bolognese",
        "area": "Sonate",
        "repo_candidates": [],
        "brain_doc": "PROJECTS/SonateInStileBolognese.md",
    },
    {
        "key": "nix-fleet",
        "name": "Declarative Nix Fleet (NixOS Pi + HM)",
        "area": "HomeCloud",
        "repo_candidates": [],  # Lives directly inside SHARED/configs/nix
        "brain_subpath": "configs/nix",
        "brain_doc": "NIX-MANUAL.md",
    },
    {
        "key": "homecloud-stack",
        "name": "HomeCloud Services (Nextcloud · Paperless · Immich)",
        "area": "HomeCloud",
        "repo_candidates": [
            "~/paperless-llm",
            "~/paperless-worker",
        ],
        "brain_doc": "PROJECTS/HomeCloud.md",
    },
]

CORE_PI_UNITS = (
    "homeoffice-serve.service",
    "syncthing.service",
    "ai-gateway.service",
    "phpfpm-nextcloud.service",
    "postgresql.service",
    "tailscaled.service",
)


def _run_quick(cmd: list[str], cwd: Path | None = None, timeout: float = 1.5) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def inspect_git_repo(path: Path) -> dict[str, Any] | None:
    """Inspect a local git repository quickly without touching the network."""
    if not path.is_dir():
        return None
    rc, inside = _run_quick(["git", "rev-parse", "--is-inside-work-tree"], cwd=path)
    if rc != 0 or inside != "true":
        return None
    _, branch = _run_quick(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path)
    _, log_line = _run_quick(["git", "log", "-1", "--format=%h|%cs|%s"], cwd=path)
    _, porcelain = _run_quick(["git", "status", "--porcelain"], cwd=path)

    sha, cdate, subj = "", "", ""
    if "|" in log_line:
        parts = log_line.split("|", 2)
        if len(parts) == 3:
            sha, cdate, subj = parts[0], parts[1], parts[2]

    dirty = 0
    untracked = 0
    for ln in porcelain.splitlines():
        if not ln.strip():
            continue
        if ln.startswith("??"):
            untracked += 1
        else:
            dirty += 1

    return {
        "path": str(path),
        "branch": branch or "HEAD",
        "commit": sha,
        "commit_date": cdate,
        "commit_subject": subj[:100],
        "dirty": dirty,
        "untracked": untracked,
    }


def snapshot_path(cfg: dict[str, Any]) -> Path:
    out_dir = Path(str(cfg.get("output_dir") or "")).expanduser()
    return out_dir / SNAPSHOT_FILENAME


def write_repo_snapshot(cfg: dict[str, Any]) -> dict[str, Any]:
    """Capture non-sensitive git metadata on the current machine for cross-machine visibility."""
    host = (socket.gethostname() or "host").split(".")[0]
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    shared_dir = Path(str(cfg.get("brain_shared_dir") or "")).expanduser()

    snap_path = snapshot_path(cfg)
    existing_repos: dict[str, Any] = {}
    if snap_path.is_file():
        try:
            prev = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(prev.get("repos"), dict):
                existing_repos = dict(prev["repos"])
        except (OSError, ValueError):
            pass

    captured = 0
    for spec in PROJECT_SPECS:
        candidates = [Path(p).expanduser() for p in spec.get("repo_candidates", [])]
        if spec.get("brain_subpath") and shared_dir.is_dir():
            candidates.append(shared_dir / spec["brain_subpath"])
        for cand in candidates:
            info = inspect_git_repo(cand)
            if info:
                info["host"] = host
                info["captured_at"] = now_iso
                # Strip user-local home prefix for clean cross-machine display
                home = str(Path.home())
                if info["path"].startswith(home):
                    info["path"] = "~" + info["path"][len(home):]
                existing_repos[spec["key"]] = info
                captured += 1
                break

    payload = {
        "updated_at": now_iso,
        "last_host": host,
        "repos": existing_repos,
    }
    snap_path.parent.mkdir(parents=True, exist_ok=True)
    snap_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"snapshot_path": str(snap_path), "captured": captured, "total_tracked": len(existing_repos)}


def _load_repo_snapshot(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    p = snapshot_path(cfg)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        repos = data.get("repos")
        return repos if isinstance(repos, dict) else {}
    except (OSError, ValueError):
        return {}


def _extract_latest_doc_heading(doc_path: Path) -> tuple[str, str]:
    """Return (last_updated_date, latest_log_headline_or_summary) from a Brain markdown doc."""
    if not doc_path.is_file():
        return "", ""
    try:
        txt = doc_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return "", ""

    mtime_date = datetime.fromtimestamp(doc_path.stat().st_mtime).strftime("%Y-%m-%d")
    dated_headings = re.findall(r"(?m)^##\s+(\d{4}-\d{2}-\d{2})\s*[—-]\s*(.+)$", txt)
    if dated_headings:
        last_d, last_h = dated_headings[-1]
        return last_d, last_h.strip()[:110]

    m_upd = re.search(r"(?mi)^\*\*Updated:\*\*\s*(\d{4}-\d{2}-\d{2})", txt)
    upd = m_upd.group(1) if m_upd else mtime_date

    for ln in txt.splitlines():
        s = ln.strip()
        if not s or s.startswith("#") or s.startswith("**") or s.startswith("|") or s.startswith("---"):
            continue
        return upd, s[:110]
    return upd, ""


def _read_mem_summary() -> tuple[str, float | None]:
    """Return human-readable memory string and available MB (Linux /proc/meminfo or macOS fallback)."""
    meminfo = Path("/proc/meminfo")
    if meminfo.is_file():
        try:
            vals: dict[str, int] = {}
            for ln in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
                parts = ln.split()
                if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable"):
                    vals[parts[0].rstrip(":")] = int(parts[1])
            tot_mb = vals.get("MemTotal", 0) / 1024.0
            avail_mb = vals.get("MemAvailable", 0) / 1024.0
            if tot_mb > 0:
                used_mb = max(0.0, tot_mb - avail_mb)
                return f"RAM {used_mb:.0f}/{tot_mb:.0f} MB ({avail_mb:.0f} MB free)", avail_mb
        except (OSError, ValueError):
            pass
    return "RAM ok", None


def _collect_server_entries(cfg: dict[str, Any], db: Database, muscle: dict[str, Any]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    host = (socket.gethostname() or "host").split(".")[0]
    shared_dir = Path(str(cfg.get("brain_shared_dir") or "")).expanduser()
    hc_doc = str((shared_dir / "PROJECTS/HomeCloud.md").resolve()) if (shared_dir / "PROJECTS/HomeCloud.md").is_file() else ""

    # 1. Host Disk, RAM & Load
    disk_bits: list[str] = []
    disk_details: list[str] = []
    worst_disk_pct = 0.0
    for mnt in ("/", "/srv/homeoffice"):
        p = Path(mnt)
        if not p.exists():
            continue
        try:
            du = shutil.disk_usage(p)
            if du.total <= 0:
                continue
            pct = (du.used / du.total) * 100.0
            free_gb = du.free / (1024 ** 3)
            tot_gb = du.total / (1024 ** 3)
            # Skip duplicate mount reporting if /srv/homeoffice is not a separate mount
            if mnt != "/" and not os.path.ismount(p):
                continue
            worst_disk_pct = max(worst_disk_pct, pct)
            lbl = "root /" if mnt == "/" else "USB /srv/homeoffice"
            disk_bits.append(f"{lbl}: {pct:.0f}% ({free_gb:.1f} GB free)")
            disk_details.append(f"Disk {lbl}: {pct:.1f}% used ({free_gb:.1f} GB free of {tot_gb:.1f} GB)")
        except OSError:
            continue

    mem_str, avail_mb = _read_mem_summary()
    try:
        l1, l5, l15 = os.getloadavg()
        load_str = f"load {l1:.2f} {l5:.2f} {l15:.2f}"
    except OSError:
        load_str = "load n/a"

    res_status = "ok"
    if worst_disk_pct >= 93.0 or (avail_mb is not None and avail_mb < 220):
        res_status = "error"
    elif worst_disk_pct >= 85.0 or (avail_mb is not None and avail_mb < 420):
        res_status = "warn"

    entries.append({
        "section": "server",
        "key": "host-resources",
        "project": "HomeCloud",
        "title": f"Host Resources ({host}) — {' · '.join(disk_bits)} · {mem_str}",
        "status": res_status,
        "badge": res_status.upper(),
        "summary": f"{mem_str} · {load_str}",
        "details": [*disk_details, f"Memory: {mem_str}", f"CPU {load_str}"],
        "target_path": hc_doc,
    })

    # 2. Systemd Services & HomeOffice Timers (on NixOS Pi / Linux) + Syncthing ping
    if shutil.which("systemctl"):
        rc_f, failed_out = _run_quick(["systemctl", "--failed", "--no-legend", "--plain"])
        failed_units = [ln.split()[0] for ln in failed_out.splitlines() if ln.strip()] if rc_f == 0 else []

        _, timers_out = _run_quick(["systemctl", "list-timers", "homeoffice*", "--no-legend", "--plain"])
        timer_count = len([ln for ln in timers_out.splitlines() if ln.strip()])

        unit_states: list[str] = []
        active_core = 0
        checked_core = 0
        for u in CORE_PI_UNITS:
            rc_u, st_u = _run_quick(["systemctl", "is-active", u], timeout=1.0)
            st_clean = st_u.strip() or ("active" if rc_u == 0 else "inactive")
            if st_clean not in ("inactive", "unknown", "") or "homeoffice" in u or "syncthing" in u:
                checked_core += 1
                if st_clean == "active":
                    active_core += 1
                unit_states.append(f"{u.replace('.service', '')}: {st_clean}")

        svc_status = "error" if failed_units else ("ok" if timer_count >= 4 else "warn")
        fail_note = f"{len(failed_units)} FAILED ({', '.join(failed_units[:3])})" if failed_units else "0 failed systemd units"
        entries.append({
            "section": "server",
            "key": "systemd-fleet",
            "project": "HomeCloud",
            "title": f"NixOS / Systemd Fleet — {fail_note} · {timer_count} HomeOffice timers",
            "status": svc_status,
            "badge": "FAIL" if failed_units else "OK",
            "summary": f"{active_core}/{max(checked_core, 1)} core services active · {timer_count} timers scheduled",
            "details": [
                f"Failed units: {', '.join(failed_units) if failed_units else 'none (0)'}",
                f"HomeOffice timers scheduled: {timer_count}",
                *unit_states,
            ],
            "target_path": hc_doc,
        })

    # 3. AI Gateway, Syncthing Ping & HomeOffice Doctor
    from .doctor import run_doctor  # lazy: doctor -> term -> desks.briefing -> dev cycle

    doc_rep = run_doctor(cfg, db)
    st_ok = False
    st_auth = False
    try:
        with urllib.request.urlopen("http://127.0.0.1:8384/rest/noauth/health", timeout=0.5) as resp:
            st_ok = resp.status == 200
    except urllib.error.HTTPError as exc:
        st_auth = exc.code in (401, 403)
    except Exception:
        st_ok = False

    if not st_ok and not st_auth and shutil.which("systemctl"):
        rc_st, act_st = _run_quick(["systemctl", "is-active", "syncthing.service"], timeout=1.0)
        if rc_st == 0 and act_st.strip() == "active":
            st_ok = True

    if muscle.get("muscle_online"):
        m_names = ", ".join(muscle.get("preferred_chat") or muscle.get("active_chat") or ["online"])
        m_txt = f"AI Muscle ONLINE ({m_names})"
    else:
        m_txt = "AI Muscle SLEEPING (queueing non-urgent AI)"

    doc_status = "error" if not doc_rep["ok"] else ("warn" if doc_rep["warnings"] > 0 else "ok")
    st_txt = "Syncthing :8384 activo" if (st_ok or st_auth) else "Syncthing :8384 sin respuesta"
    entries.append({
        "section": "server",
        "key": "office-ai-mesh",
        "project": "HomeOffice",
        "title": f"AI & Sync Mesh — {m_txt} · Doctor: {doc_rep['errors']} err/{doc_rep['warnings']} warn",
        "status": doc_status,
        "badge": "OK" if doc_status == "ok" else doc_status.upper(),
        "summary": f"{st_txt} · SQLite & Spine checked",
        "details": [
            m_txt,
            st_txt,
            *[f"Doctor [{c['status'].upper()}] {c['name']}: {c['summary']}" for c in doc_rep["checks"]],
        ],
        "target_path": str((shared_dir / "PROJECTS/HomeOfficeAssistant.md").resolve())
        if (shared_dir / "PROJECTS/HomeOfficeAssistant.md").is_file()
        else "",
    })
    return entries


def _collect_repo_entries(cfg: dict[str, Any]) -> list[dict[str, Any]]:
    shared_dir = Path(str(cfg.get("brain_shared_dir") or "")).expanduser()
    snap_repos = _load_repo_snapshot(cfg)
    entries: list[dict[str, Any]] = []

    # Check Pi deploy manifest if running on Pi
    pi_manifest = Path("/media/naranja/homeoffice/app/.deploy-manifest.sha256")
    if not pi_manifest.is_file():
        pi_manifest = Path("/srv/homeoffice/app/.deploy-manifest.sha256")
    pi_deploy_note = ""
    if pi_manifest.is_file():
        try:
            cnt = len([ln for ln in pi_manifest.read_text(encoding="utf-8").splitlines() if ln.strip()])
            dt = datetime.fromtimestamp(pi_manifest.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
            pi_deploy_note = f"Pi live deploy stamp: {cnt} files verified ({dt})"
        except OSError:
            pass

    for spec in PROJECT_SPECS:
        key = spec["key"]
        candidates = [Path(p).expanduser() for p in spec.get("repo_candidates", [])]
        if spec.get("brain_subpath") and shared_dir.is_dir():
            candidates.append(shared_dir / spec["brain_subpath"])

        live_git: dict[str, Any] | None = None
        for cand in candidates:
            live_git = inspect_git_repo(cand)
            if live_git:
                break

        git_info = live_git or snap_repos.get(key)
        doc_rel = spec.get("brain_doc", "")
        doc_path = (shared_dir / doc_rel) if (doc_rel and shared_dir.is_dir()) else Path()
        if not doc_path.is_file() and shared_dir.is_dir():
            for fb in spec.get("brain_doc_fallbacks") or []:
                cand_doc = shared_dir / fb
                if cand_doc.is_file():
                    doc_rel = fb
                    doc_path = cand_doc
                    break
        doc_date, doc_headline = _extract_latest_doc_heading(doc_path) if doc_rel else ("", "")

        details: list[str] = []
        if git_info:
            dirty_total = int(git_info.get("dirty") or 0) + int(git_info.get("untracked") or 0)
            src_host = "local" if live_git else f"snapshot:{git_info.get('host', 'mac')}"
            state_lbl = "clean" if dirty_total == 0 else f"{dirty_total} uncommitted ({git_info.get('dirty', 0)}M/{git_info.get('untracked', 0)}?)"
            status = "ok" if dirty_total == 0 else "warn"
            badge = "CLEAN" if dirty_total == 0 else "DIRTY"
            sha = git_info.get("commit") or "—"
            branch = git_info.get("branch") or "main"
            cdate = git_info.get("commit_date") or doc_date or "—"
            title = f"{spec['name']} — {branch}@{sha} ({state_lbl} · {cdate})"
            summary = git_info.get("commit_subject") or doc_headline or "Tracked git repository"
            details.append(f"Git ({src_host}): {git_info.get('path')} · branch={branch} · HEAD={sha} ({cdate})")
            if git_info.get("commit_subject"):
                details.append(f"Last commit: {git_info['commit_subject']}")
            details.append(f"Working tree: {state_lbl}")
        else:
            # Non-git or flake subdir tracked via Brain project doc
            exists_sub = bool(spec.get("brain_subpath") and (shared_dir / spec["brain_subpath"]).is_dir())
            status = "ok" if (doc_path.is_file() or exists_sub) else "info"
            badge = "DOC" if status == "ok" else "INFO"
            title = f"{spec['name']} — updated {doc_date or '—'}"
            summary = doc_headline or f"Tracked in {doc_rel}"
            if exists_sub:
                details.append(f"Declarative source tree: SHARED/{spec['brain_subpath']}")

        if key == "homeoffice-assistant" and pi_deploy_note:
            details.append(pi_deploy_note)
        if doc_path.is_file():
            details.append(f"Brain doc ({doc_date}): {doc_rel}")
            if doc_headline:
                details.append(f"Latest log: {doc_headline}")

        entries.append({
            "section": "repo",
            "key": key,
            "project": spec["area"],
            "title": title,
            "status": status,
            "badge": badge,
            "summary": summary,
            "details": details,
            "target_path": str(doc_path.resolve()) if doc_path.is_file() else "",
        })

    return entries


def _collect_health_news(cfg: dict[str, Any], max_notes: int = 14) -> list[dict[str, Any]]:
    shared_dir = Path(str(cfg.get("brain_shared_dir") or "")).expanduser()
    notes_root = shared_dir / "NOTES"
    if not notes_root.is_dir():
        return []

    candidates: list[tuple[float, str, Path]] = []
    for dom in ("04-incidents", "01-fleet", "02-agents", "03-desktop", "05-guides"):
        dpath = notes_root / dom
        if not dpath.is_dir():
            continue
        for f in dpath.glob("*.md"):
            if f.name.startswith("_"):
                continue
            try:
                candidates.append((f.stat().st_mtime, dom, f))
            except OSError:
                continue

    candidates.sort(key=lambda x: x[0], reverse=True)
    entries: list[dict[str, Any]] = []

    for mtime, dom, f in candidates[:max_notes]:
        dt = datetime.fromtimestamp(mtime).strftime("%Y-%m-%d")
        try:
            head = f.read_text(encoding="utf-8", errors="ignore")[:1800]
        except OSError:
            continue
        lines = [ln.strip() for ln in head.splitlines() if ln.strip()]
        h1 = next((ln.lstrip("# ").strip() for ln in lines if ln.startswith("# ")), f.stem)
        m_st = re.search(r"(?mi)^(?:\*\*Status:\*\*|Status:)\s*`?([a-zA-Z_-]+)`?", head)
        note_status = (m_st.group(1).lower() if m_st else "active")
        if note_status in ("superseded", "archived"):
            continue

        is_inc = dom == "04-incidents"
        if is_inc and note_status not in ("resolved", "fixed", "done", "closed"):
            st = "warn"
            badge = "INCIDENT"
        else:
            st = "info"
            badge = "RESOLVED" if is_inc else "NEWS"

        one_liner = ""
        for ln in lines[1:]:
            if ln.startswith(("#", "**Status", "**Date", "**Domain", "**Related", "Status:", "Date:", "---", "|")):
                continue
            one_liner = ln[:140]
            break

        entries.append({
            "section": "news",
            "key": f"news:{f.stem}",
            "project": "HomeCloud" if dom in ("01-fleet", "04-incidents") else "Dev",
            "title": f"[{dt} · {dom[3:]}] {h1[:85]}",
            "status": st,
            "badge": badge,
            "summary": one_liner or f"Note status: {note_status}",
            "details": [
                f"Domain: {dom} · Status: {note_status} · Updated: {dt}",
                f"File: NOTES/{dom}/{f.name}",
                *( [f"Summary: {one_liner}"] if one_liner else [] ),
            ],
            "target_path": str(f.resolve()),
        })

    return entries


def collect_dev_status(
    cfg: dict[str, Any],
    db: Database,
    muscle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Assemble full Software Dev, Coding Repos & Server Fleet Health report (<1s)."""
    muscle_info = muscle if muscle is not None else check_muscle(cfg)
    servers = _collect_server_entries(cfg, db, muscle_info)
    repos = _collect_repo_entries(cfg)
    news = _collect_health_news(cfg, max_notes=14)

    all_entries: list[dict[str, Any]] = []
    for idx, item in enumerate([*servers, *repos, *news], start=1):
        row = dict(item)
        row["id"] = idx
        all_entries.append(row)

    errors = sum(1 for e in all_entries if e["status"] == "error")
    warnings = sum(1 for e in all_entries if e["status"] == "warn")
    dirty_repos = sum(1 for e in repos if e["status"] == "warn")

    return {
        "ok": errors == 0,
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "host": (socket.gethostname() or "host").split(".")[0],
        "errors": errors,
        "warnings": warnings,
        "dirty_repos": dirty_repos,
        "counts": {
            "servers": len(servers),
            "repos": len(repos),
            "news": len(news),
            "total": len(all_entries),
        },
        "entries": all_entries,
    }


def render_dev_report(report: dict[str, Any]) -> str:
    badge = (
        _c("ALL GREEN", GREEN + BOLD)
        if (report["ok"] and report["warnings"] == 0)
        else (
            _c(f"{report['warnings']} WARNING(S)", YELLOW + BOLD)
            if report["ok"]
            else _c(f"{report['errors']} ERROR(S) · {report['warnings']} WARN", RED + BOLD)
        )
    )
    lines = [
        _c(f"=== SOFTWARE DEV & SERVER FLEET HEALTH ({report['host']}) ===", CYAN + BOLD) + f"  {badge}",
    ]
    section_titles = {
        "server": "1. Server & HomeCloud Health",
        "repo": "2. Coding & Software Repositories",
        "news": "3. Recent Health & Engineering News",
    }
    seen_sec = set()
    for e in report["entries"]:
        sec = e["section"]
        if sec not in seen_sec:
            seen_sec.add(sec)
            lines.append("")
            lines.append(_c(section_titles.get(sec, sec.upper()), MAGENTA + BOLD))
        st = e["status"]
        if st == "ok":
            tag = _c(f"[{e['badge']:^8s}]", GREEN)
        elif st == "warn":
            tag = _c(f"[{e['badge']:^8s}]", YELLOW + BOLD)
        elif st == "error":
            tag = _c(f"[{e['badge']:^8s}]", RED + BOLD)
        else:
            tag = _c(f"[{e['badge']:^8s}]", CYAN)
        lines.append(f"  {tag} {e['title']}")
        if e.get("summary"):
            lines.append(_c(f"             {e['summary']}", DIM))
    return "\n".join(lines)


def render_dev_markdown(report: dict[str, Any], now_local: str) -> str:
    """Markdown report written to `HOMEOFFICE/DEV_PROJECTS.md` during `ho digest`."""
    md = [
        f"# Software Development & Server Fleet Health — {now_local}",
        "",
        f"_Host: `{report['host']}` | Errors: **{report['errors']}** | Warnings: **{report['warnings']}** | Dirty repos: **{report['dirty_repos']}**_",
        "",
        "## 1. Server & HomeCloud Health",
    ]
    for e in [x for x in report["entries"] if x["section"] == "server"]:
        md.append(f"- **[{e['badge']}]** {e['title']} — _{e['summary']}_")

    md += ["", "## 2. Coding & Software Projects"]
    for e in [x for x in report["entries"] if x["section"] == "repo"]:
        md.append(f"- **[{e['badge']}]** {e['title']} — _{e['summary']}_")

    md += ["", "## 3. Recent Fleet & Incident Health News"]
    news_rows = [x for x in report["entries"] if x["section"] == "news"]
    if news_rows:
        for e in news_rows:
            md.append(f"- **[{e['badge']}]** {e['title']} — _{e['summary']}_")
    else:
        md.append("- _No recent fleet/incident notes._")

    return "\n".join(md) + "\n"
