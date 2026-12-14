"""`ho afam` — read the AFAM titles database from the cockpit.

The database, the scorer and the reports live on the **Mac** (`~/afam-work/`),
where the single-writer worker runs. This module only *reads* it over Tailscale
SSH: no scoring, no writes, no second copy of the data.

What it answers, in the order a decision needs them:
  1. what the score is — **proven** vs **potential** (never one number alone);
  2. how many titles are proven, missing evidence, or excluded;
  3. which rows carry the points, and which of those rest only on a CV.

Corpora on the Mac:
  ~/afam-work/titles.db     titles + title_evidence + flags + scores + rubric_runs
  ~/afam-work/report.md     the readable report (5 tables)
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

DEFAULT_AFAM = {
    # Tailnet address, not the `pedrotron` ssh alias: that alias maps to
    # Pedrotron.local (mDNS), which does not resolve from the Pi.
    "ssh_host": "100.122.187.109",
    "work_dir": "/media/naranja/homeoffice/afam-work",
    "db": "titles.db",
    "rubric": "graduatoria_istituto",
    "timeout_seconds": 120,
}


def afam_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_AFAM)
    out.update({k: v for k, v in (cfg.get("afam") or {}).items() if v not in (None, "")})
    for env_key, key in (
        ("HOMEOFFICE_AFAM_HOST", "ssh_host"),
        ("HOMEOFFICE_AFAM_DIR", "work_dir"),
        ("HOMEOFFICE_AFAM_DB", "db"),
    ):
        val = os.environ.get(env_key, "").strip()
        if val:
            out[key] = val
    return out


def _sql(conf: dict[str, Any], sql: str) -> list[dict[str, Any]]:
    """Run one read-only query, locally when the work dir lives on this host."""
    local = Path(conf["work_dir"]).expanduser() / conf["db"]
    if local.is_file():
        import sqlite3
        conn = sqlite3.connect(f"file:{local}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in conn.execute(sql)]
        finally:
            conn.close()
    remote = (
        f"cd {shlex.quote(conf['work_dir'])} && "
        f"sqlite3 -json {shlex.quote(conf['db'])} {shlex.quote(sql)}"
    )
    argv = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", conf["ssh_host"], remote]
    try:
        cp = subprocess.run(argv, capture_output=True, text=True,
                            timeout=int(conf["timeout_seconds"]))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"timeout leggendo {conf['ssh_host']}") from None
    except FileNotFoundError:
        raise RuntimeError("ssh non disponibile su questa macchina") from None
    if cp.returncode == 255:
        raise RuntimeError(
            f"non raggiungo {conf['ssh_host']} via Tailscale: "
            f"{(cp.stderr or '').strip().splitlines()[-1] if cp.stderr.strip() else 'ssh error'}"
        )
    if cp.returncode != 0:
        raise RuntimeError((cp.stderr or cp.stdout or "query fallita").strip())
    return json.loads(cp.stdout or "[]")


def cmd_status(cfg: dict[str, Any], as_json: bool = False) -> int:
    conf = afam_cfg(cfg)
    try:
        runs = _sql(conf, "SELECT rubric_id, computed_at, summary_json FROM rubric_runs "
                          "ORDER BY computed_at DESC LIMIT 1")
        status = _sql(conf, "SELECT status, COUNT(*) n FROM titles GROUP BY status")
        flags = _sql(conf, "SELECT severity, COUNT(*) n FROM flags GROUP BY severity")
        kinds = _sql(conf,
                     "SELECT (SELECT COUNT(*) FROM flags WHERE code='SELF_DECLARED_ONLY') self_declared,"
                     " (SELECT COUNT(*) FROM flags WHERE code='NO_QUOTE') no_quote,"
                     " (SELECT COUNT(*) FROM titles) titles")
    except RuntimeError as exc:
        print(f"ho afam: {exc}", file=sys.stderr)
        return 1

    counts = {r["status"]: r["n"] for r in status}
    sev = {r["severity"]: r["n"] for r in flags}
    summary = json.loads(runs[0]["summary_json"]) if runs else {}
    total = summary.get("total", 0.0)
    potential = round(sum(c.get("points_potential", 0) for c in summary.get("categories", {}).values()), 2)
    cap = summary.get("threshold_total", 85)

    if as_json:
        print(json.dumps({"counts": counts, "flags": sev, "summary": summary,
                          "potential": potential, "source_classes": kinds[0]},
                         indent=2, ensure_ascii=False))
        return 0

    local_db = Path(conf["work_dir"]).expanduser() / conf["db"]
    where = str(local_db) if local_db.is_file() else conf['ssh_host'] + ':' + conf['db']
    print(f"AFAM titles · {where} · rubric {summary.get('rubric', '?')}")
    print(f"  computed at {runs[0]['computed_at'] if runs else 'never'}\n")
    print(f"  PUNTEGGIO PROVATO   {total:6.2f} / {cap}")
    print(f"  potenziale (gap chiusi) {potential:6.2f} / {cap}\n")
    for cat, c in (summary.get("categories") or {}).items():
        print(f"    {cat:14s} provato {c.get('points', 0):6.2f}   "
              f"potenziale {c.get('points_potential', 0):6.2f}   "
              f"(titoli {c.get('titles')}, esclusi {c.get('excluded')}, tetto {c.get('cap')})")
    print()
    print(f"  titoli: provati {counts.get('ok', 0)} · da documentare "
          f"{counts.get('needs_evidence', 0)} · esclusi {counts.get('excluded', 0)}")
    k = kinds[0] if kinds else {}
    print(f"  fonti: {k.get('self_declared', 0)} solo-autodichiarazione · "
          f"{k.get('no_quote', 0)} senza citazione")
    print(f"  flag: {sev.get('blocker', 0)} bloccanti · {sev.get('warning', 0)} avvisi · "
          f"{sev.get('info', 0)} info")
    print("\n  ho afam tui    (browser: titoli → documenti → citazioni)"
          "  ho afam rows --cat studio   |   ho afam report")
    return 0


def cmd_rows(cfg: dict[str, Any], cat: str = "all", limit: int = 15,
             as_json: bool = False) -> int:
    conf = afam_cfg(cfg)
    where = "" if cat == "all" else f"WHERE t.category = '{cat}'"
    sql = (
        "SELECT t.id, t.category, t.status, t.title, t.institution, t.date_text,"
        " s.points, s.counted, s.rank,"
        " EXISTS(SELECT 1 FROM flags f WHERE f.title_id=t.id AND f.code='SELF_DECLARED_ONLY') sd"
        " FROM titles t LEFT JOIN scores s ON s.title_id=t.id AND s.rubric_id="
        f"(SELECT rubric_id FROM rubric_runs ORDER BY computed_at DESC LIMIT 1) {where}"
        f" ORDER BY COALESCE(s.counted,0) DESC, COALESCE(s.points,0) DESC, t.category LIMIT {int(limit)}"
    )
    try:
        rows = _sql(conf, sql)
    except RuntimeError as exc:
        print(f"ho afam rows: {exc}", file=sys.stderr)
        return 1
    if as_json:
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0
    if not rows:
        print("nessun titolo")
        return 0
    print(f"{'#':>4}  {'cat':11s} {'stato':15s} {'pt':>5s} {'cnt':3s} {'fonte':12s} titolo")
    for r in rows:
        fonte = "solo CV" if r["sd"] else "documento"
        pts = f"{r['points']:.2f}" if r["points"] is not None else "—"
        cnt = "sì" if r["counted"] else "no"
        print(f"{r['id']:>4}  {r['category']:11s} {r['status']:15s} {pts:>5s} {cnt:3s} "
              f"{fonte:12s} {(r['title'] or '')[:58]}")
    return 0


def cmd_report(cfg: dict[str, Any], fetch: str = "") -> int:
    conf = afam_cfg(cfg)
    local_path = Path(conf["work_dir"]).expanduser() / "report.md"
    if local_path.is_file():          # the office owns the data: it is on this host
        if not fetch:
            print(str(local_path))
            print(f"  leggi:  less {local_path}")
            print(f"  copia:  ho afam report --fetch ~/afam-report.md")
            return 0
        dest = os.path.expanduser(fetch)
        import shutil
        try:
            shutil.copyfile(local_path, dest)
        except OSError as exc:
            print(f"ho afam report: {exc}", file=sys.stderr)
            return 1
        print(f"copiato in {dest}")
        return 0
    remote_path = f"{conf['work_dir']}/report.md"
    if not fetch:
        print(f"{conf['ssh_host']}:{remote_path}")
        print(f"  leggi:  ssh {conf['ssh_host']} 'less {remote_path}'")
        print(f"  copia:  ho afam report --fetch ~/afam-report.md")
        return 0
    dest = os.path.expanduser(fetch)
    argv = ["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10",
            f"{conf['ssh_host']}:{remote_path}", dest]
    try:
        cp = subprocess.run(argv, capture_output=True, text=True, timeout=180)
    except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
        print(f"ho afam report: {exc}", file=sys.stderr)
        return 1
    if cp.returncode != 0:
        print(f"ho afam report: {cp.stderr.strip()}", file=sys.stderr)
        return 1
    size = os.path.getsize(dest)
    print(f"{dest} ({size // 1024} KB)")
    return 0
