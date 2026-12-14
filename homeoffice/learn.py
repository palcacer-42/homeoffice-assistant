"""Learning loop — how the HomeOffice secretary learns from experience.

The office is *in training*: everything it finds is a hypothesis until a human
reviews it. This module is the part that remembers what happened next, so the
next search, pitch and source proposal is better than the previous one.

Doctrine (deliberate, small):

1. **Ledger first.** Every proposal the office makes is stored *before* review,
   together with the human's final version. The diff between the two is the
   training signal — it is worth more than a thousand leads.
2. **Evidence counters, not vibes.** A rule is not a rule because it was seen
   once: `candidate` (1x) → `active` (3x) → `retired` (contradicted as often as
   confirmed). Defeats count double: a `rejected` teaches more than a `booked`.
3. **Confidence is explicit and expires.** `hypothesis` / `verified` /
   `corroborated`, each with a TTL. Un-reconfirmed facts lose rank on their own.
4. **The spine is the database.** Proposals and rules live in `office.db`
   (kind=`decision`), never in a fifth store. Markdown in
   `SHARED/HOMEOFFICE/learning/` is a *view*, regenerated from the DB.
5. **Sources must exist.** A proposed source is only a candidate after DNS +
   HTTP verification; a name that does not resolve is a hallucination, not a
   lead. This was measured: the 2026-12-11 research shift proposed nine
   domains that never existed.

Nothing here calls an LLM. Learning is deterministic bookkeeping plus
statistics; the LLM only consumes the distilled result (`rules_prompt`).
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import socket
import sqlite3
import ssl
import sys
import urllib.error
import urllib.request
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import office_db as odb

# ── vocabulary ───────────────────────────────────────────────────────────────

KINDS = ("lead", "pitch", "source", "rule", "plan", "reply", "classify")
VERDICTS = ("pending", "approved", "edited", "rejected", "expired")
CONFIDENCES = ("hypothesis", "verified", "corroborated")
OUTCOMES = ("", "replied", "silence", "declined", "booked", "corrected")

CONFIDENCE_TTL_DAYS = {"hypothesis": 45, "verified": 180, "corroborated": 365}

# 1 support = a note, 3 = a rule (unless contradicted)
RULE_PROMOTE_AT = 3
RULE_RETIRE_MIN_AGAINST = 2

DEFAULT_PROJECT = "personal"


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def today() -> str:
    return date.today().isoformat()


def _slug(text: str, limit: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:limit] or "item"


def make_uid(kind: str, subject: str, created_at: str) -> str:
    h = hashlib.sha256(f"{kind}::{subject}::{created_at}".encode("utf-8")).hexdigest()
    return f"{kind[:3]}-{h[:12]}"


def _as_dict(row: sqlite3.Row | dict[str, Any] | None) -> dict[str, Any]:
    if row is None:
        return {}
    return dict(row)


def _json_load(text: str | None, fallback: Any) -> Any:
    if not text:
        return fallback
    try:
        return json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return fallback


# ── text diff (the core training signal) ─────────────────────────────────────


def text_diff(original: str, final: str) -> dict[str, Any]:
    """Structured diff between what the office proposed and what the human sent.

    Returns line-level changes for the human-readable ledger and word-level
    added/removed phrases for rule distillation.
    """
    a = (original or "").splitlines()
    b = (final or "").splitlines()
    unified = "\n".join(
        difflib.unified_diff(a, b, fromfile="propuesta", tofile="aprobada", lineterm="")
    )
    changed = [
        {"tag": line[:1], "text": line[1:].strip()}
        for line in difflib.ndiff(a, b)
        if line and line[0] in "+-" and line[1:].strip()
    ]

    def phrases(lines: list[str]) -> list[str]:
        words = re.findall(r"\d+(?:[.,]\d+)*|[^\W\d_][\w'’\-]*", " ".join(lines), re.UNICODE)
        words = [w.lower() for w in words if len(w) > 1]
        out: Counter[str] = Counter()
        for n in range(3, 9):
            for i in range(0, max(0, len(words) - n + 1)):
                out[" ".join(words[i : i + n])] += 1
        # keep longest non-overlapping phrases only
        kept: list[str] = []
        for phrase, _ in sorted(out.items(), key=lambda kv: (-len(kv[0].split()), kv[0])):
            if any(phrase in other for other in kept):
                continue
            kept.append(phrase)
        return kept

    removed = phrases([c["text"] for c in changed if c["tag"] == "-"])
    added = phrases([c["text"] for c in changed if c["tag"] == "+"])
    same = original.strip() == final.strip()
    return {
        "identical": same,
        "unified": unified,
        "changed": changed,
        "removed_phrases": removed,
        "added_phrases": added,
        "added_lines": sum(1 for c in changed if c["tag"] == "+"),
        "removed_lines": sum(1 for c in changed if c["tag"] == "-"),
    }


# ── proposals (the ledger) ───────────────────────────────────────────────────


def ensure_project(conn: sqlite3.Connection, project: str) -> str:
    key = (project or DEFAULT_PROJECT).strip().lower() or DEFAULT_PROJECT
    row = conn.execute("SELECT key FROM projects WHERE key = ?", (key,)).fetchone()
    if row is None:
        odb.upsert_project(conn, key, key, "auto")
    return key


def propose(
    conn: sqlite3.Connection,
    *,
    kind: str,
    subject: str,
    original: str,
    project: str = DEFAULT_PROJECT,
    target_uid: str = "",
    confidence: str = "hypothesis",
    evidence: list[dict[str, Any]] | None = None,
    proposed_by: str = "ho",
    notes: str = "",
) -> dict[str, Any]:
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if confidence not in CONFIDENCES:
        raise ValueError(f"confidence must be one of {CONFIDENCES}")
    project = ensure_project(conn, project)
    ts = now()
    uid = make_uid(kind, subject, ts)
    conn.execute(
        "INSERT INTO proposals (uid,project,kind,subject,target_uid,original,final,diff_json,"
        " verdict,reasons,confidence,evidence_json,proposed_by,reviewed_by,outcome,outcome_note,"
        " created_at,decided_at,outcome_at)"
        " VALUES (?,?,?,?,?,?,'','[]','pending','',?,?,?,'','','', ?, '', '')",
        (
            uid, project, kind, subject, target_uid, original, confidence,
            json.dumps(evidence or [], ensure_ascii=False), proposed_by, ts,
        ),
    )
    entity_id = odb.upsert_entity(
        conn,
        uid=uid,
        project=project,
        kind="decision",
        subtype=kind,
        title=f"{kind}: {subject}"[:180],
        status="pending",
        owner=proposed_by,
        approval="required",
        payload={
            "confidence": confidence,
            "target_uid": target_uid,
            "evidence": evidence or [],
            "notes": notes,
        },
        source="ho learn",
    )
    conn.commit()
    return {"uid": uid, "entity_id": entity_id, "kind": kind, "subject": subject, "status": "pending"}


def get_proposal(conn: sqlite3.Connection, ref: str | int) -> dict[str, Any] | None:
    row = None
    if str(ref).isdigit():
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (int(ref),)).fetchone()
    if row is None:
        row = conn.execute("SELECT * FROM proposals WHERE uid = ?", (str(ref),)).fetchone()
    if row is None:
        # allow uid prefix (learn ids are unambiguous enough for a terminal)
        row = conn.execute(
            "SELECT * FROM proposals WHERE uid LIKE ? ORDER BY id DESC LIMIT 1", (f"{ref}%",)
        ).fetchone()
    return _as_dict(row) or None


def review(
    conn: sqlite3.Connection,
    *,
    ref: str | int,
    verdict: str,
    final: str = "",
    reason: str = "",
    reviewer: str = "",
) -> dict[str, Any]:
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {VERDICTS}")
    row = get_proposal(conn, ref)
    if not row:
        raise LookupError(f"proposal not found: {ref}")
    if row["verdict"] != "pending":
        raise ValueError(f"proposal {row['uid']} already reviewed as {row['verdict']}")
    if verdict == "edited" and not (final or "").strip():
        raise ValueError("verdict 'edited' needs the human's final text (--final FILE)")
    if verdict == "approved":
        final = row["original"]

    diff = text_diff(row["original"], final or row["original"])
    conn.execute(
        "UPDATE proposals SET final = ?, diff_json = ?, verdict = ?, reasons = ?,"
        " reviewed_by = ?, decided_at = ? WHERE id = ?",
        (
            final or row["original"],
            json.dumps(diff, ensure_ascii=False),
            verdict,
            reason,
            reviewer,
            now(),
            row["id"],
        ),
    )
    conn.execute(
        "UPDATE entities SET status = ?, notes = ?, updated_at = ? WHERE uid = ?",
        (verdict, (reason or "")[:500], now(), row["uid"]),
    )
    conn.commit()
    return {
        "uid": row["uid"],
        "verdict": verdict,
        "identical": diff["identical"],
        "added_lines": diff["added_lines"],
        "removed_lines": diff["removed_lines"],
        "changed": diff["changed"],
        "unified": diff["unified"],
    }


def record_outcome(
    conn: sqlite3.Connection, *, ref: str | int, outcome: str, note: str = ""
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise ValueError(f"outcome must be one of {[o for o in OUTCOMES if o]}")
    row = get_proposal(conn, ref)
    if not row:
        raise LookupError(f"proposal not found: {ref}")
    conn.execute(
        "UPDATE proposals SET outcome = ?, outcome_note = ?, outcome_at = ? WHERE id = ?",
        (outcome, note, now(), row["id"]),
    )
    conn.execute(
        "UPDATE entities SET status = ?, updated_at = ? WHERE uid = ?",
        (f"{row['verdict'] or 'pending'}/{outcome}", now(), row["uid"]),
    )
    conn.commit()
    return {"uid": row["uid"], "outcome": outcome}


def list_proposals(
    conn: sqlite3.Connection,
    *,
    verdict: str = "",
    kind: str = "",
    project: str = "",
    limit: int = 50,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM proposals WHERE 1=1"
    params: list[Any] = []
    if verdict:
        sql += " AND verdict = ?"
        params.append(verdict)
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if project:
        sql += " AND project = ?"
        params.append(project)
    sql += " ORDER BY id DESC LIMIT ?"
    params.append(int(limit))
    return [dict(r) for r in conn.execute(sql, params)]


def expiry_date(confidence: str, created_at: str) -> str:
    ttl = CONFIDENCE_TTL_DAYS.get(confidence, 45)
    try:
        base = datetime.strptime(created_at[:10], "%Y-%m-%d").date()
    except ValueError:
        base = date.today()
    return (base + timedelta(days=ttl)).isoformat()


def stale_hypotheses(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Hypotheses that were never reconfirmed inside their TTL — rank them down."""
    out = []
    for row in conn.execute(
        "SELECT * FROM proposals WHERE confidence IN ('hypothesis','verified') AND verdict = 'pending'"
    ):
        r = dict(row)
        exp = expiry_date(r["confidence"], r["created_at"])
        if exp < today():
            r["expired_on"] = exp
            out.append(r)
    return sorted(out, key=lambda r: r["expired_on"])


# ── rules (distilled lessons) ────────────────────────────────────────────────


def add_rule(
    conn: sqlite3.Connection,
    *,
    text: str,
    scope: str = "global",
    rationale: str = "",
    evidence: list[str] | None = None,
    status: str = "",
) -> dict[str, Any]:
    evidence = evidence or []
    # The human asserting the rule counts as the first confirmation (evidence #1),
    # so two further confirmations promote it — a rule never starts at "law".
    support = max(1, len(evidence))
    if not status:
        status = "active" if support >= RULE_PROMOTE_AT else "candidate"
    ts = now()
    uid = "rul-" + hashlib.sha256(f"{scope}::{text}".encode("utf-8")).hexdigest()[:12]
    existing = conn.execute("SELECT * FROM rules WHERE uid = ?", (uid,)).fetchone()
    if existing:
        return dict(existing)
    conn.execute(
        "INSERT INTO rules (uid,scope,text,rationale,evidence_json,counter_json,support,against,"
        " status,weight,created_at,updated_at,last_used_at)"
        " VALUES (?,?,?,?,?,'[]',?,0,?,?,?,?,'')",
        (
            uid, scope, text.strip(), rationale, json.dumps(evidence), support, status,
            float(support), ts, ts,
        ),
    )
    conn.commit()
    return {
        "uid": uid, "scope": scope, "text": text, "status": status, "support": support, "against": 0,
    }


def _reweigh(conn: sqlite3.Connection, uid: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM rules WHERE uid = ?", (uid,)).fetchone()
    if not row:
        raise LookupError(f"rule not found: {uid}")
    r = dict(row)
    status = r["status"]
    if status != "retired":
        if r["against"] >= RULE_RETIRE_MIN_AGAINST and r["against"] >= r["support"]:
            status = "retired"
        elif r["support"] >= RULE_PROMOTE_AT:
            status = "active"
    weight = float(r["support"] * 2 - r["against"] * 3)
    conn.execute(
        "UPDATE rules SET status = ?, weight = ?, updated_at = ? WHERE uid = ?",
        (status, weight, now(), uid),
    )
    conn.commit()
    return {**r, "status": status, "weight": weight}


def adjust_rule(
    conn: sqlite3.Connection, *, uid: str, delta: int = 1, evidence: str = "", note: str = ""
) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM rules WHERE uid = ?", (uid,)).fetchone()
    if not row:
        raise LookupError(f"rule not found: {uid}")
    r = dict(row)
    if delta > 0:
        support = r["support"] + delta
        against = r["against"]
        ev = _json_load(r["evidence_json"], [])
        if evidence and evidence not in ev:
            ev.append(evidence)
        conn.execute(
            "UPDATE rules SET support = ?, evidence_json = ?, updated_at = ? WHERE uid = ?",
            (support, json.dumps(ev), now(), uid),
        )
    else:
        against = r["against"] + abs(delta)
        cnt = _json_load(r["counter_json"], [])
        if evidence and evidence not in cnt:
            cnt.append(evidence)
        conn.execute(
            "UPDATE rules SET against = ?, counter_json = ?, updated_at = ? WHERE uid = ?",
            (against, json.dumps(cnt), now(), uid),
        )
    out = _reweigh(conn, uid)
    return {**out, "note": note}


def active_rules(
    conn: sqlite3.Connection, *, project: str = "", include_candidates: bool = False
) -> list[dict[str, Any]]:
    statuses = ("active", "candidate") if include_candidates else ("active",)
    marks = ",".join("?" for _ in statuses)
    sql = f"SELECT * FROM rules WHERE status IN ({marks})"
    params: list[Any] = list(statuses)
    if project:
        sql += " AND (scope = 'global' OR scope = ? OR scope = ?)"
        params += [f"project:{project}", f"contact:{project}"]
    sql += " ORDER BY weight DESC, support DESC, id ASC"
    return [dict(r) for r in conn.execute(sql, params)]


def rules_prompt(conn: sqlite3.Connection, *, project: str = "", limit: int = 12) -> str:
    """Compact block to inject before scoring/pitching. Empty string when nothing is learned yet."""
    rules = [r for r in active_rules(conn, project=project) if r["support"] > 0][:limit]
    if not rules:
        return ""
    lines = [
        "LEARNED RULES — distilled from human review of your own proposals.",
        "They are not preferences of the moment: each shows how often it was confirmed (✓) / contradicted (✗).",
        "Obey a rule unless the specific source contradicts it; if it does, say so explicitly.",
    ]
    for r in rules:
        scope = "" if r["scope"] == "global" else f" [{r['scope']}]"
        lines.append(f"- (✓{r['support']} ✗{r['against']}){scope} {r['text']}")
    return "\n".join(lines)


# ── calibration ──────────────────────────────────────────────────────────────


def _rate(part: int, total: int) -> float:
    return round(part / total, 3) if total else 0.0


def calibrate(conn: sqlite3.Connection, homeoffice_db: str = "") -> dict[str, Any]:
    rows = [dict(r) for r in conn.execute("SELECT * FROM proposals")]
    reviewed = [r for r in rows if r["verdict"] != "pending"]
    pending = [r for r in rows if r["verdict"] == "pending"]

    counts = Counter(r["verdict"] for r in rows)
    correction_rate = _rate(
        sum(1 for r in reviewed if r["verdict"] == "edited"), len(reviewed)
    )
    rejection_rate = _rate(
        sum(1 for r in reviewed if r["verdict"] == "rejected"), len(reviewed)
    )
    clean_rate = _rate(sum(1 for r in reviewed if r["verdict"] == "approved"), len(reviewed))

    by_kind: dict[str, Any] = {}
    by_project: dict[str, Any] = {}
    for dim, key, out in (("kind", "kind", by_kind), ("project", "project", by_project)):
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in rows:
            groups[r[key] or "-"].append(r)
        for name, grp in groups.items():
            rev = [r for r in grp if r["verdict"] != "pending"]
            out[name] = {
                "total": len(grp),
                "reviewed": len(rev),
                "approved": sum(1 for r in rev if r["verdict"] == "approved"),
                "edited": sum(1 for r in rev if r["verdict"] == "edited"),
                "rejected": sum(1 for r in rev if r["verdict"] == "rejected"),
                "correction_rate": _rate(sum(1 for r in rev if r["verdict"] == "edited"), len(rev)),
                "clean_rate": _rate(sum(1 for r in rev if r["verdict"] == "approved"), len(rev)),
            }

    # outcome rates, split by the confidence label the office claimed
    outcomes: Counter[str] = Counter()
    by_conf: dict[str, Any] = defaultdict(lambda: {"total": 0, "positive": 0})
    with_outcome = [r for r in rows if r["outcome"]]
    for r in with_outcome:
        outcomes[r["outcome"]] += 1
        bucket = by_conf[r["confidence"]]
        bucket["total"] += 1
        if r["outcome"] in ("replied", "booked"):
            bucket["positive"] += 1
    for c, b in by_conf.items():
        b["positive_rate"] = _rate(b["positive"], b["total"])

    # most frequent human edits -> shows what to stop doing
    sig: Counter[str] = Counter()
    for r in reviewed:
        if r["verdict"] != "edited":
            continue
        diff = _json_load(r["diff_json"], {})
        for phrase in (diff.get("removed_phrases") or [])[:6]:
            sig["QUITA: " + phrase] += 1
        for phrase in (diff.get("added_phrases") or [])[:6]:
            sig["AÑADE: " + phrase] += 1

    sources = {
        "total": 0,
        "ok": 0,
        "dns_fail": 0,
        "http_error": 0,
        "tls_error": 0,
        "empty": 0,
    }
    for r in conn.execute("SELECT verdict, COUNT(*) n FROM source_checks GROUP BY verdict"):
        v, n = r["verdict"], r["n"]
        sources["total"] += n
        if v == "ok":
            sources["ok"] += n
        elif v == "dns_fail":
            sources["dns_fail"] += n
        elif v == "tls_error":
            sources["tls_error"] += n
        elif v == "empty":
            sources["empty"] += n
        else:
            sources["http_error"] += n

    return {
        "generated_at": now(),
        "proposals": {
            "total": len(rows),
            "pending": len(pending),
            "reviewed": len(reviewed),
            "approved": counts.get("approved", 0),
            "edited": counts.get("edited", 0),
            "rejected": counts.get("rejected", 0),
            "expired": counts.get("expired", 0),
            "clean_rate": clean_rate,
            "correction_rate": correction_rate,
            "rejection_rate": rejection_rate,
        },
        "by_kind": by_kind,
        "by_project": by_project,
        "outcomes": {"counts": dict(outcomes), "by_confidence": dict(by_conf)},
        "edit_signatures": [{"phrase": p, "count": n} for p, n in sig.most_common(20)],
        "sources": sources,
        "items_signals": item_signals(homeoffice_db) if homeoffice_db else {},
        "stale_hypotheses": len(stale_hypotheses(conn)),
        "rules": dict(
            (s, n) for s, n in conn.execute("SELECT status, COUNT(*) FROM rules GROUP BY status")
        ),
    }


def item_signals(homeoffice_db: str) -> dict[str, Any]:
    """Read-only yield of each collector source from the *review* the human already did."""
    path = Path(homeoffice_db)
    if not path.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    except sqlite3.Error:
        return {}
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT desk, source, user_state, COUNT(*) n FROM items GROUP BY desk, source, user_state"
        ).fetchall()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    per_source: dict[tuple[str, str], Counter[str]] = defaultdict(Counter)
    for r in rows:
        per_source[(r["desk"], r["source"])][r["user_state"]] += r["n"]

    out = []
    for (desk, source), c in sorted(per_source.items()):
        useful = c["approved"] + c["applied"] + c["starred"]
        reviewed = useful + c["dismissed"]
        out.append(
            {
                "desk": desk,
                "source": source,
                "total": sum(c.values()),
                "reviewed": reviewed,
                "useful": useful,
                "dismissed": c["dismissed"],
                "new": c["new"],
                "yield": _rate(useful, reviewed),
            }
        )
    return {"by_source": out}


# ── distillation: turn repeated human edits into candidate rules ─────────────


def distill(conn: sqlite3.Connection, *, min_support: int = 2) -> list[dict[str, Any]]:
    """Find edits the human repeats, and record them as candidate rules."""
    reviewed = [
        dict(r)
        for r in conn.execute("SELECT * FROM proposals WHERE verdict = 'edited' ORDER BY id")
    ]
    support: dict[str, set[str]] = defaultdict(set)
    for r in reviewed:
        diff = _json_load(r["diff_json"], {})
        for phrase in (diff.get("removed_phrases") or [])[:8]:
            if len(phrase.split()) >= 3:
                support["QUITA: " + phrase].add(r["uid"])
        for phrase in (diff.get("added_phrases") or [])[:8]:
            if len(phrase.split()) >= 3:
                support["AÑADE: " + phrase].add(r["uid"])

    existing = {r["text"].lower() for r in conn.execute("SELECT text FROM rules")}
    created = []
    for phrase, uids in sorted(support.items(), key=lambda kv: -len(kv[1])):
        if len(uids) < min_support:
            continue
        label, _, inner = phrase.partition(": ")
        verb = "Evita" if label == "QUITA" else "Incluye siempre"
        text = f'{verb}: "{inner}" (corregido por el humano en {len(uids)} propuestas).'
        if text.lower() in existing:
            continue
        out = add_rule(
            conn,
            text=text,
            scope="global",
            rationale="destilado de correcciones repetidas del humano",
            evidence=sorted(uids),
        )
        created.append(out)
        existing.add(text.lower())
    return created


# ── source guard: a domain that does not resolve is not a lead ───────────────


def check_source(url: str, timeout: int = 12) -> dict[str, Any]:
    from urllib.parse import urlparse

    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = parsed.hostname or ""
    result: dict[str, Any] = {
        "url": url,
        "host": host,
        "verdict": "ok",
        "detail": "",
        "status": 0,
        "content_len": 0,
        "final_url": url,
        "checked_at": now(),
    }
    if not host:
        result.update(verdict="dns_fail", detail="no hostname in URL")
        return result
    try:
        socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        result.update(verdict="dns_fail", detail=str(exc))
        return result
    except OSError as exc:
        result.update(verdict="dns_fail", detail=str(exc))
        return result

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "homeoffice-learn/1.0 (source verification)",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(200_000)
            result["status"] = getattr(resp, "status", 200)
            result["final_url"] = resp.geturl()
            result["content_type"] = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        result.update(verdict="http_error", status=exc.code, detail=f"HTTP {exc.code}")
        return result
    except ssl.SSLError as exc:
        result.update(verdict="tls_error", detail=str(exc))
        return result
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        verdict = "tls_error" if "SSL" in str(reason).upper() or "CERTIFICATE" in str(reason).upper() else "http_error"
        result.update(verdict=verdict, detail=str(reason))
        return result

    text = body.decode("utf-8", "replace")
    visible = re.sub(r"<[^>]+>", " ", text)
    visible = re.sub(r"\s+", " ", visible).strip()
    result["content_len"] = len(visible)
    if len(visible) < 200:
        result.update(verdict="empty", detail=f"only {len(visible)} visible chars")
    return result


def record_source_check(conn: sqlite3.Connection, check: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO source_checks (url, verdict, detail, content_len, checked_at)"
        " VALUES (?,?,?,?,?)"
        " ON CONFLICT(url) DO UPDATE SET verdict=excluded.verdict, detail=excluded.detail,"
        " content_len=excluded.content_len, checked_at=excluded.checked_at",
        (
            check["url"],
            check["verdict"],
            check.get("detail", ""),
            int(check.get("content_len", 0)),
            check["checked_at"],
        ),
    )
    conn.commit()


_CANDIDATE_LINE = re.compile(r"^-\s+(https?://\S+)")


def parse_sources_md(path: Path) -> dict[str, list[dict[str, Any]]]:
    """Split SOURCES.md into its Active / Candidates / Rejected sections."""
    sections: dict[str, list[dict[str, Any]]] = {"active": [], "candidates": [], "rejected": []}
    current = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        low = line.strip().lower()
        if low.startswith("## active"):
            current = "active"
            continue
        if low.startswith("## candidate"):
            current = "candidates"
            continue
        if low.startswith("## rejected"):
            current = "rejected"
            continue
        if low.startswith("## "):
            current = ""
            continue
        m = _CANDIDATE_LINE.match(line.strip())
        if m and current:
            sections[current].append({"line": line, "url": m.group(1).rstrip("·,;")})
    return sections


def audit_sources(
    conn: sqlite3.Connection, md_path: Path, *, fix: bool = False, timeout: int = 12
) -> dict[str, Any]:
    """Verify every candidate URL in SOURCES.md; never trust an unverified domain."""
    sections = parse_sources_md(md_path)
    checked = []
    for cand in sections["candidates"]:
        chk = check_source(cand["url"], timeout=timeout)
        record_source_check(conn, chk)
        checked.append({**chk, "line": cand["line"]})
    bad = [c for c in checked if c["verdict"] != "ok"]
    report = {
        "path": str(md_path),
        "checked": len(checked),
        "ok": len(checked) - len(bad),
        "failed": [
            {"url": c["url"], "verdict": c["verdict"], "detail": c.get("detail", "")} for c in bad
        ],
    }
    if fix and bad:
        report["written"] = _rewrite_sources(md_path, sections, checked)
    return report


def _rewrite_sources(
    md_path: Path, sections: dict[str, list[dict[str, Any]]], checked: list[dict[str, Any]]
) -> str:
    text = md_path.read_text(encoding="utf-8")
    backup = md_path.with_suffix(md_path.suffix + ".bak")
    backup.write_text(text, encoding="utf-8")

    failing = {c["url"] for c in checked if c["verdict"] != "ok"}
    # A URL already recorded under Active/Rejected is history: never duplicate it.
    already = {c["url"] for s in ("active", "rejected") for c in sections.get(s, [])}
    lines = text.splitlines()
    out: list[str] = []
    for line in lines:
        m = _CANDIDATE_LINE.match(line.strip())
        if m and m.group(1).rstrip("·,;") in failing:
            continue
        out.append(line)

    rejected_block = ["", f"### Auto-rejected by `ho learn source audit` — {today()}", ""]
    for c in checked:
        if c["verdict"] == "ok" or c["url"] in already:
            continue
        rejected_block.append(
            f"- {c['url']} · verdict: {c['verdict']} · measured: {c.get('detail', '')} · "
            f"checked {c['checked_at'][:10]} — did not verify, never propose it again."
        )
    rejected_block.append("")
    if len(rejected_block) == 4:  # nothing new to record
        md_path.write_text("\n".join(out) + "\n", encoding="utf-8")
        return str(backup)
    # append the failures at the END of the existing Rejected section (or create one)
    idx = next((i for i, ln in enumerate(out) if ln.strip().lower().startswith("## rejected")), -1)
    if idx >= 0:
        end = next(
            (j for j in range(idx + 1, len(out)) if out[j].strip().startswith("## ")), len(out)
        )
        out[end:end] = rejected_block
    else:
        out.extend(rejected_block)
    md_path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return str(backup)


# ── markdown mirrors (views, regenerated from the DB) ────────────────────────


def learning_dir(cfg: dict[str, Any]) -> Path:
    brain = cfg.get("brain_shared_dir") or ""
    if brain:
        d = Path(brain) / "HOMEOFFICE" / "learning"
    else:
        d = Path(cfg.get("output_dir") or "data/output") / "learning"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _proposal_block(r: dict[str, Any]) -> list[str]:
    diff = _json_load(r["diff_json"], {})
    out = [f"### `{r['uid']}` · {r['kind']} · {r['subject']}", ""]
    meta = [
        f"project `{r['project']}`",
        f"verdict **{r['verdict']}**",
        f"confidence `{r['confidence']}`",
        f"proposed {r['created_at'][:16]} by `{r['proposed_by']}`",
    ]
    if r["reviewed_by"]:
        meta.append(f"reviewed by `{r['reviewed_by']}`")
    if r["outcome"]:
        meta.append(f"outcome **{r['outcome']}**")
    out.append("- " + " · ".join(meta))
    if r["reasons"]:
        out.append(f"- why: {r['reasons']}")
    if r["outcome_note"]:
        out.append(f"- outcome note: {r['outcome_note']}")
    if r["verdict"] == "edited" and diff.get("unified"):
        out += ["", "```diff", diff["unified"][:6000], "```"]
    out.append("")
    return out


def write_ledger(cfg: dict[str, Any], conn: sqlite3.Connection, limit: int = 120) -> Path:
    rows = [dict(r) for r in conn.execute("SELECT * FROM proposals ORDER BY id DESC LIMIT ?", (limit,))]
    path = learning_dir(cfg) / "LEDGER.md"
    lines = [
        "# Decision Ledger — what the office proposed, what the human sent, what happened",
        "",
        "_Generated by `ho learn digest` from `office.db` (`proposals`). Append-only in spirit:",
        "never hand-edit — the database is the truth and this file is a view of it._",
        "",
        f"_Regenerated {now()} · {len(rows)} most recent entries_",
        "",
        "## Index",
        "",
        "| # | uid | kind | subject | project | verdict | confidence | outcome |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in rows:
        lines.append(
            f"| {r['id']} | `{r['uid']}` | {r['kind']} | {r['subject'][:60]} | {r['project']} | "
            f"{r['verdict']} | {r['confidence']} | {r['outcome'] or '—'} |"
        )
    lines += ["", "## Entries", ""]
    for r in rows:
        lines += _proposal_block(r)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_lessons(cfg: dict[str, Any], conn: sqlite3.Connection) -> Path:
    rules = [dict(r) for r in conn.execute("SELECT * FROM rules ORDER BY status, weight DESC, id")]
    path = learning_dir(cfg) / "LESSONS.md"
    lines = [
        "# LESSONS — what the office has learned (and how strongly)",
        "",
        "_Generated by `ho learn digest` from the `rules` table. Each rule carries its evidence:_",
        "✓ confirmed by the human, ✗ contradicted. It becomes `active` at 3 confirmations and is",
        "**retired** when contradictions match confirmations (min 2). A rule seen once is a note,_",
        "not a law — that is the guard against the office inventing its own folklore._",
        "",
        f"_Regenerated {now()} · active: "
        f"{sum(1 for r in rules if r['status'] == 'active')} · candidates: "
        f"{sum(1 for r in rules if r['status'] == 'candidate')} · retired: "
        f"{sum(1 for r in rules if r['status'] == 'retired')}_",
        "",
    ]
    for status, title in (
        ("active", "## Active (obey)"),
        ("candidate", "## Candidates (waiting for the 3rd confirmation)"),
        ("retired", "## Retired (contradicted — do not use)"),
    ):
        group = [r for r in rules if r["status"] == status]
        if not group:
            continue
        lines += [title, ""]
        for r in group:
            scope = "" if r["scope"] == "global" else f" `{r['scope']}`"
            lines.append(f"- **✓{r['support']} ✗{r['against']}**{scope} {r['text']}")
            if r["rationale"]:
                lines.append(f"  - rationale: {r['rationale']}")
            ev = _json_load(r["evidence_json"], [])
            if ev:
                lines.append("  - evidence: " + ", ".join(f"`{u}`" for u in ev[:8]))
        lines.append("")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_calibration(cfg: dict[str, Any], conn: sqlite3.Connection, ho_db: str = "") -> Path:
    cal = calibrate(conn, ho_db)
    p = cal["proposals"]
    path = learning_dir(cfg) / "CALIBRATION.md"
    lines = [
        "# Calibration — is the office actually getting better?",
        "",
        "_Generated by `ho learn digest`. Two questions only: does the human stop correcting",
        "us, and do the things we call `verified` actually reply more often than `hypothesis`?_",
        "",
        f"_Regenerated {cal['generated_at']}_",
        "",
        "## Headline",
        "",
        f"- Proposals: **{p['total']}** · pending **{p['pending']}** · reviewed **{p['reviewed']}**",
        f"- Sent without correction (`clean_rate`): **{p['clean_rate']:.0%}**  ← the number to move",
        f"- Human had to edit (`correction_rate`): **{p['correction_rate']:.0%}**",
        f"- Rejected outright: **{p['rejection_rate']:.0%}**",
        f"- Hypotheses past their TTL: **{cal['stale_hypotheses']}**",
        "",
        "## By kind",
        "",
        "| kind | total | reviewed | approved | edited | rejected | correction |",
        "|---|---|---|---|---|---|---|",
    ]
    for k, v in sorted(cal["by_kind"].items()):
        lines.append(
            f"| {k} | {v['total']} | {v['reviewed']} | {v['approved']} | {v['edited']} | "
            f"{v['rejected']} | {v['correction_rate']:.0%} |"
        )
    lines += ["", "## By project", "", "| project | total | reviewed | correction | clean |", "|---|---|---|---|---|"]
    for k, v in sorted(cal["by_project"].items()):
        lines.append(
            f"| {k} | {v['total']} | {v['reviewed']} | {v['correction_rate']:.0%} | {v['clean_rate']:.0%} |"
        )

    oc = cal["outcomes"]
    lines += ["", "## Outcomes (the only ground truth)", ""]
    if oc["counts"]:
        lines.append("| outcome | n |")
        lines.append("|---|---|")
        for k, v in sorted(oc["counts"].items()):
            lines.append(f"| {k} | {v} |")
        lines += ["", "| confidence claimed | with outcome | positive (replied/booked) | rate |", "|---|---|---|---|"]
        for k, v in sorted(oc["by_confidence"].items()):
            lines.append(f"| {k} | {v['total']} | {v['positive']} | {v['positive_rate']:.0%} |")
        lines += [
            "",
            "_If `corroborated` does not beat `hypothesis` here, the labels are decoration._",
        ]
    else:
        lines.append("_No outcomes recorded yet — `ho learn outcome <id> --result replied|silence|declined|booked`._")

    lines += ["", "## What the human keeps changing", ""]
    if cal["edit_signatures"]:
        lines.append("Phrases deleted/inserted most often when reviewing (candidates for rules):")
        lines.append("")
        for s in cal["edit_signatures"][:12]:
            lines.append(f"- {s['count']}× {s['phrase']}")
    else:
        lines.append("_No edits recorded yet._")

    lines += ["", "## Sources (a domain that does not resolve is not a lead)", ""]
    s = cal["sources"]
    lines.append(
        f"- checked **{s['total']}** · ok {s['ok']} · DNS-fail **{s['dns_fail']}** · "
        f"http-error {s['http_error']} · tls {s['tls_error']} · empty {s['empty']}"
    )

    sig = cal.get("items_signals") or {}
    if sig.get("by_source"):
        lines += ["", "## Source yield (from signals the human already gave)", "", "| desk | source | reviewed | useful | yield |", "|---|---|---|---|---|"]
        for row in sorted(sig["by_source"], key=lambda r: -r["yield"])[:15]:
            lines.append(
                f"| {row['desk']} | `{row['source']}` | {row['reviewed']} | {row['useful']} | {row['yield']:.0%} |"
            )
        lines.append("")
        lines.append("_A source with yield 0 and >10 dismissals is noise: demote it in `SOURCES.md`._")

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def write_questions(cfg: dict[str, Any], conn: sqlite3.Connection, limit: int = 5) -> Path:
    """The weekly prompt: the secretary asks instead of guessing."""
    pending = list_proposals(conn, verdict="pending", limit=limit)
    rules = [r for r in active_rules(conn, include_candidates=True) if r["status"] == "candidate"]
    stale = stale_hypotheses(conn)[:limit]
    path = learning_dir(cfg) / f"QUESTIONS-{today()}.md"
    lines = [
        f"# Preguntas del HomeOffice — {today()}",
        "",
        "_Tres respuestas tuyas valen más que mil leads nuevos. Contesta en una línea cada una;_",
        "_el agente las convierte en `ho learn review` / `ho learn rule`._",
        "",
    ]
    if pending:
        lines += ["## 1. Propuestas esperando veredicto", ""]
        for r in pending:
            lines.append(f"- `{r['uid']}` · {r['kind']} · **{r['subject']}** (confianza {r['confidence']})")
            lines.append(f"  - ¿aprobada tal cual, editada, o rechazada? `ho learn review {r['uid']} --verdict ...`")
        lines.append("")
    if rules:
        lines += ["## 2. Candidatas a regla (2 confirmaciones, falta la tercera)", ""]
        for r in rules:
            lines.append(f"- `{r['uid']}` ✓{r['support']} ✗{r['against']} — {r['text']}")
            lines.append(f"  - ¿confirmas? `ho learn rule support {r['uid']}` · ¿no? `ho learn rule against {r['uid']}`")
        lines.append("")
    if stale:
        lines += ["## 3. Hipótesis caducadas (ya no podemos afirmarlas)", ""]
        for r in stale:
            lines.append(f"- `{r['uid']}` {r['kind']} · {r['subject']} — caducó el {r['expired_on']}")
        lines.append("")
    if not (pending or rules or stale):
        lines += ["_Nada pendiente: el bucle está al día._", ""]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


# ── backfill: the signals that already exist ─────────────────────────────────

_STATE_TO_VERDICT = {
    "approved": "approved",
    "applied": "approved",
    "starred": "approved",
    "dismissed": "rejected",
}


def import_signals(conn: sqlite3.Connection, homeoffice_db: str, *, limit: int = 400) -> dict[str, Any]:
    """Turn `items.user_state` (the review the human already did) into ledger entries.

    This is the cheapest possible training set: months of `dismissed` / `approved`
    that until now only lived as a flag on a row and taught nothing.
    """
    path = Path(homeoffice_db)
    if not path.exists():
        return {"imported": 0, "error": f"no such db: {homeoffice_db}"}
    src = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10)
    src.row_factory = sqlite3.Row
    try:
        rows = src.execute(
            "SELECT uid, desk, source, title, url, ai_summary, ai_score, user_state,"
            " created_at FROM items WHERE user_state IN ('approved','applied','starred','dismissed')"
            " ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    finally:
        src.close()

    imported = 0
    skipped = 0
    for r in rows:
        verdict = _STATE_TO_VERDICT.get(r["user_state"])
        if not verdict:
            continue
        project = {"academic": "afam", "agency": "bteb", "mail": "personal"}.get(r["desk"], DEFAULT_PROJECT)
        text = (r["ai_summary"] or "").strip() or r["title"]
        uid = "his-" + hashlib.sha256(f"{r['uid']}::{verdict}".encode()).hexdigest()[:12]
        if conn.execute("SELECT 1 FROM proposals WHERE uid = ?", (uid,)).fetchone():
            skipped += 1
            continue
        project = ensure_project(conn, project)
        ts = r["created_at"] or now()
        original = f"{r['title']}\n\n{text}\n\n{r['url']}"
        conn.execute(
            "INSERT INTO proposals (uid,project,kind,subject,target_uid,original,final,diff_json,"
            " verdict,reasons,confidence,evidence_json,proposed_by,reviewed_by,outcome,outcome_note,"
            " created_at,decided_at,outcome_at)"
            " VALUES (?,?,?,?,?,?,?,'[]',?,?,?,'[]','ho (import)','signal-import','','', ?, ?, '')",
            (
                uid, project, "lead", r["title"][:120], r["uid"], original, original, verdict,
                f"imported from items.user_state={r['user_state']}", "hypothesis", ts, ts,
            ),
        )
        imported += 1
    conn.commit()
    return {"imported": imported, "skipped": skipped, "scanned": len(rows)}


# ── CLI ──────────────────────────────────────────────────────────────────────


def _read(path_or_dash: str) -> str:
    if path_or_dash in ("-", ""):
        return sys.stdin.read()
    return Path(path_or_dash).expanduser().read_text(encoding="utf-8")


def cmd_learn(cfg: dict[str, Any], args: Any) -> int:
    sub = getattr(args, "learn_cmd", None) or "status"
    as_json = bool(getattr(args, "json", False))
    conn = odb.connect(odb.db_path(cfg))
    homeoffice_db = cfg.get("db_path", "")
    try:
        if sub == "propose":
            res = propose(
                conn,
                kind=args.kind,
                subject=args.subject,
                original=_read(args.from_file),
                project=getattr(args, "project", DEFAULT_PROJECT) or DEFAULT_PROJECT,
                target_uid=getattr(args, "target", "") or "",
                confidence=getattr(args, "confidence", "hypothesis"),
                proposed_by=getattr(args, "by", "ho"),
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"propuesta registrada: {res['uid']} ({res['kind']} · confianza {args.confidence})")
                print(f"siguiente paso humano: ho learn review {res['uid']} --verdict approved|edited|rejected")
            return 0

        if sub == "review":
            final = _read(args.final) if getattr(args, "final", "") else ""
            res = review(
                conn,
                ref=args.ref,
                verdict=args.verdict,
                final=final,
                reason=getattr(args, "reason", "") or "",
                reviewer=getattr(args, "reviewer", "") or "",
            )
            if as_json:
                print(json.dumps(res, indent=2, ensure_ascii=False))
            else:
                print(f"{res['uid']}: {res['verdict']}")
                if res["verdict"] == "edited":
                    print(f"  +{res['added_lines']} / -{res['removed_lines']} líneas frente a la propuesta")
                    for c in res["changed"][:12]:
                        print(f"  {c['tag']} {c['text'][:100]}")
                print("  el diff queda en el ledger — esto es lo que entrena a la secretaría")
            return 0

        if sub == "outcome":
            res = record_outcome(conn, ref=args.ref, outcome=args.result, note=args.note or "")
            print(json.dumps(res, indent=2, ensure_ascii=False) if as_json else
                  f"{res['uid']}: outcome = {res['outcome']}")
            return 0

        if sub in ("ls", "list"):
            rows = list_proposals(
                conn,
                verdict=getattr(args, "verdict", "") or "",
                kind=getattr(args, "kind", "") or "",
                project=getattr(args, "project", "") or "",
                limit=getattr(args, "limit", 50),
            )
            if as_json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
                return 0
            if not rows:
                print("(sin propuestas en el ledger)")
                return 0
            for r in rows:
                print(
                    f"#{r['id']:<4} {r['uid']}  {r['verdict']:<9} {r['confidence']:<12} "
                    f"{r['kind']:<6} {r['project']:<8} {r['subject'][:56]}"
                )
            return 0

        if sub == "show":
            r = get_proposal(conn, args.ref)
            if not r:
                print(f"no encontrada: {args.ref}", file=sys.stderr)
                return 1
            diff = _json_load(r["diff_json"], {})
            if as_json:
                print(json.dumps({**r, "diff": diff}, indent=2, ensure_ascii=False))
                return 0
            for line in _proposal_block(r):
                print(line)
            if r["verdict"] == "pending":
                print("--- propuesta original ---")
                print(r["original"][:4000])
            return 0

        if sub == "rules":
            project = getattr(args, "project", "") or ""
            if getattr(args, "prompt", False):
                block = rules_prompt(conn, project=project)
                print(block or "")
                return 0
            rules = active_rules(conn, project=project, include_candidates=True)
            if as_json:
                print(json.dumps(rules, indent=2, ensure_ascii=False))
                return 0
            if not rules:
                print("(sin reglas aprendidas todavía)")
                return 0
            for r in rules:
                mark = {"active": "✓", "candidate": "?", "retired": "✗"}.get(r["status"], "·")
                scope = "" if r["scope"] == "global" else f" [{r['scope']}]"
                print(f"{mark} {r['uid']}{scope} ✓{r['support']} ✗{r['against']} — {r['text']}")
            return 0

        if sub == "rule":
            action = getattr(args, "rule_cmd", None)
            if action == "add":
                res = add_rule(
                    conn,
                    text=args.text,
                    scope=args.scope or "global",
                    rationale=args.rationale or "",
                    status="active" if getattr(args, "active", False) else "",
                )
                print(json.dumps(res, indent=2, ensure_ascii=False) if as_json else
                      f"{res['uid']} [{res['status']}] {res['text']}")
                return 0
            if action in ("support", "against"):
                res = adjust_rule(
                    conn,
                    uid=args.uid,
                    delta=1 if action == "support" else -1,
                    evidence=getattr(args, "evidence", "") or "",
                )
                print(json.dumps(res, indent=2, ensure_ascii=False) if as_json else
                      f"{res['uid']} → {res['status']} (✓{res['support']} ✗{res['against']})")
                return 0
            if action == "retire":
                res = adjust_rule(conn, uid=args.uid, delta=-99, evidence="retired by human")
                print(json.dumps(res, indent=2, ensure_ascii=False) if as_json else
                      f"{res['uid']} retirada")
                return 0
            print("uso: ho learn rule add|support|against|retire ...", file=sys.stderr)
            return 2

        if sub == "distill":
            created = distill(conn, min_support=getattr(args, "min_support", 2))
            if as_json:
                print(json.dumps(created, indent=2, ensure_ascii=False))
            elif not created:
                print("(sin correcciones repetidas suficientes para destilar reglas)")
            else:
                for r in created:
                    print(f"{r['uid']} [{r['status']}] {r['text']}")
            return 0

        if sub == "calibrate":
            cal = calibrate(conn, homeoffice_db)
            if as_json:
                print(json.dumps(cal, indent=2, ensure_ascii=False))
                return 0
            p = cal["proposals"]
            print(f"propuestas {p['total']} · pendientes {p['pending']} · revisadas {p['reviewed']}")
            print(f"sin corrección {p['clean_rate']:.0%} · corregidas {p['correction_rate']:.0%} · "
                  f"rechazadas {p['rejection_rate']:.0%}")
            if cal["by_kind"]:
                print("\npor tipo:")
                for k, v in sorted(cal["by_kind"].items()):
                    print(f"  {k:<7} rev {v['reviewed']:<3} corr {v['correction_rate']:.0%}")
            if cal["sources"]["total"]:
                s = cal["sources"]
                print(f"\nfuentes: {s['total']} comprobadas · dns_fail {s['dns_fail']} · ok {s['ok']}")
            if cal["stale_hypotheses"]:
                print(f"hipótesis caducadas: {cal['stale_hypotheses']}")
            print("\ndetalle: SHARED/HOMEOFFICE/learning/CALIBRATION.md (ho learn digest)")
            return 0

        if sub == "digest":
            paths = [
                write_ledger(cfg, conn),
                write_lessons(cfg, conn),
                write_calibration(cfg, conn, homeoffice_db),
                write_questions(cfg, conn),
            ]
            out = {"written": [str(p) for p in paths]}
            if as_json:
                print(json.dumps(out, indent=2))
            else:
                for p in paths:
                    print(f"escrito: {p}")
            return 0

        if sub == "source":
            action = getattr(args, "source_cmd", None)
            if action == "check":
                chk = check_source(args.url, timeout=getattr(args, "timeout", 12))
                record_source_check(conn, chk)
                if as_json:
                    print(json.dumps(chk, indent=2, ensure_ascii=False))
                else:
                    print(f"{chk['verdict']:<11} {chk['url']} — {chk.get('detail') or 'ok'} "
                          f"({chk.get('content_len', 0)} chars)")
                if chk["verdict"] != "ok":
                    print("NO proponer como candidata: esto no existe o no responde.", file=sys.stderr)
                    return 1
                return 0
            if action == "audit":
                md = Path(args.file).expanduser()
                if not md.exists():
                    print(f"no existe: {md}", file=sys.stderr)
                    return 1
                rep = audit_sources(conn, md, fix=bool(args.fix), timeout=getattr(args, "timeout", 12))
                if as_json:
                    print(json.dumps(rep, indent=2, ensure_ascii=False))
                else:
                    print(f"{rep['path']}: {rep['checked']} candidatas · ok {rep['ok']} · fallan {len(rep['failed'])}")
                    for f in rep["failed"]:
                        print(f"  ✗ {f['url']} — {f['verdict']} {f['detail']}")
                    if rep.get("written"):
                        print(f"SOURCES.md corregido (backup: {rep['written']})")
                return 0 if not rep["failed"] else 1
            print("uso: ho learn source check <url> | audit <SOURCES.md> [--fix]", file=sys.stderr)
            return 2

        if sub == "import":
            res = import_signals(conn, homeoffice_db, limit=getattr(args, "limit", 400))
            print(json.dumps(res, indent=2, ensure_ascii=False) if as_json else
                  f"importadas {res.get('imported', 0)} señales (omitidas {res.get('skipped', 0)})")
            return 0

        if sub == "stale":
            rows = stale_hypotheses(conn)
            if as_json:
                print(json.dumps(rows, indent=2, ensure_ascii=False))
                return 0
            if not rows:
                print("(ninguna hipótesis caducada)")
                return 0
            for r in rows:
                print(f"{r['uid']} {r['kind']:<6} caducó {r['expired_on']} · {r['subject'][:60]}")
            return 0

        if sub == "status":
            cal = calibrate(conn, homeoffice_db)
            rules = dict((s, n) for s, n in conn.execute("SELECT status, COUNT(*) FROM rules GROUP BY status"))
            out = {"proposals": cal["proposals"], "rules": rules, "sources": cal["sources"]}
            if as_json:
                print(json.dumps(out, indent=2, ensure_ascii=False))
            else:
                p = cal["proposals"]
                print(f"ledger: {p['total']} propuestas ({p['pending']} pendientes) · "
                      f"sin corrección {p['clean_rate']:.0%}")
                print(f"reglas: {rules.get('active', 0)} activas · {rules.get('candidate', 0)} candidatas · "
                      f"{rules.get('retired', 0)} retiradas")
                s = cal["sources"]
                print(
                    f"fuentes: {s['total']} comprobadas · {s['ok']} ok · "
                    f"{s['total'] - s['ok']} no verificables "
                    f"(dns {s['dns_fail']} · http {s['http_error']} · tls {s['tls_error']} · vacías {s['empty']})"
                )
            return 0

        print("uso: ho learn status|propose|review|outcome|ls|show|rules|rule|distill|"
              "calibrate|digest|source|import|stale", file=sys.stderr)
        return 2
    finally:
        conn.close()
