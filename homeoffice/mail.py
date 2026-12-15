"""MAIL — read-only Gmail triage that feeds the same `items` table as the desks.

Why this shape: the cockpit already renders, searches, sorts, scores, stars,
dismisses and previews `items`. Mail threads therefore become rows with
``desk="mail"`` instead of a second store and a second window.

Hard contract:
  - READ-ONLY Gmail access (`gmail.readonly` via `gws`). Never send, label,
    archive or delete. No calendar writes.
  - Only one `gws` process at a time: concurrent calls race the OAuth token
    refresh and can clobber the local credential store (2026-12-12 incident).
  - Full metadata stays machine-local in the mail state dir (0700/0600).
    Only sender/subject/snippet/deadline land in the local SQLite DB.
  - Noise is counted, never stored — it must not pollute the item list.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from pathlib import Path
from typing import Any

from .db import Database

CACHE_VERSION = "v2"

# ── identity ────────────────────────────────────────────────────────────────
SELF_EMAILS = {
    "owner@example.com",
    "management@example.com",
    "info@example.com",
    "other@example.com",
    "contact@example.com",
}
SELF_LOCAL_RE = re.compile(r"^(?:owner|homeoffice|alex(?:\.?example)?)", re.I)

# ── noise detection ─────────────────────────────────────────────────────────
NOISE_LOCAL_RE = re.compile(
    r"(?:^|[\._-])(?:no-?reply|donotreply|do-not-reply|mailer-daemon|postmaster|"
    r"bounce[s]?|notifications?|auto-?confirm|automated|system|daemon|robot|"
    r"newsletters?|marketing|billing|invoices?|receipts?|orders?|shipping|"
    r"tracking|account-security|verify|alerts?|calendar-notification)(?:$|[\._+-])"
    r"|^noreply|^no_reply|unsubscribe",
    re.I,
)

NOISE_DOMAIN_SUBSTRINGS = (
    "amazon.", "amzn.", "paypal.", "ebay.", "stripe.com", "wise.com", "revolut.",
    "n26.com", "dkb.de", "sparkasse", "ing.de", "commerzbank", "unicredit",
    "intesa", "poste.it", "aruba.it", "ovh.", "hetzner.", "cloudflare.",
    "github.com", "gitlab.com", "bitbucket.org", "accounts.google", "google.com",
    "microsoft.com", "zoom.us", "dropbox.", "wetransfer.", "swisstransfer.",
    "linkedin.com", "facebookmail.com", "facebook.com", "instagram.com",
    "twitter.com", "x.com", "tiktok.com", "youtube.com", "spotify.com",
    "netflix.com", "soundcloud.com", "bandcamp.com", "airbnb.", "booking.com",
    "expedia.", "ryanair.", "easyjet.", "vueling.", "lufthansa.", "ita-airways",
    "iberia.com", "airfrance.", "klm.com", "bahn.de", "deutschebahn",
    "trenitalia", "italotreno", "renfe.", "sncf.", "flixbus.", "uber.com",
    "freenow.", "bolt.eu", "dhl.", "ups.com", "fedex.", "dpd.", "lieferando",
    "deliveroo", "glovo", "zalando", "ikea.", "thomann.de", "musicstore.de",
    "decathlon.", "vodafone.", "telekom.de", "o2online", "iliad.it", "tim.it",
    "eventbrite.", "ticketmaster.", "doctolib.", "tk.de", "aok.de", "bvg.de",
    "finanzamt", "elster.de", "agenziaentrate", "inps.it", "slack.com",
    "notion.so", "discord.com", "openai.com", "anthropic.com", "tailscale.",
    "mullvad.", "nextcloud.", "muvac.com", "send.mail", "mailchimp", "sendgrid",
    "hubspot", "salesforce", "substack.com", "smtp2go", "togetherprice",
    "icloud.com", "apple.com", "itunes.com", "steampowered", "epicgames",
    "twitch.tv", "patreon.com", "eventim", "musikmesse", "nocturne.",
    "newsletter", "xcover.", "idealista", "mailchi.mp", "campaign-archive",
    "cmail", "mailerlite", "brevo", "mailgun", "constantcontact", "drip.",
    "miles-mobility", "miles.app", "myplace", "kleinanzeigen", "immobilienscout24",
    "immoscout", "wg-gesucht", "spotahome", "housinganywhere", "porkbun",
    "godaddy", "namecheap", "cloudflare", "hetzner",
)

BILLING_RE = re.compile(
    r"\b(?:ricevuta|fattura|invoice|rechnung|zahlung|payment|addebit\w*|rinnovo|renewal|"
    r"abbonamento|subscription|ordine\s*#?\d|bestellbestätigung|order\s*#|versandbestätigung|"
    r"shipping\s+confirmation|promemoria\s+di\s+pagamento|payment\s+reminder|autoricarica|"
    r"estratto\s+conto|kontoauszug|scadenza\s+pagamento|bonifico|überweisung)\b",
    re.I,
)
BILLING_STRONG_RE = re.compile(
    r"^\s*(?:ricevuta|fattura|invoice|rechnung|receipt|zahlung\w*|payment|addebit\w*|"
    r"rinnovo|abbonamento|subscription|ordine|bestellung|bestellbestätigung|"
    r"versandbestätigung|promemoria\s+di\s+pagamento|payment\s+reminder|"
    r"autoricarica|estratto\s+conto|kontoauszug|conferma\s+d['’]ordine|"
    r"your\s+(?:booking|order|receipt|trip|invoice)|booking\s+invoice|reisekosten|"
    r"ticket\s+confirmation|flugbestätigung)\b",
    re.I,
)
SELF_TEST_RE = re.compile(r"(?:smtp2go|outbound\s+test|^test\b|^prova\b|^y$)", re.I)

# ── project tagging (hint only; the triage model has the final say) ─────────
PROJECT_RULES = [
    ("BTEB", re.compile(
        r"\b(?:bteb|barocktrompeten?|naturtrompeten?|beispiel|anna\s+beispiel|"
        r"schütz-projekt|schütz\s+programm|romanesca|potsdam\s+sanssouci)\b", re.I)),
    ("Aperto", re.compile(
        r"\b(?:aperto|voz\s+latina|mecatl|corde\s+pelli|anima\s+shirvani|arlecchino|"
        r"volcania|bologna\s+festival|museo\s+della\s+musica|san\s+colombano|"
        r"genus\s+bononiae|insula\s+camerata|rema|kreativ\s+kultur|"
        r"liuto|tiorba|theorbo|chitarra\s+barocca)\b", re.I)),
    ("AFAM", re.compile(
        r"\b(?:afam|conservatori[oa]|bando|concorso|cattedra|graduatoria|inpa|"
        r"espert[oi]\s+estern[oi]|masterclass|meisterkurs|musikhochschule|hochschule|"
        r"professur|stellenangebot)|\bCODI/0\d\b|\bAFAM0\d\d\b", re.I)),
    ("HomeCloud", re.compile(
        r"\b(?:nextcloud|paperless|homecloud|raspberry|ollama|nixos|tailscale|"
        r"backup|borg|hd[de]\b|server)\b", re.I)),
    ("Privat", re.compile(
        r"\b(?:paypal|bank|rechnung|invoice|steuer|tasse|f24|agenzia\s+delle\s+entrate|"
        r"assicurazione|versicherung|miete|wohnung|arzt|codice\s+fiscale|"
        r"permesso\s+di\s+soggiorno|anmeldung|ummeldung)\b", re.I)),
]

# ── deadlines ───────────────────────────────────────────────────────────────
DEADLINE_WORDS = re.compile(
    r"(?:scadenz\w*|termine|entro\s+il|deadline|due\s+by|bis\s+zum|anmeldeschluss|"
    r"frist|bewerbungsschluss|avant\s+le|antes\s+del|fecha\s+l[ií]mite|"
    r"closing\s+date|application\s+closes|apply\s+by|submit\s+by)", re.I
)
MONTHS = {
    "gen": 1, "genn": 1, "jan": 1, "ene": 1, "feb": 2, "febr": 2, "mar": 3, "mär": 3,
    "mrz": 3, "apr": 4, "mag": 5, "mai": 5, "may": 5, "mayo": 5, "giu": 6, "jun": 6,
    "lug": 7, "jul": 7, "ago": 8, "aug": 8, "set": 9, "sep": 9, "sett": 9, "ott": 10,
    "okt": 10, "oct": 10, "nov": 11, "dic": 12, "dez": 12, "dec": 12,
}

INTENT_HINTS = re.compile(
    r"\b(?:potresti|potrebbe|puoi|può|mi\s+confermi|confermi|fammi\s+sapere|"
    r"könntest|kannst\s+du|können\s+sie|bitte\s+um|rückmeldung|"
    r"could\s+you|can\s+you|please\s+(?:confirm|send|let\s+me)|let\s+me\s+know|"
    r"¿puedes|podr[ií]as|conf[ií]rmame)\b",
    re.I,
)


class GwsError(RuntimeError):
    pass


class GwsAuthError(GwsError):
    """Credentials missing/broken — stop at once instead of hammering."""


TRANSIENT_RE = re.compile(r"rate limit|quota|429|500|502|503|504|timed? ?out|temporar", re.I)
AUTH_RE = re.compile(r"access denied|no credentials|auth login|invalid_grant|unauthorized", re.I)


def _state_dir(cfg: dict[str, Any], db: Database) -> Path:
    explicit = os.environ.get("HO_MAIL_STATE_DIR") or (cfg.get("mail") or {}).get("state_dir")
    base = Path(str(explicit)).expanduser() if explicit else Path(db.path).parent / "mail"
    return base


def gws(service_args: list[str], params: dict, page_all: bool = False) -> list[dict]:
    cmd = ["gws", "gmail", *service_args, "--params", json.dumps(params)]
    if page_all:
        cmd += ["--page-all", "--page-limit", "20", "--page-delay", "120"]
    last = ""
    for attempt in range(3):
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode == 0:
            out = proc.stdout.strip()
            if not out:
                return []
            if page_all:
                return [json.loads(line) for line in out.splitlines() if line.strip()]
            return [json.loads(out)]
        last = (proc.stderr or proc.stdout or "").strip()[:300] or "gws failed"
        if AUTH_RE.search(last):
            raise GwsAuthError(last)
        if not TRANSIENT_RE.search(last):
            raise GwsError(last)
        time.sleep(1.5 * (attempt + 1))
    raise GwsError(last)


# ── helpers ─────────────────────────────────────────────────────────────────
def local_part(addr: str) -> str:
    return addr.split("@", 1)[0] if "@" in addr else addr


def domain_of(addr: str) -> str:
    return addr.split("@", 1)[1] if "@" in addr else ""


def is_self(addr: str, cfg: dict[str, Any] | None = None) -> bool:
    a = (addr or "").strip().lower()
    if not a:
        return False
    extra_emails = {
        str(x).strip().lower()
        for x in ((cfg or {}).get("mail") or {}).get("self_emails") or []
        if str(x).strip()
    }
    if a in SELF_EMAILS or a in extra_emails or bool(SELF_LOCAL_RE.match(local_part(a))):
        return True
    for pat in ((cfg or {}).get("mail") or {}).get("self_local_patterns") or []:
        try:
            if re.search(str(pat), local_part(a), re.I):
                return True
        except re.error:
            continue
    return False


def header_map(payload: dict) -> dict[str, str]:
    out: dict[str, str] = {}
    for h in payload.get("headers") or []:
        name = (h.get("name") or "").lower()
        if name and name not in out:
            out[name] = h.get("value") or ""
    return out


def extract_deadline(text: str, today: date) -> date | None:
    cands: list[date] = []
    for m in re.finditer(r"\b(\d{1,2})[.\-/](\d{1,2})[.\-/](\d{2,4})\b", text):
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        if 1 <= d <= 31 and 1 <= mo <= 12:
            try:
                cands.append(date(y, mo, d))
            except ValueError:
                pass
    for m in re.finditer(r"\b(20\d{2})-(\d{2})-(\d{2})\b", text):
        try:
            cands.append(date(int(m.group(1)), int(m.group(2)), int(m.group(3))))
        except ValueError:
            pass
    for m in re.finditer(r"\b(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]{3,10})\.?\s+(20\d{2})\b", text):
        key = m.group(2).lower()[:4]
        mo = MONTHS.get(key) or MONTHS.get(key[:3])
        if mo:
            try:
                cands.append(date(int(m.group(3)), mo, int(m.group(1))))
            except ValueError:
                pass
    horizon = today + timedelta(days=240)
    future = [c for c in cands if today <= c <= horizon]
    return min(future) if future else None


def tag_project(text: str, cfg: dict[str, Any] | None = None) -> str:
    extra = ((cfg or {}).get("mail") or {}).get("extra_project_rules") or {}
    if isinstance(extra, dict):
        for name, terms in extra.items():
            if not terms:
                continue
            if isinstance(terms, str):
                terms = [terms]
            for term in terms:
                t = str(term).strip()
                if not t:
                    continue
                if re.search(rf"(?<!\w){re.escape(t)}(?!\w)", text, re.I):
                    return str(name)
    for name, rx in PROJECT_RULES:
        if rx.search(text):
            return name
    return ""


def gmail_url(thread_id: str) -> str:
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


def local_message(url: str, limit: int = 8000) -> dict[str, str] | None:
    """Headers + readable body of a local .eml, when `url` is a file:// path that
    exists on this machine (the BTEB mailbox store lives in the Mac's
    Application Support — the cockpit reads it, never sends anything)."""
    if not str(url or "").startswith("file://"):
        return None
    from urllib.parse import unquote, urlparse
    path = Path(unquote(urlparse(url).path))
    if not path.is_file():
        return None
    try:
        return parse_eml(path, limit)
    except Exception:
        return None


def _html_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</tr>|</li>|</h[1-6]>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return html.unescape(raw)


def parse_eml(path: Path, limit: int = 8000) -> dict[str, str]:
    """Read one .eml: the visible headers and the first readable text body."""
    import email.policy
    from email.parser import BytesParser
    msg = BytesParser(policy=email.policy.default).parsebytes(path.read_bytes())
    body = ""
    plain, html_parts = None, None
    for part in (msg.walk() if msg.is_multipart() else [msg]):
        ctype = part.get_content_type()
        if part.get_content_maintype() == "multipart" or part.get_filename():
            continue
        if ctype == "text/plain" and plain is None:
            plain = part
        elif ctype == "text/html" and html_parts is None:
            html_parts = part
    chosen = plain or html_parts
    if chosen is not None:
        try:
            text = chosen.get_content()
        except Exception:
            payload = chosen.get_payload(decode=True) or b""
            text = payload.decode("utf-8", "replace")
        if chosen.get_content_type() == "text/html":
            text = _html_text(text)
        lines = [ln.rstrip() for ln in text.splitlines()]
        body = "\n".join(lines)
        body = re.sub(r"\n{3,}", "\n\n", body).strip()
    return {
        "from": str(msg.get("From") or ""),
        "to": str(msg.get("To") or ""),
        "date": str(msg.get("Date") or ""),
        "subject": str(msg.get("Subject") or ""),
        "body": body[:limit],
    }


# ── collection ──────────────────────────────────────────────────────────────
def fetch_threads(state: Path, days: int, cap: int, refresh: bool = False,
                  log: Any = None) -> tuple[list[dict], dict]:
    cache = state / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    warn = log or (lambda *_: None)

    pages = gws(["users", "messages", "list"],
                {"userId": "me", "maxResults": min(cap, 500),
                 "q": f"newer_than:{days}d -in:spam -in:trash"},
                page_all=True)
    ids: dict[str, str] = {}
    for page in pages:
        for m in page.get("messages") or []:
            if m.get("id"):
                ids.setdefault(m["id"], m.get("threadId") or m["id"])

    threads: dict[str, dict] = {}
    thread_counts: dict[str, int] = {}
    errors = 0
    for n, (mid, hint) in enumerate(ids.items(), 1):
        cf = cache / f"{CACHE_VERSION}-m-{mid}.json"
        meta: dict | None = None
        if cf.exists() and not refresh:
            try:
                meta = json.loads(cf.read_text())
            except json.JSONDecodeError:
                meta = None
        if meta is None:
            try:
                pages2 = gws(["users", "messages", "get"],
                             {"userId": "me", "id": mid, "format": "metadata",
                              "metadataHeaders": ["From", "To", "Cc", "Subject", "Date",
                                                  "List-Unsubscribe", "List-Id", "Precedence",
                                                  "Reply-To"]})
            except GwsError as exc:
                errors += 1
                warn(f"mail: {mid}: {exc}")
                continue
            meta = pages2[0] if pages2 else {}
            cf.write_text(json.dumps(meta))
            os.chmod(cf, 0o600)
            time.sleep(0.12)  # one call at a time: never race the token refresh

        h = header_map(meta.get("payload") or {})
        try:
            dt = parsedate_to_datetime(h.get("date") or "")
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
        except (TypeError, ValueError):
            dt = datetime.fromtimestamp(int(meta.get("internalDate") or 0) / 1000, tz=timezone.utc)
        rec = {
            "id": meta.get("id") or mid,
            "thread_id": meta.get("threadId") or hint,
            "from": h.get("from"),
            "to": h.get("to"),
            "subject": h.get("subject"),
            "snippet": meta.get("snippet"),
            "labels": meta.get("labelIds") or [],
            "list_unsub": bool(h.get("list-unsubscribe")),
            "bulk": bool(h.get("list-id")) or (h.get("precedence") or "").lower() in {"bulk", "list", "junk"},
            "date": dt,
            "internal": int(meta.get("internalDate") or 0),
        }
        tid = rec["thread_id"]
        thread_counts[tid] = thread_counts.get(tid, 0) + 1
        prev = threads.get(tid)
        if prev is None or rec["internal"] > prev["internal"]:
            threads[tid] = rec
        if n % 100 == 0:
            warn(f"mail: {n}/{len(ids)} read")

    for tid, cnt in thread_counts.items():
        if tid in threads:
            threads[tid]["thread_messages"] = cnt
    return list(threads.values()), {"messages": len(ids), "threads": len(threads), "errors": errors}


def classify(thread: dict, today: date, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    sender_name, sender_addr = parseaddr(thread.get("from") or "")
    to_addrs = [a for _, a in (parseaddr(p.strip()) for p in (thread.get("to") or "").split(",")) if a]
    subject = (thread.get("subject") or "").strip() or "(no subject)"
    snippet = (thread.get("snippet") or "").strip()
    labels = set(thread.get("labels") or [])
    outbound = is_self(sender_addr, cfg)
    age_days = max(0, (today - thread["date"].date()).days)
    direct_to_me = any(is_self(a, cfg) for a in to_addrs)
    only_self = bool(to_addrs) and all(is_self(a, cfg) for a in to_addrs)

    noise = False
    why = ""
    if thread.get("bulk"):
        noise, why = True, "bulk"
    elif thread.get("list_unsub"):
        noise, why = True, "newsletter"
    elif NOISE_LOCAL_RE.search(local_part(sender_addr)):
        noise, why = True, "automated"
    elif any(s in domain_of(sender_addr) for s in NOISE_DOMAIN_SUBSTRINGS):
        noise, why = True, domain_of(sender_addr)
    elif labels & {"CATEGORY_PROMOTIONS", "CATEGORY_SOCIAL", "CATEGORY_FORUMS"}:
        noise, why = True, "category"
    elif not outbound and BILLING_RE.search(subject) and not direct_to_me:
        noise, why = True, "billing"
    elif not outbound and BILLING_STRONG_RE.search(subject):
        noise, why = True, "billing"

    text = f"{subject} {snippet} {sender_name} {sender_addr}"
    deadline = extract_deadline(text, today) if DEADLINE_WORDS.search(text) else None
    event = deadline or extract_deadline(text, today)

    if noise:
        bucket = "noise"
    elif outbound:
        # A reply we just sent is NOT noise: hiding it made the secretary report
        # answered questions as still pending (Andreas Kessler, 2026-12-15).
        # Recent outbound -> info with why "sent_by_us" (shown as "Respondidos
        # recientemente" in the digest); older unanswered -> waiting.
        if age_days >= 3 and not only_self:
            bucket, why = "waiting", "waiting"
        else:
            bucket, why = "info", "sent_by_us"
    elif SELF_TEST_RE.search(subject) and direct_to_me:
        bucket, noise, why = "noise", True, "own mail/test"
    elif deadline:
        bucket = "deadline"
    elif event:
        bucket = "event"
    else:
        # Inbound mail is not automatically a reply-to-do. It needs an answer when it
        # is unread, flagged, recent, or actually contains a request; older, already
        # read information belongs in "info" (reading, not a to-do).
        needs_reply = (
            "UNREAD" in labels
            or "IMPORTANT" in labels
            or "STARRED" in labels
            or age_days <= 7
            or INTENT_HINTS.search(text) is not None
        )
        if needs_reply:
            bucket = "answer"
        else:
            bucket, why = "info", "informational"

    score = 0
    if "UNREAD" in labels:
        score += 10
    if "IMPORTANT" in labels:
        score += 3
    if "STARRED" in labels:
        score += 8
    if deadline:
        score += 20
    elif event:
        score += 12
    if direct_to_me and not outbound:
        score += 6
    if INTENT_HINTS.search(text):
        score += 5
    if outbound:
        score -= 5
    if age_days <= 3:
        score += 5
    elif age_days <= 10:
        score += 2

    unread = "UNREAD" in labels
    # Calibration (2026-12-12): a *read* thread with no strong signal is information,
    # not a reply-to-do. Measured on 14 days of real mail: 20 threads looked like
    # "Antwort nötig" while only 3 actually asked anything. Keep unread/starred/
    # high-score threads; demote the quiet, older read ones to "Zur Kenntnis".
    if bucket == "answer" and not unread and score < 10:
        bucket, why = "info", "informational"
    if deadline:
        subj = f"PLAZO {deadline.isoformat()} · {subject}"
    elif event:
        subj = f"{event.isoformat()} · {subject}"
    elif unread:
        subj = f"RESPONDER · {subject}" if not outbound else subject
    else:
        subj = subject

    return {
        "bucket": bucket,
        "why": why,
        "outbound": outbound,
        "project": tag_project(text, cfg),
        "subject": subj,
        "raw_subject": subject,
        "sender_name": sender_name,
        "sender_addr": sender_addr,
        "to_addrs": to_addrs,
        "date": thread["date"],
        "age_days": age_days,
        "unread": unread,
        "starred": "STARRED" in labels,
        "deadline": deadline.isoformat() if deadline else "",
        "event": event.isoformat() if event else "",
        "snippet": snippet,
        "thread_id": thread["thread_id"],
        "last_message_id": thread.get("id") or "",
        "thread_messages": int(thread.get("thread_messages") or 1),
        "last_direction": "out" if outbound else "in",
        "score": score,
    }


PRIORITY = {"deadline": "urgent", "event": "high", "answer": "normal", "waiting": "low", "info": "low"}
PRIORITY_BY_BUCKET = PRIORITY


def priority_for(c: dict[str, Any]) -> str:
    """Unread personal mail is 'high' so it survives the cockpit's default Top filter."""
    base = PRIORITY.get(c["bucket"], "normal")
    if c["bucket"] == "answer" and (c["unread"] or c["outbound"] is False and c["score"] >= 20):
        return "high"
    return base


def to_item(c: dict[str, Any]) -> dict[str, Any]:
    waiting = c["bucket"] == "waiting"
    who = c["sender_name"] or c["sender_addr"]
    if waiting:
        who = ", ".join(c["to_addrs"][:2]) or "?"
    return {
        "desk": "mail",
        "source": "gmail",
        "external_id": c["thread_id"],
        "url": gmail_url(c["thread_id"]),
        "title": c["subject"],
        "institution": who,
        "location": c["project"],
        "published_at": c["date"].date().isoformat(),
        "deadline_at": c["deadline"] or c["event"] or "",
        "raw_text": (c["snippet"] or "")[:2000],
        "rule_priority": priority_for(c),
        "matched_keywords": [c["bucket"]] + ([c["project"]] if c["project"] else []),
        "ai_status": "pending" if c["bucket"] in ("deadline", "event", "answer") else "skipped",
    }


def collect(cfg: dict[str, Any], db: Database, days: int = 14, cap: int = 600,
            refresh: bool = False, waiting_tasks: bool = False, store: bool = True,
            out_md: Path | str | None = None, sidecar: Path | str | None = None,
            log: Any = None) -> dict[str, Any]:
    """Fetch, classify, store. Returns counters (never raises on noise/envelopes)."""
    state = _state_dir(cfg, db)
    state.mkdir(parents=True, exist_ok=True)
    os.chmod(state, 0o700)
    today = date.today()
    started = time.time()
    threads, stats = fetch_threads(state, days, cap, refresh=refresh, log=log)
    rows = [classify(t, today, cfg) for t in threads]

    buckets: dict[str, int] = {}
    stored = 0
    tasks_new = 0
    reactivated: list[dict[str, Any]] = []
    for c in rows:
        buckets[c["bucket"]] = buckets.get(c["bucket"], 0) + 1
        if c["bucket"] == "noise" or not store:
            continue
        _, is_new = db.upsert_item(to_item(c))
        stored += 1 if is_new else 0
        if is_new and not c.get("outbound"):
            dt = c.get("date")
            reactivated += db.reactivate_waiting_tasks_for_mail(
                sender=f"{c.get('sender_name') or ''} {c.get('sender_addr') or ''}",
                subject=str(c.get("raw_subject") or c.get("subject") or ""),
                url=gmail_url(c["thread_id"]),
                received_at=dt.date().isoformat() if hasattr(dt, "date") else str(dt or ""),
            )
        if waiting_tasks and store and c["bucket"] == "waiting":
            key = f"mail-{c['thread_id'][:16]}"
            if not db.task_exists(key):
                who = ", ".join(c["to_addrs"][:1]) or "?"
                tid = db.add_task(
                    f"[Mail] {c['raw_subject'][:80]}",
                    project=c["project"] or "General",
                    notes=gmail_url(c["thread_id"]),
                    dedupe_key=key,
                )
                db.wait_task(tid, waiting_on=who,
                             until_date=(today + timedelta(days=7)).isoformat())
                tasks_new += 1

    result = {
        **stats,
        "buckets": buckets,
        "new_items": stored,
        "waiting_tasks_created": tasks_new,
        "waiting_reactivated": reactivated,
        "elapsed_s": round(time.time() - started, 1),
    }
    if out_md:
        result["written"] = write_outputs(
            rows, today, days, stats, Path(out_md),
            Path(sidecar) if sidecar else Path(out_md).with_suffix(".json"),
        )
    return result


SIDECAR_VERSION = 1


def _bucket_title(bucket: str) -> str:
    return {
        "deadline": "Plazos",
        "event": "Citas / Eventos",
        "answer": "Requiere respuesta",
        "info": "Para información",
        "waiting": "Esperando respuesta",
        "noise": "Ruido",
    }.get(bucket, bucket)


def sidecar_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Metadata-only projection: what the Pi needs to build cockpit rows.

    Deliberately excludes the snippet — the Brain gets sender/subject/dates and
    nothing else, so the file digest and the sidecar carry the same data class.
    """
    out: list[dict[str, Any]] = []
    for c in rows:
        if c["bucket"] == "noise":
            continue
        out.append({
            "thread_id": c["thread_id"],
            "bucket": c["bucket"],
            "project": c["project"],
            "subject": c["raw_subject"],
            "title": c["subject"],
            "sender_name": c["sender_name"],
            "sender_addr": c["sender_addr"],
            "to": ", ".join(c["to_addrs"][:3]),
            "date": c["date"].date().isoformat(),
            "deadline": c["deadline"],
            "event": c["event"],
            "unread": c["unread"],
            "starred": c["starred"],
            "outbound": bool(c.get("outbound")),
            "score": int(c.get("score") or 0),
            "age_days": c["age_days"],
        })
    return out


def render_digest(rows: list[dict[str, Any]], today: date, days: int,
                  stats: dict[str, Any]) -> str:
    """Human digest for the Brain (same shape the morning shift already reads)."""
    buckets: dict[str, list[dict]] = {"deadline": [], "event": [], "answer": [], "waiting": [], "info": [], "noise": []}
    for c in rows:
        buckets.setdefault(c["bucket"], []).append(c)
    for b in buckets:
        buckets[b].sort(key=lambda x: (-x["score"], x["date"]))

    def fmt(d: date) -> str:
        return d.strftime("%d.%m.%Y")

    def line(c: dict, extra: str = "") -> str:
        proj = f"[{c['project']}]" if c["project"] else "[?]"
        who = c["sender_name"] or c["sender_addr"]
        flags = []
        if c["unread"]:
            flags.append("no leído")
        if c["starred"]:
            flags.append("★")
        flag_s = (" · " + " · ".join(flags)) if flags else ""
        return f"- {proj} {c['subject']} — {who}, {fmt(c['date'].date())}{flag_s}{extra}"

    out = [f"# Resumen de Correo — {fmt(today)} (solo lectura)", "",
           f"Ventana {fmt(today - timedelta(days=days))} – {fmt(today)} · "
           f"{stats.get('threads', 0)} hilos de {stats.get('messages', 0)} mensajes · "
           "nada enviado, nada etiquetado, nada archivado", ""]

    out.append(f"## Plazos ({len(buckets['deadline'])})")
    out += [line(c, f" · PLAZO {c['deadline']}") for c in buckets["deadline"][:12]] or ["- — ninguno detectado —"]
    out.append("")
    out.append(f"## Citas / Eventos ({len(buckets['event'])})")
    out += [line(c, f" · el {c['event']}") for c in buckets["event"][:12]] or ["- — nada detectado —"]
    out.append("")
    out.append(f"## Requiere respuesta ({len(buckets['answer'])})")
    shown = [line(c) for c in buckets["answer"][:20]] or ["- — nada pendiente —"]
    if len(buckets["answer"]) > 20:
        shown.append(f"- … y {len(buckets['answer']) - 20} más")
    out += shown
    out.append("")
    out.append(f"## Esperando respuesta ({len(buckets['waiting'])})")
    out += [line(c, f" · a {(c['to_addrs'] or ['?'])[0]} · hace {c['age_days']} días")
            for c in buckets["waiting"][:10]] or ["- — nada en espera —"]
    out.append("")

    info = buckets.get("info") or []
    sent_recent = [c for c in info if c.get("outbound") and c["age_days"] <= 7]
    info = [c for c in info if c not in sent_recent]
    out.append(f"## Respondidos recientemente — nuestro envío ({len(sent_recent)})")
    out += [line(c, f" · a {(c['to_addrs'] or ['?'])[0]}")
            for c in sent_recent[:12]] or ["- — ninguno —"]
    out.append("")
    out.append(f"## Para información ({len(info)})")
    out += [line(c) for c in info[:10]] or ["- — nada —"]
    if len(info) > 10:
        out.append(f"- … y {len(info) - 10} más (leídos, sin respuesta necesaria)")
    out.append("")

    noise = buckets["noise"]
    out.append(f"## Ruido ({len(noise)})")
    if noise:
        reasons: dict[str, int] = {}
        for c in noise:
            reasons[c["why"] or "?"] = reasons.get(c["why"] or "?", 0) + 1
        top = ", ".join(f"{k} ×{v}" for k, v in sorted(reasons.items(), key=lambda kv: -kv[1])[:6])
        out.append(f"- {len(noise)} mensajes automáticos/newsletters · {top}")
    else:
        out.append("- — ninguno —")
    out += ["", "---",
            "Las filas del cockpit nacen de `MAIL-<fecha>.json` (misma clasificación, "
            "sin fragmentos). Responder sigue siendo manual — `ho` nunca envía correos."]
    return "\n".join(out) + "\n"


def write_outputs(rows: list[dict[str, Any]], today: date, days: int, stats: dict[str, Any],
                  out_md: Path, sidecar_path: Path | None = None) -> dict[str, str]:
    out_md.parent.mkdir(parents=True, exist_ok=True)
    md = render_digest(rows, today, days, stats)
    out_md.write_text(md, encoding="utf-8")
    paths = {"digest": str(out_md)}
    if sidecar_path is not None:
        sidecar_path.parent.mkdir(parents=True, exist_ok=True)
        sidecar_path.write_text(json.dumps(
            {"version": SIDECAR_VERSION, "generated": today.isoformat(),
             "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
             "window_days": days, "stats": stats, "rows": sidecar_rows(rows)},
            indent=2, ensure_ascii=False), encoding="utf-8")
        paths["sidecar"] = str(sidecar_path)
    return paths


def _is_bteb_sidecar(p: Path, data: dict[str, Any]) -> bool:
    """BTEB mailbox sidecars (IONOS IMAP) are separate from Pedro's Gmail."""
    if str(data.get("mailbox") or "").lower() == "bteb":
        return True
    if p.name.startswith("MAIL-BTEB-"):
        return True
    rows = data.get("rows") or []
    return bool(rows) and all(str(r.get("mailbox") or "").lower() == "bteb" for r in rows)


def import_sidecar(path: Path | str, db: Database) -> dict[str, Any]:
    """Turn a metadata-only sidecar into cockpit rows (idempotent by thread id)."""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if int(data.get("version") or 0) != SIDECAR_VERSION:
        raise GwsError(f"unsupported sidecar version in {p.name}")
    bteb = _is_bteb_sidecar(p, data)
    new = seen = 0
    reactivated: list[dict[str, Any]] = []
    for r in data.get("rows") or []:
        waiting = r.get("bucket") == "waiting"
        if bteb:
            source = "bteb"
            url = str(r.get("url") or "https://webmail.ionos.de/")
        else:
            source = "gmail"
            url = gmail_url(r["thread_id"])
        bucket = str(r.get("bucket") or "")
        unread = bool(r.get("unread"))
        outbound = bool(r.get("outbound"))
        score = int(r["score"]) if r.get("score") is not None else (20 if unread else 0)
        prio = priority_for({
            "bucket": bucket,
            "unread": unread,
            "outbound": outbound,
            "score": score,
        })
        kws = [bucket]
        if r.get("project"):
            kws.append(str(r["project"]))
        if unread:
            kws.append("unread")
        item = {
            "desk": "mail",
            "source": source,
            "external_id": r["thread_id"],
            "url": url,
            "title": r.get("title") or r.get("subject") or "(no subject)",
            "institution": (r.get("to") if waiting else None) or r.get("sender_name") or r.get("sender_addr") or "",
            "location": r.get("project") or "",
            "published_at": r.get("date") or "",
            "deadline_at": r.get("deadline") or r.get("event") or "",
            "raw_text": "",
            "rule_priority": prio,
            "matched_keywords": kws,
            "ai_status": "pending" if bucket in ("deadline", "event", "answer") else "skipped",
        }
        _, is_new = db.upsert_item(item)
        seen += 1
        new += 1 if is_new else 0
        if is_new and not outbound:
            reactivated += db.reactivate_waiting_tasks_for_mail(
                sender=f"{r.get('sender_name') or ''} {r.get('sender_addr') or ''}",
                subject=str(r.get("subject") or item["title"] or ""),
                url=url,
                received_at=str(r.get("date") or ""),
            )
    return {
        "imported": seen,
        "new": new,
        "waiting_reactivated": reactivated,
        "sidecar": str(p),
        "generated": data.get("generated"),
    }


def latest_sidecar(directory: Path | str, pattern: str = "MAIL-[0-9]*.json") -> Path | None:
    d = Path(directory)
    if not d.is_dir():
        return None
    files = sorted(d.glob(pattern))
    return files[-1] if files else None


def sidecar_files(directory: Path | str) -> list[Path]:
    """Newest Gmail sidecar + newest BTEB sidecar (separate mailboxes)."""
    out: list[Path] = []
    for pattern in ("MAIL-[0-9]*.json", "MAIL-BTEB-*.json"):
        f = latest_sidecar(directory, pattern)
        if f is not None and f not in out:
            out.append(f)
    return out


def _sidecars_mtime(directory: Path | str) -> float:
    mt = 0.0
    for p in sidecar_files(directory):
        try:
            mt = max(mt, p.stat().st_mtime)
        except OSError:
            pass
    return mt


def import_latest(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    """Import the newest Gmail and BTEB metadata-only sidecars from the Brain mail dir."""
    mail_dir = Path(cfg.get("output_dir") or ".") / "mail"
    targets = sidecar_files(mail_dir)
    if not targets:
        return {"imported": 0, "new": 0, "sidecar": None, "mail_dir": str(mail_dir)}
    imported = new = 0
    reactivated: list[dict[str, Any]] = []
    results = []
    for target in targets:
        try:
            res = import_sidecar(target, db)
        except GwsError:
            continue
        imported += int(res.get("imported") or 0)
        new += int(res.get("new") or 0)
        reactivated += list(res.get("waiting_reactivated") or [])
        results.append(res)
    return {
        "imported": imported,
        "new": new,
        "waiting_reactivated": reactivated,
        "sidecar": str(targets[-1]),
        "sidecars": [r.get("sidecar") for r in results],
        "results": results,
        "mail_dir": str(mail_dir),
    }


def _remote_trigger(cfg: dict[str, Any]) -> dict[str, Any]:
    """Ask the Mac launchd job to run a fresh read-only Gmail triage."""
    host = str((cfg.get("mail") or {}).get("ssh_host")
               or (cfg.get("afam") or {}).get("ssh_host") or "").strip()
    ssh = shutil.which("ssh") or (
        "/run/current-system/sw/bin/ssh" if Path("/run/current-system/sw/bin/ssh").exists() else None
    )
    if not host or not ssh:
        return {"triggered": False, "reason": "no ssh host configured"}
    label = str((cfg.get("mail") or {}).get("launchd_label") or "com.palcacer.homeoffice-mail").strip()
    cmd = f"launchctl kickstart -p gui/$(id -u)/{label} >/dev/null"
    try:
        cp = subprocess.run(
            [ssh, "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", host, cmd],
            capture_output=True, text=True, timeout=25,
        )
    except Exception as exc:  # noqa: BLE001
        return {"triggered": False, "reason": str(exc)[:200]}
    if cp.returncode != 0:
        return {"triggered": False,
                "reason": (cp.stderr or cp.stdout or "ssh failed").strip()[:200]}
    return {"triggered": True, "host": host}


def refresh(cfg: dict[str, Any], db: Database, days: int = 14, cap: int = 600,
            log: Any = None, wait_s: int = 45) -> dict[str, Any]:
    """On-demand mail refresh behind the cockpit's Actualizar button.

    Mac (gws installed): real read-only triage + brain digest/sidecar + store.
    Pi (no gws): ask the Mac launchd job, wait for the Brain sidecar to change,
    then import it into SQLite.
    """
    today = date.today().isoformat()
    mail_dir = Path(cfg.get("output_dir") or ".") / "mail"
    if shutil.which("gws"):
        out = mail_dir / f"MAIL-{today}.md"
        stats = collect(cfg, db, days=days, cap=cap, refresh=True,
                        out_md=out, sidecar=out.with_suffix(".json"), log=log)
        return {"source": "gws", "new": stats.get("new_items", 0), **stats}
    before = _sidecars_mtime(mail_dir)
    trig = _remote_trigger(cfg)
    if trig.get("triggered"):
        deadline = time.time() + max(1, wait_s)
        while time.time() < deadline:
            if _sidecars_mtime(mail_dir) > before:
                break
            time.sleep(1.0)
    res = import_latest(cfg, db)
    res["source"] = "remote" if trig.get("triggered") else "sidecar"
    res["remote"] = trig
    return res


def _parse_iso_dt(raw: str) -> datetime | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def _summarize_sidecar(path: Path | None, label: str, now_utc: datetime) -> dict[str, Any]:
    if path is None or not path.is_file():
        return {
            "mailbox": label,
            "present": False,
            "file": "",
            "generated": "",
            "generated_at": "",
            "age_minutes": None,
            "stale": True,
            "buckets": {},
            "unread": 0,
            "actionable": [],
            "threads_total": 0,
            "messages_total": 0,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        data = {}
    mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc)
    gen_dt = _parse_iso_dt(str(data.get("generated_at") or "")) or _parse_iso_dt(str(data.get("generated") or ""))
    # If `generated` was date-only (`YYYY-MM-DD`), prefer exact file mtime.
    if gen_dt is None or len(str(data.get("generated_at") or "")) < 11:
        gen_dt = mtime
    age_min = max(0, int((now_utc - gen_dt).total_seconds() // 60))
    rows = list(data.get("rows") or [])
    buckets: dict[str, int] = {}
    stats_b = ((data.get("stats") or {}).get("buckets") or {}) if isinstance(data.get("stats"), dict) else {}
    for k, v in stats_b.items():
        buckets[str(k)] = int(v or 0)
    for r in rows:
        b = str(r.get("bucket") or "info")
        if b not in stats_b:
            buckets[b] = buckets.get(b, 0) + 1
    unread_cnt = sum(1 for r in rows if r.get("unread"))
    act_rows = [r for r in rows if r.get("bucket") in ("deadline", "event", "answer") or r.get("unread")]
    act_rows.sort(
        key=lambda r: (
            0 if r.get("unread") else 1,
            {"deadline": 0, "event": 1, "answer": 2}.get(str(r.get("bucket") or ""), 3),
            -(int(r.get("score") or 0)),
            str(r.get("date") or ""),
        )
    )
    actionable = [
        {
            "thread_id": str(r.get("thread_id") or ""),
            "bucket": str(r.get("bucket") or ""),
            "project": str(r.get("project") or ""),
            "title": str(r.get("subject") or r.get("title") or "(no subject)"),
            "sender": str(r.get("sender_name") or r.get("sender_addr") or "—"),
            "date": str(r.get("date") or ""),
            "deadline": str(r.get("deadline") or r.get("event") or ""),
            "unread": bool(r.get("unread")),
        }
        for r in act_rows[:8]
    ]
    stats = data.get("stats") or {}
    return {
        "mailbox": label,
        "present": True,
        "file": path.name,
        "generated": str(data.get("generated") or gen_dt.date().isoformat()),
        "generated_at": gen_dt.astimezone().strftime("%Y-%m-%d %H:%M"),
        "age_minutes": age_min,
        "stale": age_min > 180,
        "buckets": buckets,
        "unread": unread_cnt,
        "actionable": actionable,
        "threads_total": int(stats.get("threads") or len(rows)),
        "messages_total": int(stats.get("messages") or 0),
    }


def mail_status(cfg: dict[str, Any], db: Database | None = None) -> dict[str, Any]:
    """Dual-mailbox freshness, counts, and top actionable threads (metadata only)."""
    mail_dir = Path(cfg.get("output_dir") or ".") / "mail"
    now_utc = datetime.now(timezone.utc)
    gmail_path = latest_sidecar(mail_dir, "MAIL-[0-9]*.json")
    bteb_path = latest_sidecar(mail_dir, "MAIL-BTEB-*.json")
    gmail = _summarize_sidecar(gmail_path, "gmail", now_utc)
    bteb = _summarize_sidecar(bteb_path, "bteb", now_utc)
    db_counts: dict[str, int] = {}
    if db is not None:
        try:
            for row in db.conn.execute(
                "SELECT source, COUNT(*) n FROM items WHERE desk='mail' AND user_state != 'dismissed' GROUP BY source"
            ):
                db_counts[str(row[0] or "gmail")] = int(row[1])
        except Exception:
            pass
    return {
        "gmail": gmail,
        "bteb": bteb,
        "db_counts": db_counts,
        "total_actionable": len(gmail["actionable"]) + len(bteb["actionable"]),
        "total_unread": int(gmail["unread"]) + int(bteb["unread"]),
        "any_stale": bool(gmail["stale"] or bteb["stale"]),
    }


def render_stats(stats: dict[str, Any]) -> str:
    b = stats.get("buckets") or {}
    return (
        f"mail {stats.get('messages', 0)} messages -> {stats.get('threads', 0)} threads · "
        f"deadline {b.get('deadline', 0)} · event {b.get('event', 0)} · "
        f"answer {b.get('answer', 0)} · waiting {b.get('waiting', 0)} · "
        f"noise {b.get('noise', 0)} · new rows {stats.get('new_items', 0)} · "
        f"{stats.get('elapsed_s', 0)}s"
    )
