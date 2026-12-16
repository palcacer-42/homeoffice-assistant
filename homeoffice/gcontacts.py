"""Google Contacts Agenda staging, firewall isolation, and People API sync.

Pure Python 3 stdlib module for unifying all contact sources into a local-first
staging ledger (`google_contacts_agenda.sqlite`, mode 0600, gitignored) and
synchronizing non-destructively into a single Google Contacts account using
Contact Groups (Labels) for provenance, kind, and strict BTEB isolation.
"""

from __future__ import annotations

import ast
import email.utils
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Canonical Label Taxonomy & Constants
# ---------------------------------------------------------------------------

MASTER_GROUP = "HO-Agenda"

SRC_APERTO_CHOERE = "Src/Aperto-Chöre-NRW"
SRC_APERTO_VENUES = "Src/Aperto-Venues"
SRC_GMAIL_NETWORK = "Src/Gmail-15y-Network"
SRC_GMAIL_NEWSLETTER = "Src/Gmail-15y-Newsletter"
LABEL_BTEB = "BTEB"
SRC_BTEB_CRM = "Src/BTEB-CRM"
SRC_BTEB_MAIL = "Src/BTEB-Mail"

KIND_PAST_HOST = "Kind/Past-Host"
KIND_PROMOTER = "Kind/Promoter-Curator"
KIND_CHOIR = "Kind/Choir-Kantorei"
KIND_MUSICIAN = "Kind/Musician-Collaborator"
KIND_FRIEND = "Kind/Friend-Audience"
KIND_ACADEMIC = "Kind/Academic-AFAM"
KIND_STUDENT = "Kind/Student-Workshop"
KIND_LUTHIER_PRESS = "Kind/Luthier-Press"

MAIN_SRC_LABELS = {SRC_APERTO_CHOERE, SRC_APERTO_VENUES, SRC_GMAIL_NETWORK, SRC_GMAIL_NEWSLETTER}
BTEB_LABELS = {LABEL_BTEB, SRC_BTEB_CRM, SRC_BTEB_MAIL}

HO_SYNC_START = "--- [HO-SYNC] ---"
HO_SYNC_END = "--- [/HO-SYNC] ---"

REQUIRED_CONTACTS_SCOPE = "https://www.googleapis.com/auth/contacts"
UNION_LOGIN_SCOPES = ",".join([
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/documents",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/contacts",
])

CREATE_BATCH_SIZE = 50
UPDATE_BATCH_SIZE = 50
DELETE_BATCH_SIZE = 200
GROUP_MEMBER_BATCH_SIZE = 400
MUTATE_PACE_SECONDS = 0.3

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
NOISE_LOCAL_SUBSTRS = (
    "noreply",
    "no-reply",
    "donotreply",
    "do-not-reply",
    "mailer-daemon",
    "postmaster",
    "bounce",
    "notifications@",
    "notification@",
    "newsletter@",
    "automated@",
    "daemon@",
)
NOISE_DOMAIN_SUBSTRS = (
    "facebookmail.com",
    "notifications.google.com",
    "calendar-notification.google.com",
    "accounts.google.com",
    "bounce.",
    "amazonses.com",
    "mailchimpapp.com",
    "sendgrid.net",
)

READ_PERSON_FIELDS = (
    "names,emailAddresses,phoneNumbers,organizations,addresses,urls,"
    "biographies,userDefined,memberships,metadata"
)
UPDATE_MASK = (
    "names,emailAddresses,phoneNumbers,organizations,addresses,urls,"
    "biographies,userDefined"
)

DEFAULT_SOURCE_PATHS = {
    "aperto_dir": Path("~/Projects/aperto-artists-management").expanduser(),
    "bteb_dir": Path("~/Projects/bteb-management-agency").expanduser(),
    "gmail_15y_db": Path("~/Projects/homeoffice-assistant/data/contacts_15y/homeoffice_contacts_15y.sqlite").expanduser(),
    "bteb_mail_db": Path("~/Library/Application Support/bteb-mail/index.sqlite").expanduser(),
    "agenda_db": Path("~/Projects/homeoffice-assistant/data/contacts_15y/google_contacts_agenda.sqlite").expanduser(),
    "report_path": Path("~/Projects/homeoffice-assistant/data/contacts_15y/GOOGLE_CONTACTS_DRYRUN_REPORT.md").expanduser(),
    "harvests_dir": Path("~/Projects/homeoffice-assistant/data/contacts_15y/harvests").expanduser(),
}


@dataclass
class ContactObservation:
    """Single source observation before domain deduplication."""

    domain: str  # "main" | "bteb"
    primary_email: str
    extra_emails: list[str] = field(default_factory=list)
    display_name: str = ""
    organization: str = ""
    role_title: str = ""
    phone: str = ""
    address: str = ""
    city_region: str = ""
    country: str = ""
    website: str = ""
    source_label: str = ""
    extra_labels: list[str] = field(default_factory=list)
    kind_labels: list[str] = field(default_factory=list)
    warmth: str = ""
    language: str = ""
    roster_fit: str = ""
    status: str = ""
    sent_count: int = 0
    recv_count: int = 0
    first_year: int | None = None
    last_year: int | None = None
    last_interaction_date: str = ""
    last_subject: str = ""
    details: str = ""
    verify_flag: bool = False
    fallback_slug: str = ""


@dataclass
class StagedContact:
    """Unified, deduplicated, firewall-checked contact ready for staging/sync."""

    dedup_key: str
    domain: str
    primary_email: str
    extra_emails: list[str]
    display_name: str
    organization: str
    role_title: str
    phone: str
    address: str
    city_region: str
    country: str
    websites: list[str]
    labels: list[str]
    provenance: list[str]
    kinds: list[str]
    warmth: str
    language: str
    roster_fit: str
    status: str
    sent_count: int
    recv_count: int
    first_year: int | None
    last_year: int | None
    last_interaction_date: str
    last_subject: str
    details: list[str]
    verify_flag: bool
    ho_notes_block: str
    user_defined: dict[str, str]
    payload_hash: str


# ---------------------------------------------------------------------------
# Pure Helpers
# ---------------------------------------------------------------------------

def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def extract_emails(raw: str) -> list[str]:
    """Extract normalized unique valid email addresses from free text."""
    if not raw:
        return []
    seen: list[str] = []
    seen_set: set[str] = set()
    for match in EMAIL_RE.findall(raw):
        addr = match.strip().strip(".,;:<>\"'()").lower()
        if addr and addr not in seen_set:
            seen_set.add(addr)
            seen.append(addr)
    return seen


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return cleaned[:80] or "unnamed"


def _is_noise_email(addr: str, self_emails: set[str]) -> bool:
    low = (addr or "").strip().lower()
    if not low or "@" not in low:
        return True
    if low in self_emails:
        return True
    if any(tok in low for tok in NOISE_LOCAL_SUBSTRS):
        return True
    domain = low.split("@", 1)[1]
    return any(tok in domain for tok in NOISE_DOMAIN_SUBSTRS)


def _name_from_email(addr: str) -> str:
    if not addr or "@" not in addr:
        return addr or ""
    local = addr.split("@", 1)[0]
    parts = [p for p in re.split(r"[._\-]+", local) if p and not p.isdigit()]
    if not parts:
        return local
    return " ".join(p.capitalize() for p in parts[:4])


def _is_generic_name(name: str, email_addr: str) -> bool:
    if not name or not name.strip():
        return True
    n = name.strip().lower()
    if "@" in n:
        return True
    if email_addr and n == email_addr.split("@", 1)[0].lower():
        return True
    if email_addr and n == _name_from_email(email_addr).lower():
        return True
    return False


def _pick_better_name(cur: str, cand: str, email_addr: str) -> str:
    cur_c = (cur or "").strip()
    cand_c = (cand or "").strip()
    if not cur_c:
        return cand_c
    if not cand_c:
        return cur_c
    cur_gen = _is_generic_name(cur_c, email_addr)
    cand_gen = _is_generic_name(cand_c, email_addr)
    if cur_gen and not cand_gen:
        return cand_c
    if not cur_gen and cand_gen:
        return cur_c
    if len(cand_c) > len(cur_c) and cur_c.lower() in cand_c.lower():
        return cand_c
    return cur_c


def map_relationship_to_kinds(relationship: str, bucket: str = "") -> list[str]:
    """Map vault relationship string + bucket to canonical Kind/* labels."""
    rel = (relationship or "").strip().lower()
    b = (bucket or "").strip().upper()
    kinds: list[str] = []

    if rel.startswith("past host"):
        kinds.append(KIND_PAST_HOST)
    if rel.startswith("promoter") or "curator" in rel:
        kinds.append(KIND_PROMOTER)
    if rel.startswith("ensemble leader") or rel.startswith("colleague"):
        kinds.append(KIND_MUSICIAN)
    if rel.startswith("audience"):
        kinds.append(KIND_FRIEND)
    if rel.startswith("academic"):
        kinds.append(KIND_ACADEMIC)
    if rel.startswith("student"):
        kinds.append(KIND_STUDENT)
    if rel.startswith("luthier") or rel.startswith("press"):
        kinds.append(KIND_LUTHIER_PRESS)
    if "choir" in rel or "chor" in rel or "kantorei" in rel:
        kinds.append(KIND_CHOIR)

    if not kinds:
        if b == "NEWSLETTER":
            kinds.append(KIND_FRIEND)
        else:
            kinds.append(KIND_PROMOTER)
    return sorted(set(kinds))


def extract_ast_constants(py_path: Path, target_names: set[str]) -> dict[str, Any]:
    """Safely extract top-level literal/constant assignments without executing imports."""
    tree = ast.parse(py_path.read_text(encoding="utf-8"))
    env: dict[str, Any] = {}

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            raise KeyError(node.id)
        if isinstance(node, ast.List):
            return [_eval(x) for x in node.elts]
        if isinstance(node, ast.Tuple):
            return tuple(_eval(x) for x in node.elts)
        if isinstance(node, ast.Dict):
            out: dict[Any, Any] = {}
            for k, v in zip(node.keys, node.values):
                if k is None:
                    out.update(_eval(v))
                else:
                    out[_eval(k)] = _eval(v)
            return out
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return _eval(node.left) + _eval(node.right)
        raise ValueError(f"Unsupported AST node: {type(node).__name__}")

    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            name = stmt.targets[0].id
            try:
                env[name] = _eval(stmt.value)
            except Exception:
                continue

    return {k: env[k] for k in target_names if k in env}


def _load_json_contact_updates(aperto_dir: Path) -> dict[str, dict[str, Any]]:
    upd_path = aperto_dir / "contact_updates.json"
    if not upd_path.is_file():
        return {}
    try:
        raw = json.loads(upd_path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# Source Loaders
# ---------------------------------------------------------------------------

def load_aperto_choere(aperto_dir: Path) -> list[ContactObservation]:
    """Load 144 Chöre Deutschland from choere_deutschland.py + contact_updates.json."""
    py_path = aperto_dir / "choere_deutschland.py"
    if not py_path.is_file():
        return []
    data = extract_ast_constants(py_path, {"CHOERE_ROWS"})
    rows = data.get("CHOERE_ROWS") or []
    updates = _load_json_contact_updates(aperto_dir)

    out: list[ContactObservation] = []
    for row in rows:
        (
            name, city, state, ctype, email_raw, contact_person, address, phone,
            _tier, roster, _prog, status, notes, source,
        ) = row
        upd = updates.get(name) or {}
        if upd.get("email"):
            email_raw = upd["email"]
        if upd.get("status"):
            status = upd["status"]
        if upd.get("note"):
            notes = f"{notes} CONTACT: {upd['note'].strip()}".strip()
        if upd.get("source"):
            source = upd["source"]

        emails = extract_emails(email_raw)
        primary = emails[0] if emails else ""
        extra = emails[1:] if len(emails) > 1 else []
        verify = "[VERIFY]" in f"{email_raw} {city} {notes}".upper() or "needs verification" in status.lower()
        city_clean = city.replace("[VERIFY city]", "").strip()
        city_region = f"{city_clean}, {state}".strip(", ") if city_clean else state
        display_name = contact_person.strip() if contact_person.strip() else name
        org = name if contact_person.strip() else name

        detail_parts = [f"Chortyp: {ctype}"]
        if notes:
            detail_parts.append(notes)
        if source and source.startswith("http"):
            detail_parts.append(f"Source: {source}")

        out.append(
            ContactObservation(
                domain="main",
                primary_email=primary,
                extra_emails=extra,
                display_name=display_name,
                organization=org,
                role_title=ctype,
                phone=(phone or "").strip(),
                address=(address or "").strip(),
                city_region=city_region,
                country="DE",
                website=source if (source or "").startswith("http") else "",
                source_label=SRC_APERTO_CHOERE,
                kind_labels=[KIND_CHOIR],
                warmth="Warm" if "warm" in status.lower() else status,
                language="DE",
                roster_fit=(roster or "").strip(),
                status=status,
                details=" | ".join(detail_parts),
                verify_flag=verify or not bool(primary),
                fallback_slug=f"aperto-choir-{_slugify(name)}",
            )
        )
    return out


def load_aperto_venues(aperto_dir: Path) -> list[ContactObservation]:
    """Load Aperto Berlin/Europe EXTRA_VENUES and Italy ITALY_ROWS + overrides."""
    out: list[ContactObservation] = []
    updates = _load_json_contact_updates(aperto_dir)

    crm_path = aperto_dir / "build_agency_crm.py"
    if crm_path.is_file():
        crm_data = extract_ast_constants(crm_path, {"EXTRA_VENUES"})
        extra_venues = crm_data.get("EXTRA_VENUES") or {}
        for _level, rows in extra_venues.items():
            for row in rows:
                (
                    promoter, city_country, venue, _tier, direction, email_raw,
                    _window, roster, _prog, status, lang, notes, source, _vdate,
                ) = row
                upd = updates.get(promoter) or {}
                if upd.get("email"):
                    email_raw = upd["email"]
                if upd.get("status"):
                    status = upd["status"]
                if upd.get("note"):
                    notes = f"{notes} CONTACT: {upd['note'].strip()}".strip()
                if upd.get("source"):
                    source = upd["source"]

                emails = extract_emails(f"{email_raw} {notes}")
                primary = emails[0] if emails else ""
                extra = emails[1:] if len(emails) > 1 else []
                verify = "[VERIFY]" in f"{email_raw} {direction}".upper() or "needs verification" in status.lower()
                kinds = [KIND_PROMOTER]
                if "warm" in status.lower():
                    kinds.append(KIND_PAST_HOST)

                city_parts = [p.strip() for p in city_country.split("/")]
                city_reg = city_parts[0] if city_parts else city_country
                country = city_parts[1] if len(city_parts) > 1 else ""

                out.append(
                    ContactObservation(
                        domain="main",
                        primary_email=primary,
                        extra_emails=extra,
                        display_name=promoter,
                        organization=promoter,
                        role_title=(direction or "").strip(),
                        address=(venue or "").strip(),
                        city_region=city_reg,
                        country=country,
                        website=source if (source or "").startswith("http") else "",
                        source_label=SRC_APERTO_VENUES,
                        kind_labels=sorted(set(kinds)),
                        warmth="Warm" if "warm" in status.lower() else status,
                        language=(lang or "").strip(),
                        roster_fit=(roster or "").strip(),
                        status=status,
                        details=notes,
                        verify_flag=verify or not bool(primary),
                        fallback_slug=f"aperto-venue-{_slugify(promoter)}",
                    )
                )

    italy_path = aperto_dir / "italy_venues.py"
    if italy_path.is_file():
        it_data = extract_ast_constants(italy_path, {"ITALY_ROWS", "CONTACT_UPDATES"})
        italy_rows = it_data.get("ITALY_ROWS") or []
        in_file_upd = it_data.get("CONTACT_UPDATES") or {}
        for row in italy_rows:
            (
                name, city, region, country, _dist, venue, _tier, direction,
                email_raw, _window, roster, _prog, status, lang, notes, source, _mapnote,
            ) = row
            if name in in_file_upd:
                new_email, new_status, extra_note = in_file_upd[name]
                email_raw = new_email
                status = new_status
                if extra_note:
                    notes = f"{notes} CONTACT: {extra_note}".strip()
            upd = updates.get(name) or {}
            if upd.get("email"):
                email_raw = upd["email"]
            if upd.get("status"):
                status = upd["status"]
            if upd.get("note"):
                notes = f"{notes} CONTACT: {upd['note'].strip()}".strip()
            if upd.get("source"):
                source = upd["source"]

            emails = extract_emails(f"{email_raw} {notes}")
            primary = emails[0] if emails else ""
            extra = emails[1:] if len(emails) > 1 else []
            verify = "[VERIFY]" in f"{email_raw} {notes}".upper() or "needs verification" in status.lower()
            kinds = [KIND_PROMOTER]
            if "warm" in status.lower():
                kinds.append(KIND_PAST_HOST)

            out.append(
                ContactObservation(
                    domain="main",
                    primary_email=primary,
                    extra_emails=extra,
                    display_name=name,
                    organization=name,
                    role_title=(direction or "").strip(),
                    address=(venue or "").strip(),
                    city_region=f"{city}, {region}".strip(", "),
                    country=country,
                    website=source if (source or "").startswith("http") else "",
                    source_label=SRC_APERTO_VENUES,
                    kind_labels=sorted(set(kinds)),
                    warmth="Warm" if "warm" in status.lower() else status,
                    language=(lang or "IT").strip(),
                    roster_fit=(roster or "").strip(),
                    status=status,
                    details=notes,
                    verify_flag=verify or not bool(primary),
                    fallback_slug=f"aperto-italy-{_slugify(name)}",
                )
            )
    return out


def _index_gmail_last_interactions(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """Scan messages table once to map lowercase email -> (ISO date, last subject)."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "messages" not in tables:
        return {}
    latest: dict[str, tuple[int, str]] = {}
    rows = conn.execute("SELECT internal_ts, from_raw, to_raw, cc_raw, subject FROM messages")
    for ts, f_raw, t_raw, c_raw, subj in rows:
        if not ts:
            continue
        ts_i = int(ts)
        subj_s = (subj or "").strip()
        for _disp, addr in email.utils.getaddresses([f_raw or "", t_raw or "", c_raw or ""]):
            addr_l = (addr or "").strip().lower()
            if not addr_l or "@" not in addr_l:
                continue
            prev = latest.get(addr_l)
            if prev is None or ts_i > prev[0]:
                latest[addr_l] = (ts_i, subj_s)

    out: dict[str, tuple[str, str]] = {}
    for addr_l, (ts_i, subj_s) in latest.items():
        iso_d = datetime.fromtimestamp(ts_i, tz=timezone.utc).strftime("%Y-%m-%d")
        out[addr_l] = (iso_d, subj_s)
    return out


def load_gmail_15y(db_path: Path) -> list[ContactObservation]:
    """Load PROPOSE, NEWSLETTER, and BTEB_ISOLATED contacts from 15-year SQLite vault."""
    if not db_path.is_file():
        return []
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        last_map = _index_gmail_last_interactions(conn)
        rows = conn.execute(
            "SELECT email, name, role_title, organization, city_country, project_scope, "
            "bucket, relationship, roster_fit, language, warmth_tier, "
            "sent_count, recv_count, first_year, last_year, works_and_places, sample_subjects "
            "FROM homeoffice_contacts WHERE bucket IN ('PROPOSE', 'NEWSLETTER', 'BTEB_ISOLATED')"
        ).fetchall()
    finally:
        conn.close()

    out: list[ContactObservation] = []
    for r in rows:
        addr = (r["email"] or "").strip().lower()
        if not addr or "@" not in addr:
            continue
        bucket = (r["bucket"] or "").strip().upper()
        rel = (r["relationship"] or "").strip()

        if bucket == "BTEB_ISOLATED":
            domain = "bteb"
            src_label = SRC_BTEB_MAIL
            extra_labels = [LABEL_BTEB]
        elif bucket == "NEWSLETTER":
            domain = "main"
            src_label = SRC_GMAIL_NEWSLETTER
            extra_labels = []
        else:
            domain = "main"
            src_label = SRC_GMAIL_NETWORK
            extra_labels = []

        kinds = map_relationship_to_kinds(rel, bucket)
        if "afam" in (r["project_scope"] or "").lower() and KIND_ACADEMIC not in kinds:
            kinds.append(KIND_ACADEMIC)

        last_date, last_subj = last_map.get(addr, ("", ""))
        if not last_subj and r["sample_subjects"]:
            last_subj = str(r["sample_subjects"]).splitlines()[0].strip()[:160]

        city_country = (r["city_country"] or "").strip()
        country = ""
        if "," in city_country:
            parts = [p.strip() for p in city_country.split(",")]
            if len(parts[-1]) == 2 and parts[-1].isalpha():
                country = parts[-1].upper()

        details = []
        if rel:
            details.append(f"Rel: {rel}")
        if r["works_and_places"]:
            details.append(str(r["works_and_places"]).strip())

        out.append(
            ContactObservation(
                domain=domain,
                primary_email=addr,
                display_name=(r["name"] or "").strip() or _name_from_email(addr),
                organization=(r["organization"] or "").strip(),
                role_title=(r["role_title"] or "").strip(),
                city_region=city_country,
                country=country,
                source_label=src_label,
                extra_labels=extra_labels,
                kind_labels=sorted(set(kinds)),
                warmth=(r["warmth_tier"] or "").strip(),
                language=(r["language"] or "").strip(),
                roster_fit=(r["roster_fit"] or "").strip(),
                status=bucket,
                sent_count=int(r["sent_count"] or 0),
                recv_count=int(r["recv_count"] or 0),
                first_year=int(r["first_year"]) if r["first_year"] else None,
                last_year=int(r["last_year"]) if r["last_year"] else None,
                last_interaction_date=last_date,
                last_subject=last_subj,
                details=" | ".join(details),
                fallback_slug=f"gmail-{_slugify(addr)}",
            )
        )
    return out


def load_bteb_crm(bteb_dir: Path) -> list[ContactObservation]:
    """Load 74 BTEB prospects from bteb-management-agency/build_crm.py (isolated domain)."""
    py_path = bteb_dir / "build_crm.py"
    if not py_path.is_file():
        return []
    data = extract_ast_constants(py_path, {"DATA"})
    geo = data.get("DATA") or {}

    out: list[ContactObservation] = []
    for _level, rows in geo.items():
        for row in rows:
            (
                festival, city_country, venue, director, email_raw, _window,
                programme, _lineup, status, notes, source, _checked,
            ) = row
            emails = extract_emails(f"{email_raw} {notes}")
            primary = emails[0] if emails else ""
            extra = emails[1:] if len(emails) > 1 else []
            verify = "[VERIFY]" in f"{email_raw} {director}".upper() or "prüfen" in status.lower()
            kinds = [KIND_PROMOTER]
            if "warm" in status.lower():
                kinds.append(KIND_PAST_HOST)

            city_parts = [p.strip() for p in city_country.split("/")]
            city_reg = city_parts[0] if city_parts else city_country
            country = city_parts[1] if len(city_parts) > 1 else ""

            lang = ""
            m_lang = re.search(r"Sprache:\s*([A-Z/]+)", notes or "")
            if m_lang:
                lang = m_lang.group(1)

            out.append(
                ContactObservation(
                    domain="bteb",
                    primary_email=primary,
                    extra_emails=extra,
                    display_name=festival,
                    organization=festival,
                    role_title=(director or "").strip(),
                    address=(venue or "").strip(),
                    city_region=city_reg,
                    country=country,
                    website=source if (source or "").startswith("http") else "",
                    source_label=SRC_BTEB_CRM,
                    extra_labels=[LABEL_BTEB],
                    kind_labels=sorted(set(kinds)),
                    warmth="Warm" if "warm" in status.lower() else status,
                    language=lang or "DE",
                    roster_fit=(programme or "").strip(),
                    status=status,
                    details=notes or "",
                    verify_flag=verify or not bool(primary),
                    fallback_slug=f"bteb-crm-{_slugify(festival)}",
                )
            )
    return out


def load_bteb_mail(bteb_mail_db: Path, self_emails: set[str] | None = None) -> list[ContactObservation]:
    """Load unique counterparties from local bteb-mail IMAP SQLite index."""
    if not bteb_mail_db.is_file():
        return []
    self_set = {e.strip().lower() for e in (self_emails or set()) if e and "@" in e}
    self_set.add("management@bteb.de")

    conn = sqlite3.connect(str(bteb_mail_db))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT folder, date, from_addr, to_addr, subject FROM messages "
            "WHERE folder IN ('INBOX', 'Sent')"
        ).fetchall()
    finally:
        conn.close()

    agg: dict[str, dict[str, Any]] = {}
    for r in rows:
        folder = r["folder"]
        date_s = (r["date"] or "").strip()
        date_iso = date_s[:10] if len(date_s) >= 10 and date_s[4:5] == "-" else ""
        yr: int | None = None
        if date_iso[:4].isdigit():
            yr = int(date_iso[:4])
        subj = (r["subject"] or "").strip()

        raw_field = r["from_addr"] if folder == "INBOX" else r["to_addr"]
        for disp, addr in email.utils.getaddresses([raw_field or ""]):
            addr_l = (addr or "").strip().lower()
            if _is_noise_email(addr_l, self_set):
                continue
            rec = agg.setdefault(
                addr_l,
                {
                    "name": "",
                    "sent": 0,
                    "recv": 0,
                    "first_year": None,
                    "last_year": None,
                    "last_date": "",
                    "last_subj": "",
                },
            )
            if disp and disp.strip():
                rec["name"] = _pick_better_name(rec["name"], disp.strip(), addr_l)
            if folder == "Sent":
                rec["sent"] += 1
            else:
                rec["recv"] += 1
            if yr is not None:
                rec["first_year"] = yr if rec["first_year"] is None else min(rec["first_year"], yr)
                rec["last_year"] = yr if rec["last_year"] is None else max(rec["last_year"], yr)
            if date_iso and date_iso >= rec["last_date"]:
                rec["last_date"] = date_iso
                rec["last_subj"] = subj[:160]

    out: list[ContactObservation] = []
    for addr_l, rec in sorted(agg.items()):
        kinds = [KIND_PROMOTER]
        if rec["sent"] >= 1 and rec["recv"] >= 1:
            kinds.append(KIND_PAST_HOST)
        warmth = "Warm (2-way)" if (rec["sent"] >= 1 and rec["recv"] >= 1) else "Inbound/Outbound"
        out.append(
            ContactObservation(
                domain="bteb",
                primary_email=addr_l,
                display_name=rec["name"] or _name_from_email(addr_l),
                source_label=SRC_BTEB_MAIL,
                extra_labels=[LABEL_BTEB],
                kind_labels=sorted(set(kinds)),
                warmth=warmth,
                language="DE",
                status="BTEB Mail",
                sent_count=rec["sent"],
                recv_count=rec["recv"],
                first_year=rec["first_year"],
                last_year=rec["last_year"],
                last_interaction_date=rec["last_date"],
                last_subject=rec["last_subj"],
                details=f"BTEB IMAP counterparty ({rec['sent']} sent / {rec['recv']} recv)",
                fallback_slug=f"bteb-mail-{_slugify(addr_l)}",
            )
        )
    return out


# ---------------------------------------------------------------------------
# Unification, Firewall & Formatting
# ---------------------------------------------------------------------------

def _render_ho_notes_block(c: StagedContact) -> str:
    years = ""
    if c.first_year or c.last_year:
        years = f"{c.first_year or '?'}-{c.last_year or '?'}"
    inter_parts = []
    if c.sent_count or c.recv_count:
        inter_parts.append(f"{c.sent_count} sent / {c.recv_count} recv")
    if years:
        inter_parts.append(f"years {years}")
    if c.last_interaction_date:
        inter_parts.append(f"last {c.last_interaction_date}")
    if c.last_subject:
        inter_parts.append(f"subj: {c.last_subject[:120]}")

    lines = [
        HO_SYNC_START,
        f"Domain: {c.domain.upper()}",
        f"Provenance: {', '.join(c.provenance)}",
        f"Kind: {', '.join(c.kinds)}",
        f"Warmth: {c.warmth or 'Unknown'} | Status: {c.status or 'Active'}",
        f"Language: {c.language or '?'} | Region: {c.city_region or '?'} ({c.country or '?'})",
    ]
    if c.roster_fit:
        lines.append(f"Roster / Fit: {c.roster_fit}")
    if inter_parts:
        lines.append(f"Interactions: {' · '.join(inter_parts)}")
    if c.verify_flag:
        lines.append("Flag: [VERIFY]")
    if c.details:
        joined_details = " || ".join(c.details)[:1200]
        lines.append(f"Details: {joined_details}")
    lines.append(HO_SYNC_END)
    return "\n".join(lines)


def _merge_observations_group(domain: str, dedup_key: str, obs_list: list[ContactObservation], is_overlap: bool) -> StagedContact:
    primary_email = next((o.primary_email for o in obs_list if o.primary_email), "")
    extra_emails: list[str] = []
    seen_em = {primary_email} if primary_email else set()
    for o in obs_list:
        for e in [o.primary_email, *o.extra_emails]:
            if e and e not in seen_em:
                seen_em.add(e)
                extra_emails.append(e)

    display_name = ""
    organization = ""
    role_title = ""
    phone = ""
    address = ""
    city_region = ""
    country = ""
    websites: list[str] = []
    seen_web: set[str] = set()
    labels: set[str] = {MASTER_GROUP}
    provenance: set[str] = set()
    kinds: set[str] = set()
    warmths: list[str] = []
    langs: list[str] = []
    rosters: list[str] = []
    statuses: list[str] = []
    details: list[str] = []
    verify_flag = False
    sent_count = 0
    recv_count = 0
    first_year: int | None = None
    last_year: int | None = None
    last_date = ""
    last_subj = ""

    for o in obs_list:
        display_name = _pick_better_name(display_name, o.display_name, primary_email)
        if o.organization and len(o.organization) > len(organization):
            organization = o.organization
        if o.role_title and len(o.role_title) > len(role_title):
            role_title = o.role_title
        if o.phone and not phone:
            phone = o.phone
        if o.address and len(o.address) > len(address):
            address = o.address
        if o.city_region and len(o.city_region) > len(city_region):
            city_region = o.city_region
        if o.country and not country:
            country = o.country
        if o.website and o.website not in seen_web:
            seen_web.add(o.website)
            websites.append(o.website)
        if o.source_label:
            labels.add(o.source_label)
            provenance.add(o.source_label)
        labels.update(x for x in o.extra_labels if x)
        for k in o.kind_labels:
            labels.add(k)
            kinds.add(k)
        if o.warmth and o.warmth not in warmths:
            warmths.append(o.warmth)
        if o.language and o.language not in langs:
            langs.append(o.language)
        if o.roster_fit and o.roster_fit not in rosters:
            rosters.append(o.roster_fit)
        if o.status and o.status not in statuses:
            statuses.append(o.status)
        if o.details and o.details not in details:
            details.append(o.details)
        verify_flag = verify_flag or o.verify_flag
        sent_count = max(sent_count, o.sent_count)
        recv_count = max(recv_count, o.recv_count)
        if o.first_year is not None:
            first_year = o.first_year if first_year is None else min(first_year, o.first_year)
        if o.last_year is not None:
            last_year = o.last_year if last_year is None else max(last_year, o.last_year)
        if o.last_interaction_date and o.last_interaction_date >= last_date:
            last_date = o.last_interaction_date
            if o.last_subject:
                last_subj = o.last_subject
        elif o.last_subject and not last_subj:
            last_subj = o.last_subject

    if domain == "bteb":
        labels.add(LABEL_BTEB)
        if is_overlap and display_name and "[BTEB]" not in display_name:
            display_name = f"{display_name} [BTEB]"
        if is_overlap and organization and "[BTEB]" not in organization:
            organization = f"{organization} [BTEB]"

    if not display_name:
        display_name = organization or _name_from_email(primary_email) or dedup_key

    inter_summary = ""
    if sent_count or recv_count or last_date:
        inter_summary = f"{sent_count}s/{recv_count}r" + (f" ({last_date})" if last_date else "")

    user_defined = {
        "HO:Domain": domain,
        "HO:Provenance": ", ".join(sorted(provenance)),
        "HO:Kind": ", ".join(sorted(kinds)),
        "HO:Warmth": " / ".join(warmths[:2]),
        "HO:Language": ", ".join(langs[:3]),
        "HO:Region": f"{city_region} ({country})".strip(" ()"),
        "HO:RosterFit": "; ".join(rosters[:2])[:200],
        "HO:Interactions": inter_summary,
    }
    user_defined = {k: v for k, v in user_defined.items() if v}

    staged = StagedContact(
        dedup_key=dedup_key,
        domain=domain,
        primary_email=primary_email,
        extra_emails=extra_emails,
        display_name=display_name,
        organization=organization,
        role_title=role_title,
        phone=phone,
        address=address,
        city_region=city_region,
        country=country,
        websites=websites,
        labels=sorted(labels),
        provenance=sorted(provenance),
        kinds=sorted(kinds),
        warmth=" / ".join(warmths),
        language=", ".join(langs),
        roster_fit="; ".join(rosters),
        status=" / ".join(statuses),
        sent_count=sent_count,
        recv_count=recv_count,
        first_year=first_year,
        last_year=last_year,
        last_interaction_date=last_date,
        last_subject=last_subj,
        details=details,
        verify_flag=verify_flag,
        ho_notes_block="",
        user_defined=user_defined,
        payload_hash="",
    )
    staged.ho_notes_block = _render_ho_notes_block(staged)
    hash_src = json.dumps(
        {
            "dedup_key": staged.dedup_key,
            "domain": staged.domain,
            "primary_email": staged.primary_email,
            "extra_emails": staged.extra_emails,
            "display_name": staged.display_name,
            "organization": staged.organization,
            "role_title": staged.role_title,
            "phone": staged.phone,
            "address": staged.address,
            "city_region": staged.city_region,
            "country": staged.country,
            "websites": staged.websites,
            "labels": staged.labels,
            "ho_notes_block": staged.ho_notes_block,
            "user_defined": staged.user_defined,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    staged.payload_hash = hashlib.sha256(hash_src.encode("utf-8")).hexdigest()
    return staged


def assert_firewall(staged_contacts: list[StagedContact]) -> None:
    """Enforce mechanical BTEB <-> Aperto isolation on every staged contact."""
    for c in staged_contacts:
        label_set = set(c.labels)
        has_main = bool(label_set & MAIN_SRC_LABELS) or any(
            lb.startswith("Src/Aperto") or lb.startswith("Src/Gmail-15y") for lb in label_set
        )
        has_bteb = bool(label_set & BTEB_LABELS) or any(lb.startswith("Src/BTEB") for lb in label_set)
        if has_main and has_bteb:
            raise AssertionError(f"Firewall violation in {c.dedup_key}: {c.labels}")
        if c.domain == "bteb" and has_main:
            raise AssertionError(f"Main source leaked into BTEB domain: {c.dedup_key}")
        if c.domain == "bteb" and LABEL_BTEB not in label_set:
            raise AssertionError(f"BTEB contact missing BTEB isolation label: {c.dedup_key}")
        if c.domain == "main" and has_bteb:
            raise AssertionError(f"BTEB label leaked into main domain: {c.dedup_key}")


def build_staged_contacts(observations: list[ContactObservation]) -> tuple[list[StagedContact], dict[str, Any]]:
    """Deduplicate within each domain, detect firewall overlaps, and assert isolation."""
    grouped: dict[tuple[str, str], list[ContactObservation]] = {}
    main_emails: set[str] = set()
    bteb_emails: set[str] = set()

    for o in observations:
        if o.domain not in ("main", "bteb"):
            raise ValueError(f"Invalid domain: {o.domain}")
        if o.primary_email:
            key = f"{o.domain}:{o.primary_email}"
            if o.domain == "main":
                main_emails.add(o.primary_email)
            else:
                bteb_emails.add(o.primary_email)
        else:
            key = f"{o.domain}:noemail:{o.fallback_slug or _slugify(o.display_name)}"
        grouped.setdefault((o.domain, key), []).append(o)

    overlaps = sorted(main_emails & bteb_emails)
    overlap_set = set(overlaps)

    staged: list[StagedContact] = []
    multi_source_merges = 0
    for (domain, dedup_key), obs_list in sorted(grouped.items()):
        if len({o.source_label for o in obs_list if o.source_label}) > 1:
            multi_source_merges += 1
        em = obs_list[0].primary_email
        staged.append(_merge_observations_group(domain, dedup_key, obs_list, is_overlap=(em in overlap_set)))

    assert_firewall(staged)

    label_counts: dict[str, int] = {}
    domain_counts: dict[str, int] = {"main": 0, "bteb": 0}
    no_email_count = 0
    for c in staged:
        domain_counts[c.domain] = domain_counts.get(c.domain, 0) + 1
        if not c.primary_email:
            no_email_count += 1
        for lb in c.labels:
            label_counts[lb] = label_counts.get(lb, 0) + 1

    stats = {
        "raw_observations": len(observations),
        "staged_total": len(staged),
        "by_domain": domain_counts,
        "by_label": dict(sorted(label_counts.items())),
        "multi_source_merges": multi_source_merges,
        "without_email": no_email_count,
        "firewall_overlaps": overlaps,
        "firewall_overlap_count": len(overlaps),
    }
    return staged, stats


# ---------------------------------------------------------------------------
# Local SQLite Staging & Sync Ledger (0600)
# ---------------------------------------------------------------------------

def _connect_agenda_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(db_path.parent, 0o700)
    except OSError:
        pass
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS staged_contacts (
            dedup_key TEXT PRIMARY KEY,
            domain TEXT NOT NULL,
            primary_email TEXT,
            extra_emails_json TEXT NOT NULL,
            display_name TEXT NOT NULL,
            organization TEXT,
            role_title TEXT,
            phone TEXT,
            address TEXT,
            city_region TEXT,
            country TEXT,
            websites_json TEXT NOT NULL,
            labels_json TEXT NOT NULL,
            provenance_json TEXT NOT NULL,
            kinds_json TEXT NOT NULL,
            warmth TEXT,
            language TEXT,
            roster_fit TEXT,
            status TEXT,
            sent_count INTEGER DEFAULT 0,
            recv_count INTEGER DEFAULT 0,
            first_year INTEGER,
            last_year INTEGER,
            last_interaction_date TEXT,
            last_subject TEXT,
            ho_notes_block TEXT NOT NULL,
            user_defined_json TEXT NOT NULL,
            verify_flag INTEGER DEFAULT 0,
            payload_hash TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS google_sync_map (
            dedup_key TEXT PRIMARY KEY,
            domain TEXT NOT NULL,
            primary_email TEXT,
            resource_name TEXT NOT NULL,
            etag TEXT,
            created_by_sync INTEGER DEFAULT 0,
            last_synced_hash TEXT,
            last_synced_at TEXT
        );
        CREATE TABLE IF NOT EXISTS google_groups (
            label_name TEXT PRIMARY KEY,
            resource_name TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS sync_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT NOT NULL,
            mode TEXT NOT NULL,
            stats_json TEXT NOT NULL
        );
        """
    )
    conn.commit()
    try:
        os.chmod(db_path, 0o600)
    except OSError:
        pass
    return conn


def save_staged_contacts(db_path: Path, staged: list[StagedContact], stats: dict[str, Any]) -> None:
    """Persist staged contacts snapshot cleanly into local SQLite DB (0600)."""
    now = _utc_now()
    conn = _connect_agenda_db(db_path)
    try:
        conn.execute("DELETE FROM staged_contacts")
        conn.executemany(
            """
            INSERT INTO staged_contacts (
                dedup_key, domain, primary_email, extra_emails_json, display_name,
                organization, role_title, phone, address, city_region, country,
                websites_json, labels_json, provenance_json, kinds_json,
                warmth, language, roster_fit, status, sent_count, recv_count,
                first_year, last_year, last_interaction_date, last_subject,
                ho_notes_block, user_defined_json, verify_flag, payload_hash, updated_at
            ) VALUES (
                ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
            )
            """,
            [
                (
                    c.dedup_key, c.domain, c.primary_email,
                    json.dumps(c.extra_emails, ensure_ascii=False),
                    c.display_name, c.organization, c.role_title, c.phone, c.address,
                    c.city_region, c.country,
                    json.dumps(c.websites, ensure_ascii=False),
                    json.dumps(c.labels, ensure_ascii=False),
                    json.dumps(c.provenance, ensure_ascii=False),
                    json.dumps(c.kinds, ensure_ascii=False),
                    c.warmth, c.language, c.roster_fit, c.status,
                    c.sent_count, c.recv_count, c.first_year, c.last_year,
                    c.last_interaction_date, c.last_subject,
                    c.ho_notes_block,
                    json.dumps(c.user_defined, ensure_ascii=False),
                    1 if c.verify_flag else 0,
                    c.payload_hash, now,
                )
                for c in staged
            ],
        )
        conn.execute(
            "INSERT INTO sync_runs (started_at, mode, stats_json) VALUES (?, ?, ?)",
            (now, "stage", json.dumps(stats, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def load_staged_from_db(db_path: Path, domain_filter: str = "all") -> list[StagedContact]:
    """Read staged contacts back from SQLite staging DB."""
    conn = _connect_agenda_db(db_path)
    try:
        where = "" if domain_filter == "all" else "WHERE domain = ?"
        params = () if domain_filter == "all" else (domain_filter,)
        rows = conn.execute(f"SELECT * FROM staged_contacts {where} ORDER BY dedup_key", params).fetchall()
    finally:
        conn.close()

    out: list[StagedContact] = []
    for r in rows:
        out.append(
            StagedContact(
                dedup_key=r["dedup_key"],
                domain=r["domain"],
                primary_email=r["primary_email"] or "",
                extra_emails=json.loads(r["extra_emails_json"]),
                display_name=r["display_name"],
                organization=r["organization"] or "",
                role_title=r["role_title"] or "",
                phone=r["phone"] or "",
                address=r["address"] or "",
                city_region=r["city_region"] or "",
                country=r["country"] or "",
                websites=json.loads(r["websites_json"]),
                labels=json.loads(r["labels_json"]),
                provenance=json.loads(r["provenance_json"]),
                kinds=json.loads(r["kinds_json"]),
                warmth=r["warmth"] or "",
                language=r["language"] or "",
                roster_fit=r["roster_fit"] or "",
                status=r["status"] or "",
                sent_count=int(r["sent_count"] or 0),
                recv_count=int(r["recv_count"] or 0),
                first_year=r["first_year"],
                last_year=r["last_year"],
                last_interaction_date=r["last_interaction_date"] or "",
                last_subject=r["last_subject"] or "",
                details=[],
                verify_flag=bool(r["verify_flag"]),
                ho_notes_block=r["ho_notes_block"],
                user_defined=json.loads(r["user_defined_json"]),
                payload_hash=r["payload_hash"],
            )
        )
    return out


# ---------------------------------------------------------------------------
# Dry-Run Confidential Audit Report (0600, local only)
# ---------------------------------------------------------------------------

def write_dryrun_report(
    report_path: Path,
    staged: list[StagedContact],
    stats: dict[str, Any],
) -> Path:
    """Write confidential dry-run audit report (mode 0600, gitignored)."""
    lines = [
        "# Google Contacts Agenda — Local Staging & Dry-Run Audit",
        "",
        f"_Generated: {_utc_now()} · Confidential local report (mode 0600, never commit or copy to Brain)_",
        "",
        "## 1. Summary Counts",
        f"- **Raw source observations:** {stats['raw_observations']}",
        f"- **Unified staged contacts:** {stats['staged_total']}",
        f"  - `main` (Aperto + 15y Gmail Network + Newsletter): **{stats['by_domain'].get('main', 0)}**",
        f"  - `bteb` (BTEB CRM + BTEB Mail — isolated): **{stats['by_domain'].get('bteb', 0)}**",
        f"- **Multi-source merges (within same domain):** {stats['multi_source_merges']}",
        f"- **Venues without email (staged with `[VERIFY]` flag):** {stats['without_email']}",
        f"- **Cross-domain firewall overlaps (kept strictly separate):** {stats['firewall_overlap_count']}",
        "",
        "## 2. Label Breakdown",
    ]
    for lb, cnt in stats["by_label"].items():
        lines.append(f"- `{lb}`: **{cnt}**")

    overlaps = stats.get("firewall_overlaps") or []
    lines += ["", f"## 3. Firewall Overlaps ({len(overlaps)})"]
    if not overlaps:
        lines.append("_None detected._")
    else:
        lines.append("_Kept as two separate domain-scoped contacts (`main` vs `[BTEB]`):_")
        for em in overlaps:
            lines.append(f"- `{em}`")

    no_email = [c for c in staged if not c.primary_email]
    lines += ["", f"## 4. Staged Venues Without Email ({len(no_email)})"]
    for c in no_email[:40]:
        lines.append(f"- [{c.domain}] **{c.display_name}** ({c.city_region})")
    if len(no_email) > 40:
        lines.append(f"- _...and {len(no_email) - 40} more._")

    lines += ["", "## 5. Sample Rendered `[HO-SYNC]` Cards (first 5)"]
    for c in staged[:5]:
        lines.append(f"### {c.display_name} (`{c.dedup_key}`)")
        lines.append(f"- Labels: {', '.join(c.labels)}")
        lines.append("```text")
        lines.append(c.ho_notes_block)
        lines.append("```")

    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    try:
        os.chmod(report_path, 0o600)
    except OSError:
        pass
    return report_path


def stage_all_sources(
    cfg: dict[str, Any] | None = None,
    *,
    aperto_dir: Path | None = None,
    bteb_dir: Path | None = None,
    gmail_15y_db: Path | None = None,
    bteb_mail_db: Path | None = None,
    harvests_dir: Path | None = None,
    agenda_db: Path | None = None,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Load all contact sources + approved harvests, unify with firewall guard, save SQLite + dry-run report."""
    from .directory_harvest import load_approved_harvests

    ap_dir = aperto_dir or DEFAULT_SOURCE_PATHS["aperto_dir"]
    bt_dir = bteb_dir or DEFAULT_SOURCE_PATHS["bteb_dir"]
    gm_db = gmail_15y_db or DEFAULT_SOURCE_PATHS["gmail_15y_db"]
    bm_db = bteb_mail_db or DEFAULT_SOURCE_PATHS["bteb_mail_db"]
    hv_dir = harvests_dir or DEFAULT_SOURCE_PATHS["harvests_dir"]
    ag_db = agenda_db or DEFAULT_SOURCE_PATHS["agenda_db"]
    rep = report_path or DEFAULT_SOURCE_PATHS["report_path"]

    self_emails = set(((cfg or {}).get("mail") or {}).get("self_emails") or [])

    observations: list[ContactObservation] = []
    observations.extend(load_aperto_choere(ap_dir))
    observations.extend(load_aperto_venues(ap_dir))
    observations.extend(load_gmail_15y(gm_db))
    observations.extend(load_bteb_crm(bt_dir))
    observations.extend(load_bteb_mail(bm_db, self_emails=self_emails))
    observations.extend(load_approved_harvests(hv_dir))

    staged, stats = build_staged_contacts(observations)
    save_staged_contacts(ag_db, staged, stats)
    write_dryrun_report(rep, staged, stats)
    return {
        "agenda_db": str(ag_db),
        "report_path": str(rep),
        "stats": stats,
    }


def get_agenda_status(agenda_db: Path | None = None) -> dict[str, Any]:
    """Return zero-PII counts from staged_contacts and google_sync_map."""
    dbp = agenda_db or DEFAULT_SOURCE_PATHS["agenda_db"]
    if not dbp.is_file():
        return {"staged": False, "agenda_db": str(dbp)}
    conn = _connect_agenda_db(dbp)
    try:
        total = conn.execute("SELECT COUNT(*) FROM staged_contacts").fetchone()[0]
        by_domain = {
            r[0]: int(r[1])
            for r in conn.execute("SELECT domain, COUNT(*) FROM staged_contacts GROUP BY domain")
        }
        synced = conn.execute("SELECT COUNT(*) FROM google_sync_map").fetchone()[0]
        created = conn.execute("SELECT COUNT(*) FROM google_sync_map WHERE created_by_sync = 1").fetchone()[0]
        groups = conn.execute("SELECT COUNT(*) FROM google_groups").fetchone()[0]
        last_run = conn.execute(
            "SELECT started_at, mode, stats_json FROM sync_runs ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

    last_stats = json.loads(last_run["stats_json"]) if last_run else {}
    return {
        "staged": True,
        "agenda_db": str(dbp),
        "staged_total": int(total),
        "by_domain": by_domain,
        "synced_total": int(synced),
        "created_by_sync": int(created),
        "groups_cached": int(groups),
        "last_run_at": last_run["started_at"] if last_run else "",
        "last_run_mode": last_run["mode"] if last_run else "",
        "by_label": last_stats.get("by_label", {}),
        "multi_source_merges": last_stats.get("multi_source_merges", 0),
        "without_email": last_stats.get("without_email", 0),
        "firewall_overlap_count": last_stats.get("firewall_overlap_count", 0),
    }


# ---------------------------------------------------------------------------
# Non-Destructive Google People API Merge Helpers
# ---------------------------------------------------------------------------

def merge_ho_notes(existing_bio: str, new_ho_block: str) -> str:
    """Replace only the [HO-SYNC] block in Notes, preserving all manual text."""
    bio = (existing_bio or "").rstrip()
    if not bio:
        return new_ho_block
    pattern = re.compile(
        re.escape(HO_SYNC_START) + r".*?" + re.escape(HO_SYNC_END),
        flags=re.DOTALL,
    )
    if pattern.search(bio):
        return pattern.sub(new_ho_block, bio, count=1).rstrip()
    return f"{bio}\n\n{new_ho_block}".rstrip()


def merge_user_defined(existing: list[dict[str, Any]] | None, ho_fields: dict[str, str]) -> list[dict[str, str]]:
    """Keep all non-HO custom fields intact while updating HO:* keys."""
    preserved: list[dict[str, str]] = []
    for item in existing or []:
        k = str(item.get("key") or "").strip()
        v = str(item.get("value") or "").strip()
        if k and not k.startswith("HO:"):
            preserved.append({"key": k, "value": v})
    for k, v in sorted(ho_fields.items()):
        if v:
            preserved.append({"key": k, "value": v})
    return preserved


def build_person_payload(staged: StagedContact, existing_person: dict[str, Any] | None = None) -> dict[str, Any]:
    """Construct People API v1 Person JSON, preserving existing manual data when updating."""
    ex = existing_person or {}

    if ex.get("names"):
        names = ex["names"]
    else:
        names = [{"givenName": staged.display_name}]

    existing_emails = list(ex.get("emailAddresses") or [])
    existing_email_set = {
        str(e.get("value") or "").strip().lower()
        for e in existing_emails
        if e.get("value")
    }
    emails = list(existing_emails)
    for em in [staged.primary_email, *staged.extra_emails]:
        if em and em.lower() not in existing_email_set:
            existing_email_set.add(em.lower())
            emails.append({"value": em, "type": "work"})

    phones = list(ex.get("phoneNumbers") or [])
    if not phones and staged.phone:
        phones = [{"value": staged.phone, "type": "work"}]

    orgs = list(ex.get("organizations") or [])
    if not orgs and (staged.organization or staged.role_title):
        org_obj: dict[str, str] = {}
        if staged.organization:
            org_obj["name"] = staged.organization
        if staged.role_title:
            org_obj["title"] = staged.role_title
        orgs = [org_obj]

    addrs = list(ex.get("addresses") or [])
    if not addrs and (staged.address or staged.city_region or staged.country):
        addr_obj: dict[str, str] = {"type": "work"}
        if staged.address:
            addr_obj["streetAddress"] = staged.address
        if staged.city_region:
            addr_obj["city"] = staged.city_region
        if staged.country:
            addr_obj["country"] = staged.country
        addrs = [addr_obj]

    urls = list(ex.get("urls") or [])
    existing_url_set = {str(u.get("value") or "").strip() for u in urls if u.get("value")}
    for w in staged.websites:
        if w and w not in existing_url_set:
            existing_url_set.add(w)
            urls.append({"value": w, "type": "work"})

    existing_bio = ""
    if ex.get("biographies"):
        existing_bio = str(ex["biographies"][0].get("value") or "")
    merged_bio = merge_ho_notes(existing_bio, staged.ho_notes_block)
    merged_ud = merge_user_defined(ex.get("userDefined"), staged.user_defined)

    payload: dict[str, Any] = {
        "names": names,
        "emailAddresses": emails,
        "phoneNumbers": phones,
        "organizations": orgs,
        "addresses": addrs,
        "urls": urls,
        "biographies": [{"value": merged_bio, "contentType": "TEXT_PLAIN"}],
        "userDefined": merged_ud,
    }
    if ex.get("etag"):
        payload["etag"] = ex["etag"]
    elif (ex.get("metadata") or {}).get("sources"):
        etag = ex["metadata"]["sources"][0].get("etag")
        if etag:
            payload["etag"] = etag
    return payload


# ---------------------------------------------------------------------------
# Google Workspace CLI (`gws`) Runner & Live Sync
# ---------------------------------------------------------------------------

def _resolve_gws_bin() -> str:
    for cand in ("/opt/homebrew/bin/gws", "/usr/local/bin/gws", "gws"):
        if cand == "gws" or Path(cand).exists():
            return cand
    return "gws"


def _run_gws(args: list[str], gws_bin: str | None = None) -> Any:
    """Execute one sequential gws CLI call and parse JSON / NDJSON output."""
    exe = gws_bin or _resolve_gws_bin()
    cp = subprocess.run([exe, *args], capture_output=True, text=True, timeout=60)
    if cp.returncode != 0:
        err = (cp.stderr or cp.stdout or f"gws exited {cp.returncode}").strip()
        raise RuntimeError(f"gws {' '.join(args[:4])} failed: {err[:300]}")
    txt = (cp.stdout or "").strip()
    if not txt:
        return {}
    try:
        return json.loads(txt)
    except json.JSONDecodeError:
        pages = [json.loads(line) for line in txt.splitlines() if line.strip()]
        return pages


def check_gws_contacts_scope(gws_bin: str | None = None, runner=_run_gws) -> tuple[bool, list[str]]:
    """Verify gws auth status includes https://www.googleapis.com/auth/contacts."""
    status = runner(["auth", "status"], gws_bin)
    scopes = list((status or {}).get("scopes") or [])
    return (REQUIRED_CONTACTS_SCOPE in scopes), scopes


def _fetch_existing_groups(gws_bin: str | None = None, runner=_run_gws) -> dict[str, str]:
    resp = runner(["people", "contactGroups", "list", "--params", json.dumps({"pageSize": 1000}), "--page-all"], gws_bin)
    pages = resp if isinstance(resp, list) else [resp]
    out: dict[str, str] = {}
    for p in pages:
        for g in (p or {}).get("contactGroups") or []:
            name = str(g.get("name") or "").strip()
            rn = str(g.get("resourceName") or "").strip()
            if name and rn:
                out[name] = rn
    return out


def _fetch_existing_connections(gws_bin: str | None = None, runner=_run_gws) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    resp = runner(
        [
            "people", "people", "connections", "list",
            "--params", json.dumps({"resourceName": "people/me", "pageSize": 1000, "personFields": READ_PERSON_FIELDS}),
            "--page-all",
        ],
        gws_bin,
    )
    pages = resp if isinstance(resp, list) else [resp]
    by_email: dict[str, dict[str, Any]] = {}
    by_rn: dict[str, dict[str, Any]] = {}
    for p in pages:
        for person in (p or {}).get("connections") or []:
            rn = str(person.get("resourceName") or "").strip()
            if rn:
                by_rn[rn] = person
            for em in person.get("emailAddresses") or []:
                val = str(em.get("value") or "").strip().lower()
                if val and val not in by_email:
                    by_email[val] = person
    return by_email, by_rn


def sync_to_google(
    agenda_db: Path | None = None,
    *,
    dry_run: bool = True,
    limit: int | None = None,
    domain_filter: str = "all",
    gws_bin: str | None = None,
    runner=_run_gws,
    pace_seconds: float = MUTATE_PACE_SECONDS,
) -> dict[str, Any]:
    """Synchronize staged contacts into Google Contacts non-destructively & sequentially."""
    has_scope, scopes = check_gws_contacts_scope(gws_bin=gws_bin, runner=runner)
    if not has_scope:
        raise PermissionError(
            "Missing Google Contacts OAuth scope. Authorize once on Mac with:\n"
            f'  /opt/homebrew/bin/gws auth login --scopes "{UNION_LOGIN_SCOPES}"\n'
            f"Current scopes: {', '.join(scopes)}"
        )

    dbp = agenda_db or DEFAULT_SOURCE_PATHS["agenda_db"]
    staged = load_staged_from_db(dbp, domain_filter=domain_filter)
    assert_firewall(staged)
    if limit is not None and limit > 0:
        staged = staged[:limit]

    existing_groups = _fetch_existing_groups(gws_bin=gws_bin, runner=runner)
    by_email, by_rn = _fetch_existing_connections(gws_bin=gws_bin, runner=runner)

    conn = _connect_agenda_db(dbp)
    try:
        sync_map = {
            r["dedup_key"]: dict(r)
            for r in conn.execute("SELECT * FROM google_sync_map")
        }
    finally:
        conn.close()

    needed_labels = sorted({lb for c in staged for lb in c.labels})
    groups_to_create = [lb for lb in needed_labels if lb not in existing_groups]

    to_create: list[StagedContact] = []
    to_update: list[tuple[StagedContact, dict[str, Any]]] = []
    unchanged = 0
    membership_plan: dict[str, list[str]] = {}  # label -> [resource_names]

    for c in staged:
        mapped = sync_map.get(c.dedup_key)
        existing_person = None
        if mapped and mapped.get("resource_name") in by_rn:
            existing_person = by_rn[mapped["resource_name"]]
        elif c.primary_email and c.primary_email in by_email:
            existing_person = by_email[c.primary_email]

        if existing_person is None:
            to_create.append(c)
        else:
            if mapped and mapped.get("last_synced_hash") == c.payload_hash:
                unchanged += 1
            else:
                to_update.append((c, existing_person))

    if dry_run:
        return {
            "dry_run": True,
            "domain_filter": domain_filter,
            "staged_considered": len(staged),
            "existing_google_contacts": len(by_rn),
            "groups_to_create": groups_to_create,
            "contacts_to_create": len(to_create),
            "contacts_to_update": len(to_update),
            "unchanged_skipped": unchanged,
        }

    # --- Live sequential execution ---
    conn = _connect_agenda_db(dbp)
    created_count = 0
    updated_count = 0
    group_members_added = 0
    try:
        now = _utc_now()
        for lb in groups_to_create:
            resp = runner(
                ["people", "contactGroups", "create", "--json", json.dumps({"contactGroup": {"name": lb}}, ensure_ascii=False)],
                gws_bin,
            )
            rn = str((resp or {}).get("resourceName") or "").strip()
            if rn:
                existing_groups[lb] = rn
            if pace_seconds > 0:
                time.sleep(pace_seconds)

        for lb, rn in existing_groups.items():
            conn.execute(
                "INSERT OR REPLACE INTO google_groups (label_name, resource_name, updated_at) VALUES (?, ?, ?)",
                (lb, rn, now),
            )
        conn.commit()

        # Batch create (<=50 per batch)
        for i in range(0, len(to_create), CREATE_BATCH_SIZE):
            chunk = to_create[i : i + CREATE_BATCH_SIZE]
            body = {
                "contacts": [{"contactPerson": build_person_payload(c)} for c in chunk],
                "readMask": "metadata,emailAddresses,names",
            }
            resp = runner(["people", "people", "batchCreateContacts", "--json", json.dumps(body, ensure_ascii=False)], gws_bin)
            created_people = (resp or {}).get("createdPeople") or []
            for c, item in zip(chunk, created_people):
                person = (item or {}).get("person") or {}
                rn = str(person.get("resourceName") or "").strip()
                etag = str(person.get("etag") or ((person.get("metadata") or {}).get("sources") or [{}])[0].get("etag") or "")
                if rn:
                    created_count += 1
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO google_sync_map
                        (dedup_key, domain, primary_email, resource_name, etag, created_by_sync, last_synced_hash, last_synced_at)
                        VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                        """,
                        (c.dedup_key, c.domain, c.primary_email, rn, etag, c.payload_hash, _utc_now()),
                    )
                    for lb in c.labels:
                        membership_plan.setdefault(lb, []).append(rn)
            conn.commit()
            if pace_seconds > 0:
                time.sleep(pace_seconds)

        # Batch update (<=50 per batch)
        for i in range(0, len(to_update), UPDATE_BATCH_SIZE):
            chunk = to_update[i : i + UPDATE_BATCH_SIZE]
            contacts_map: dict[str, Any] = {}
            chunk_by_rn: dict[str, tuple[StagedContact, int]] = {}
            for c, ex in chunk:
                rn = str(ex["resourceName"])
                contacts_map[rn] = build_person_payload(c, existing_person=ex)
                was_created = int((sync_map.get(c.dedup_key) or {}).get("created_by_sync", 0))
                chunk_by_rn[rn] = (c, was_created)

            body = {
                "contacts": contacts_map,
                "updateMask": UPDATE_MASK,
                "readMask": "metadata,emailAddresses,names,memberships",
            }
            resp = runner(["people", "people", "batchUpdateContacts", "--json", json.dumps(body, ensure_ascii=False)], gws_bin)
            upd_res = (resp or {}).get("updateResult") or {}
            for rn, (c, was_created) in chunk_by_rn.items():
                pr = (upd_res.get(rn) or {}).get("person") or {}
                etag = str(pr.get("etag") or ((pr.get("metadata") or {}).get("sources") or [{}])[0].get("etag") or "")
                updated_count += 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO google_sync_map
                    (dedup_key, domain, primary_email, resource_name, etag, created_by_sync, last_synced_hash, last_synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (c.dedup_key, c.domain, c.primary_email, rn, etag, was_created, c.payload_hash, _utc_now()),
                )
                existing_member_groups = {
                    ((m.get("contactGroupMembership") or {}).get("contactGroupResourceName") or "")
                    for m in (by_rn.get(rn) or {}).get("memberships") or []
                }
                for lb in c.labels:
                    grp_rn = existing_groups.get(lb, "")
                    if grp_rn and grp_rn not in existing_member_groups:
                        membership_plan.setdefault(lb, []).append(rn)
            conn.commit()
            if pace_seconds > 0:
                time.sleep(pace_seconds)

        # Assign Contact Group memberships (<=400 per call)
        for lb, rns in sorted(membership_plan.items()):
            grp_rn = existing_groups.get(lb)
            if not grp_rn or not rns:
                continue
            unique_rns = sorted(set(rns))
            for i in range(0, len(unique_rns), GROUP_MEMBER_BATCH_SIZE):
                sub_rns = unique_rns[i : i + GROUP_MEMBER_BATCH_SIZE]
                runner(
                    [
                        "people", "contactGroups", "members", "modify",
                        "--params", json.dumps({"resourceName": grp_rn}),
                        "--json", json.dumps({"resourceNamesToAdd": sub_rns}),
                    ],
                    gws_bin,
                )
                group_members_added += len(sub_rns)
                if pace_seconds > 0:
                    time.sleep(pace_seconds)

        summary = {
            "dry_run": False,
            "domain_filter": domain_filter,
            "staged_considered": len(staged),
            "groups_created": len(groups_to_create),
            "contacts_created": created_count,
            "contacts_updated": updated_count,
            "unchanged_skipped": unchanged,
            "group_memberships_added": group_members_added,
        }
        conn.execute(
            "INSERT INTO sync_runs (started_at, mode, stats_json) VALUES (?, ?, ?)",
            (_utc_now(), "sync", json.dumps(summary, ensure_ascii=False)),
        )
        conn.commit()
        return summary
    finally:
        conn.close()


def rollback_created(
    agenda_db: Path | None = None,
    *,
    dry_run: bool = True,
    gws_bin: str | None = None,
    runner=_run_gws,
    pace_seconds: float = MUTATE_PACE_SECONDS,
) -> dict[str, Any]:
    """Delete ONLY contacts originally created by this sync (never pre-existing contacts)."""
    dbp = agenda_db or DEFAULT_SOURCE_PATHS["agenda_db"]
    conn = _connect_agenda_db(dbp)
    try:
        rows = conn.execute(
            "SELECT dedup_key, resource_name FROM google_sync_map WHERE created_by_sync = 1"
        ).fetchall()
    finally:
        conn.close()

    rns = [r["resource_name"] for r in rows if r["resource_name"]]
    if dry_run:
        return {"dry_run": True, "would_delete": len(rns)}

    has_scope, scopes = check_gws_contacts_scope(gws_bin=gws_bin, runner=runner)
    if not has_scope:
        raise PermissionError(
            "Missing Google Contacts OAuth scope. Authorize once on Mac with:\n"
            f'  /opt/homebrew/bin/gws auth login --scopes "{UNION_LOGIN_SCOPES}"\n'
            f"Current scopes: {', '.join(scopes)}"
        )

    deleted = 0
    conn = _connect_agenda_db(dbp)
    try:
        for i in range(0, len(rns), DELETE_BATCH_SIZE):
            chunk = rns[i : i + DELETE_BATCH_SIZE]
            runner(
                ["people", "people", "batchDeleteContacts", "--json", json.dumps({"resourceNames": chunk})],
                gws_bin,
            )
            deleted += len(chunk)
            conn.executemany(
                "DELETE FROM google_sync_map WHERE resource_name = ?",
                [(rn,) for rn in chunk],
            )
            conn.commit()
            if pace_seconds > 0:
                time.sleep(pace_seconds)
        conn.execute(
            "INSERT INTO sync_runs (started_at, mode, stats_json) VALUES (?, ?, ?)",
            (_utc_now(), "rollback", json.dumps({"deleted": deleted})),
        )
        conn.commit()
    finally:
        conn.close()
    return {"dry_run": False, "deleted": deleted}
