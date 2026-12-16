#!/usr/bin/env python3
"""Scan the local ragu Maildirs (Apple Mail archive + BTEB mailbox) for
conversations and contact candidates. Machine-local: PII stays in
data/mail_archive/; only a PII-free summary is exported to the Brain.

Usage: python3 scripts/mail_archive_scan.py [--no-export]
"""
import argparse
import csv
import email.utils
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from email.parser import BytesHeaderParser
from email.policy import default as default_policy
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))
try:
    from homeoffice.mail import PROJECT_RULES, tag_project
except Exception:  # standalone safety
    PROJECT_RULES = []
    def tag_project(text, cfg=None):
        return ""

HOME = Path.home()
MAILDIRS = [
    ("apple-mail", HOME / "ragu/maildir"),
    ("bteb", HOME / "ragu/maildir-bteb"),
]
DATA_DIR = REPO / "data/mail_archive"
VAULT_DB = REPO / "data/contacts_15y/homeoffice_contacts_15y.sqlite"
APERTO_CRM = HOME / "Projects/aperto-artists-management/00_APERTO_MASTER_CRM.csv"
BTEB_CRM = HOME / "Projects/bteb-management-agency/00_BTEB_MASTER_CRM.csv"
BRAIN_SHARED = HOME / "Antigravity_Brain/SHARED"
SUMMARY_OUT = BRAIN_SHARED / "HOMEOFFICE/mail/MAIL-ARCHIVE-SUMMARY.json"

SELF_EMAILS = {
    "palcacer@gmail.com", "pedro.alcacer@gmail.com", "management@bteb.de",
    "management@pedroalcacer.com", "info@pedroalcacer.com",
    "palcacer@hotmail.com", "p.alcacer@hfk-bremen.de",
}
SELF_LOCAL = re.compile(r"^(?:palcacer|pedro(?:\.|_)?alcacer|pedro|management|info)", re.I)
FREE_MAIL = {
    "gmail.com", "googlemail.com", "hotmail.com", "hotmail.es", "hotmail.it",
    "outlook.com", "outlook.de", "live.com", "yahoo.com", "yahoo.es", "yahoo.it",
    "icloud.com", "me.com", "mac.com", "gmx.de", "gmx.net", "web.de", "t-online.de",
    "aol.com", "protonmail.com", "fastmail.com", "mail.ru", "yandex.ru",
}
MUSIC_RX = re.compile(
    r"(music|musica|musik|bar(?:o|óc)ck|baroque|konzert|concert|concerto|festival|"
    r"ensemble|orchestr|conservator|meisterkurs|masterclass|saison|spielzeit|"
    r"organ|orgel|[oó]rgano|cembalo|cello|violin|cantata|sch[uü]tz|m[uú]sica|"
    r"konzertreihe|kirchenmusik|kammermusik|fr[uü]he musik|alte musik|opera|oper\b|"
    r"theorbo|liuto|lute|la[uú]d|guitar|guitarra|cappella|chor|coro|kantor|"
    r"hochschule|universit[aä]t|akademie|academy|academia|stiftung|fondation|fundaci[oó]n)",
    re.I,
)
NEWS_LOCAL = re.compile(r"^(?:no[-_.]?reply|noreply|do[-_.]?not[-_.]?reply|"
                        r"newsletter|news|noticias|bolet[ií]n|bullet?in|mailer-daemon|"
                        r"notifications?|notification|benachrichtigung|marketing|"
                        r"info-news|presse|press|newsletter-.*)$", re.I)
NEWS_NAME = re.compile(r"(newsletter|newsletter-|newsletter\b|noticias|bolet[ií]n|bulletin)", re.I)
AUTO_RX = re.compile(r"(no[-_.]?reply|noreply|do[-_.]?not[-_.]?reply|mailer-daemon|postmaster|"
                     r"bounce|notif|benachricht|alert|automat|robot|newsletter|marketing|"
                     r"shipment|delivery|order[-_.]|billing|invoice|receipt|assistenza|"
                     r"support|service|appsupport|account|security|commerce|tracking)", re.I)

EMAIL_RX = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
WS = re.compile(r"\s+")
SUBJ_PREFIX = re.compile(r"^\s*(?:(?:re|aw|sv|vs|fwd|fw|rv|enc|r|tr|wg)\s*[:\[]\s*)+", re.I)


def clean(s):
    return WS.sub(" ", str(s or "")).strip()


def norm_id(v):
    return clean(v).strip("<>").strip().lower()


def ids_in(v):
    return [norm_id(x) for x in re.findall(r"<[^<>\s]+>", str(v or ""))]


def parse_addrs(v):
    try:
        out = []
        for n, a in email.utils.getaddresses([str(v or "")]):
            a = a.strip().lower()
            if EMAIL_RX.fullmatch(a or ""):
                out.append((clean(n), a))
        return out
    except Exception:
        return []


def norm_subject(s):
    s = clean(s)
    prev = None
    while prev != s:
        prev = s
        s = SUBJ_PREFIX.sub("", s)
    return s.lower()


class UnionFind:
    def __init__(self):
        self.p = {}

    def find(self, x):
        p = self.p.setdefault(x, x)
        while p != x:
            gp = self.p.get(p, p)
            self.p[x] = gp
            x, p = p, gp
        return p

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.p[ra] = rb


def message_files():
    for source, root in MAILDIRS:
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames.sort()
            base = Path(dirpath).name
            if base == "tmp":
                dirnames[:] = []
                continue
            if base not in ("cur", "new"):
                continue
            dirnames[:] = []
            folder = str(Path(dirpath).parent.relative_to(root))
            if source == "bteb":
                folder = "bteb:" + folder
            for fn in sorted(filenames):
                if fn.startswith("."):
                    continue
                yield source, folder, Path(dirpath, fn)


def parse_file(path):
    with open(path, "rb") as fh:
        data = fh.read(131072)
        if b"\n\n" not in data and b"\r\n\r\n" not in data:
            data = fh.read()
    try:
        msg = BytesHeaderParser(policy=default_policy).parsebytes(data)
    except Exception:
        return None
    def g(name):
        try:
            return clean(msg.get(name, ""))
        except Exception:
            return ""
    return {
        "message_id": norm_id(g("Message-ID")),
        "in_reply_to": g("In-Reply-To"),
        "references": g("References"),
        "subject": g("Subject"),
        "from": g("From"),
        "to": g("To"),
        "cc": g("Cc"),
        "date": g("Date"),
        "list_unsub": bool(g("List-Unsubscribe") or g("List-Id")),
        "precedence": g("Precedence").lower(),
        "auto_submitted": g("Auto-Submitted").lower(),
        "size": path.stat().st_size,
    }


def load_vault():
    out = {}
    if not VAULT_DB.is_file():
        return out
    conn = sqlite3.connect(str(VAULT_DB))
    conn.row_factory = sqlite3.Row
    try:
        for r in conn.execute("SELECT email, name, bucket, relationship, warmth_tier, organization, language FROM homeoffice_contacts"):
            em = (r["email"] or "").strip().lower()
            if em and "@" in em:
                out[em] = dict(r)
    except Exception:
        pass
    conn.close()
    return out


def load_crm(path):
    out = {}
    if not path.is_file():
        return out
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for row in csv.reader(fh):
                joined = " ".join(row)
                for em in EMAIL_RX.findall(joined):
                    out.setdefault(em.lower(), True)
    except Exception:
        pass
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-export", action="store_true")
    args = ap.parse_args()
    t0 = time.time()
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)

    vault = load_vault()
    aperto_crm = load_crm(APERTO_CRM)
    bteb_crm = load_crm(BTEB_CRM)
    print(f"vault: {len(vault)} contacts · aperto CRM emails: {len(aperto_crm)} · bteb CRM emails: {len(bteb_crm)}", flush=True)

    # pass 1: collect self addresses from Sent folders + configured
    self_emails = set(SELF_EMAILS)
    files = list(message_files())
    print(f"mail files: {len(files)}", flush=True)
    for source, folder, path in files:
        low = folder.lower()
        if "sent" not in low and "posta inviata" not in low:
            continue
        h = parse_file(path)
        if not h:
            continue
        for _n, a in parse_addrs(h["from"]):
            if "@" in a:
                self_emails.add(a)
    print(f"self addresses: {sorted(self_emails)}", flush=True)

    conn = sqlite3.connect(str(DATA_DIR / "mail_archive.sqlite"))
    conn.execute("DROP TABLE IF EXISTS messages")
    conn.execute("""CREATE TABLE messages(
        path TEXT PRIMARY KEY, source TEXT, folder TEXT, message_id TEXT, thread_key TEXT,
        subject TEXT, subject_norm TEXT, from_addr TEXT, from_name TEXT, recipients TEXT,
        date_ts INTEGER, year INTEGER, bulk INTEGER, newsletter INTEGER, automated INTEGER,
        direction TEXT, project TEXT)""")
    conn.execute("CREATE INDEX IF NOT EXISTS m_thread ON messages(thread_key)")
    conn.execute("CREATE INDEX IF NOT EXISTS m_from ON messages(from_addr)")

    uf = UnionFind()
    parsed = []
    errors = 0
    for i, (source, folder, path) in enumerate(files):
        h = parse_file(path)
        if not h:
            errors += 1
            continue
        from_list = parse_addrs(h["from"])
        from_name, from_addr = from_list[0] if from_list else ("", "")
        if not from_addr:
            continue
        to_list = parse_addrs(h["to"])
        cc_list = parse_addrs(h["cc"])
        recipients = {a for _n, a in to_list + cc_list if a}
        mid = h["message_id"] or f"noid-{os.path.basename(path)}"
        refs = ids_in(h["references"])
        irt = ids_in(h["in_reply_to"])
        parents = refs + ([x for x in irt if x not in refs])
        for p in parents:
            uf.union(mid, p)
        if not parents and not h["message_id"]:
            uf.find(mid)
        subj = h["subject"]
        snorm = norm_subject(subj)
        date_ts = 0
        if h["date"]:
            try:
                dt = email.utils.parsedate_to_datetime(h["date"])
                date_ts = int(dt.timestamp()) if dt else 0
            except Exception:
                date_ts = 0
        year = time.gmtime(date_ts).tm_year if date_ts > 0 else 0
        local = from_addr.split("@", 1)[0]
        is_news = bool(h["list_unsub"] or h["precedence"] in ("list", "bulk")
                       or NEWS_LOCAL.match(local) or NEWS_NAME.search(from_name))
        is_auto = bool(h["auto_submitted"] not in ("", "no") or NEWS_LOCAL.match(local)
                       or AUTO_RX.search(local))
        is_bulk = is_news or is_auto or "bulk" in h["precedence"]
        direction = "out" if from_addr in self_emails else "in"
        text = f"{subj} {folder} {from_name} {from_addr}"
        project = "BTEB" if source == "bteb" or from_addr.endswith("@bteb.de") else (tag_project(text) or "")
        uuid = f"{source}|{folder}|{path.name}"
        parsed.append(dict(
            path=str(path), source=source, folder=folder, message_id=mid,
            subject=subj, subject_norm=snorm, from_addr=from_addr, from_name=from_name,
            recipients=recipients, from_recipients=[a for _n, a in from_list],
            date_ts=date_ts, year=year, is_bulk=is_bulk, is_news=is_news,
            is_auto=is_auto, direction=direction, project=project,
        ))
        if i % 5000 == 0:
            print(f"  parsed {i}/{len(files)}", flush=True)

    # pass 2: merge orphan subject threads (same normalized subject + same non-self participants)
    subj_groups = {}
    for m in parsed:
        if m["is_bulk"]:
            continue
        sn = m["subject_norm"]
        if len(sn) < 3:
            continue
        other = frozenset(a for a in [m["from_addr"], *m["recipients"]] if a and a not in self_emails)
        if not other:
            continue
        key = (sn, tuple(sorted(other)))
        root = uf.find(m["message_id"])
        if key in subj_groups:
            uf.union(root, subj_groups[key])
        else:
            subj_groups[key] = root

    # thread keys
    for m in parsed:
        m["thread_key"] = uf.find(m["message_id"])

    rows = [(m["path"], m["source"], m["folder"], m["message_id"], m["thread_key"],
             m["subject"], m["subject_norm"], m["from_addr"], m["from_name"],
             json.dumps(sorted(m["recipients"]), ensure_ascii=False),
             m["date_ts"], m["year"], int(m["is_bulk"]), int(m["is_news"]),
             int(m["is_auto"]), m["direction"], m["project"]) for m in parsed]
    conn.executemany("INSERT OR REPLACE INTO messages VALUES (" + ",".join("?" * 17) + ")", rows)
    conn.commit()
    print(f"parsed rows: {len(parsed)} · errors: {errors} · {time.time()-t0:.1f}s", flush=True)

    # ── conversations ───────────────────────────────────────────────────────
    threads = defaultdict(list)
    for m in parsed:
        threads[m["thread_key"]].append(m)
    now = int(time.time())
    d90 = now - 90 * 86400
    d365 = now - 365 * 86400
    conv = {"total": len(threads), "multi": 0, "awaiting": 0, "awaiting_90d": 0,
            "active_90d": 0, "active_365d": 0, "by_project": Counter(),
            "by_project_active_90d": Counter()}
    thread_meta = []
    for tk, msgs in threads.items():
        msgs.sort(key=lambda m: (m["date_ts"] or 0, m["message_id"]))
        if len(msgs) > 1:
            conv["multi"] += 1
        last = msgs[-1]
        last_ts = max((m["date_ts"] or 0) for m in msgs)
        proj = Counter(m["project"] for m in msgs if m["project"]).most_common(1)
        proj = proj[0][0] if proj else ""
        if last_ts >= d365:
            conv["active_365d"] += 1
        if last_ts >= d90:
            conv["active_90d"] += 1
            conv["by_project_active_90d"][proj or "—"] += 1
        conv["by_project"][proj or "—"] += 1
        thread_meta.append((tk, msgs, last, last_ts, proj))

    # ── contacts ────────────────────────────────────────────────────────────
    contacts = {}
    def get_contact(addr):
        c = contacts.get(addr)
        if c is None:
            c = contacts[addr] = dict(
                email=addr, names=Counter(), domain=addr.split("@", 1)[1] if "@" in addr else "",
                msgs=0, as_sender=0, sent_to=0, received_from=0, threads=set(),
                first_ts=0, last_ts=0, projects=Counter(), bulk=0, news=0,
                music=0, subjects=[], folders=set(), bteb=0, auto=0,
            )
        return c

    for m in parsed:
        fa = m["from_addr"]
        c = get_contact(fa)
        if m["from_name"]:
            c["names"][m["from_name"]] += 1
        c["msgs"] += 1
        c["as_sender"] += 1
        c["threads"].add(m["thread_key"])
        ts = m["date_ts"] or 0
        if ts:
            c["first_ts"] = min(c["first_ts"] or ts, ts)
            c["last_ts"] = max(c["last_ts"], ts)
        if m["project"]:
            c["projects"][m["project"]] += 1
        if m["is_bulk"]:
            c["bulk"] += 1
        if m["is_news"]:
            c["news"] += 1
        if m["is_auto"]:
            c["auto"] += 1
        if MUSIC_RX.search(m["subject"]):
            c["music"] += 1
        c["folders"].add(m["folder"].split("/")[0])
        if m["source"] == "bteb" or m["project"] == "BTEB" or fa.endswith("@bteb.de"):
            c["bteb"] += 1
        if m["direction"] == "in":
            c["received_from"] += 1
            if len(c["subjects"]) < 6 and not m["is_bulk"]:
                c["subjects"].append(m["subject"])
        for r in m["recipients"]:
            if r == fa:
                continue
            rc = get_contact(r)
            rc["msgs"] += 0  # recipient-only does not add sender msgs
            rc["threads"].add(m["thread_key"])
            if ts:
                rc["first_ts"] = min(rc["first_ts"] or ts, ts)
                rc["last_ts"] = max(rc["last_ts"], ts)
            if m["direction"] == "out":
                rc["sent_to"] += 1
                if m["project"]:
                    rc["projects"][m["project"]] += 1
                if m["is_bulk"]:
                    rc["bulk"] += 1
                if m["is_news"]:
                    rc["news"] += 1
                if MUSIC_RX.search(m["subject"]):
                    rc["music"] += 1
                if len(rc["subjects"]) < 6 and not m["is_bulk"]:
                    rc["subjects"].append(m["subject"])

    # classify contacts
    derived = []
    for em, c in contacts.items():
        if em in self_emails:
            continue
        name = c["names"].most_common(1)[0][0] if c["names"] else ""
        is_bulk_sender = c["msgs"] > 0 and c["bulk"] >= max(1, int(c["msgs"] * 0.8))
        is_news_sender = c["news"] >= max(1, int(c["msgs"] * 0.5)) or (is_bulk_sender and c["news"] > 0)
        personal = not is_bulk_sender and c["received_from"] > 0
        proj = c["projects"].most_common(1)[0][0] if c["projects"] else ""
        v = vault.get(em)
        in_vault = bool(v)
        vault_bucket = v["bucket"] if v else ""
        bteb_iso = bool(c["bteb"] > 0 or vault_bucket == "BTEB_ISOLATED" or em.endswith("@bteb.de"))
        inst = c["domain"] and c["domain"] not in FREE_MAIL
        two_way = c["sent_to"] > 0 and c["received_from"] > 0
        music = c["music"] > 0
        # candidate bucket for NEW contacts only
        cand = ""
        if personal and not in_vault:
            if bteb_iso:
                cand = "bteb_isolated"
            elif proj in ("Aperto", "AFAM", "HomeCloud") and (c["received_from"] >= 1 or c["sent_to"] >= 1):
                cand = "agency_outreach" if inst else "agency_personal"
            elif music and two_way:
                cand = "newsletter" if not inst else "newsletter_or_outreach"
            elif music:
                cand = "music_one_way"
            else:
                cand = "other_personal"
        derived.append(dict(
            email=em, name=name, domain=c["domain"], msgs=c["msgs"],
            sent_to=c["sent_to"], received_from=c["received_from"],
            as_sender=c["as_sender"], threads=len(c["threads"]),
            first_year=time.gmtime(c["first_ts"]).tm_year if c["first_ts"] else 0,
            last_year=time.gmtime(c["last_ts"]).tm_year if c["last_ts"] else 0,
            project=proj, institutional=bool(inst), music=music, two_way=two_way,
            personal=personal, news_sender=is_news_sender, bulk_sender=is_bulk_sender,
            bteb_isolated=bteb_iso,
            in_vault=in_vault, vault_bucket=vault_bucket,
            vault_relationship=(v or {}).get("relationship", "") if v else "",
            vault_warmth=(v or {}).get("warmth_tier", "") if v else "",
            in_aperto_crm=em in aperto_crm, in_bteb_crm=em in bteb_crm,
            active_recent=bool(c["last_ts"] and time.gmtime(c["last_ts"]).tm_year >= 2023),
            candidate_bucket=cand,
            recent_subjects=" | ".join(c["subjects"][:3]),
            folders=", ".join(sorted(c["folders"])),
        ))
    derived.sort(key=lambda d: (-d["msgs"], -d["last_year"], d["email"]))

    def is_personal_sender(addr):
        c = contacts.get(addr)
        if not c or c["msgs"] <= 0:
            return False
        if c["bulk"] >= c["msgs"] * 0.5 or c["news"] >= c["msgs"] * 0.5:
            return False
        # a real conversation: Pedro wrote back at some point, the contact is in
        # the 15-year vault, or there are several messages from them
        v = vault.get(addr)
        known = bool(v and v.get("bucket") in ("PROPOSE", "NEWSLETTER"))
        return c["sent_to"] >= 1 or known

    open_threads = []
    for tk, msgs, last, last_ts, proj in thread_meta:
        nonbulk = [m for m in msgs if not m["is_bulk"]]
        if not nonbulk or last["direction"] != "in" or last_ts < d365:
            continue
        if not is_personal_sender(last["from_addr"]):
            continue
        # a thread that never got any answer and is older than a year is not awaiting
        conv["awaiting"] += 1
        if last_ts >= d90:
            conv["awaiting_90d"] += 1
        parts = sorted({a for m in msgs for a in [m["from_addr"], *m["recipients"]] if a})
        open_threads.append(dict(
            thread_key=tk, subject=last["subject"] or msgs[0]["subject"],
            project=proj, messages=len(msgs), last_ts=last_ts,
            last_iso=time.strftime("%Y-%m-%d", time.gmtime(last_ts)),
            last_from=f"{last['from_name']} <{last['from_addr']}>",
            participants=", ".join(parts[:8]),
        ))
    open_threads.sort(key=lambda r: -r["last_ts"])

    # ── local exports (0600) ────────────────────────────────────────────────
    conn.execute("DROP TABLE IF EXISTS contacts")
    conn.execute("""CREATE TABLE contacts(
        email TEXT PRIMARY KEY, name TEXT, domain TEXT, msgs INTEGER, sent_to INTEGER,
        received_from INTEGER, as_sender INTEGER, threads INTEGER, first_year INTEGER,
        last_year INTEGER, project TEXT, institutional INTEGER, music INTEGER,
        two_way INTEGER, personal INTEGER, news_sender INTEGER, bulk_sender INTEGER,
        bteb_isolated INTEGER, in_vault INTEGER, vault_bucket TEXT, in_aperto_crm INTEGER,
        in_bteb_crm INTEGER, candidate_bucket TEXT, recent_subjects TEXT, folders TEXT)""")
    conn.executemany(
        "INSERT INTO contacts VALUES (" + ",".join("?" * 25) + ")",
        [tuple(int(d[k]) if isinstance(d[k], bool) else d[k] for k in (
            "email", "name", "domain", "msgs", "sent_to", "received_from", "as_sender",
            "threads", "first_year", "last_year", "project", "institutional", "music",
            "two_way", "personal", "news_sender", "bulk_sender", "bteb_isolated",
            "in_vault", "vault_bucket", "in_aperto_crm", "in_bteb_crm",
            "candidate_bucket", "recent_subjects", "folders")) for d in derived])
    conn.commit()

    csv_path = DATA_DIR / "05_MAIL_ARCHIVE_NEW_CONTACTS.csv"
    cols = ["email", "name", "domain", "msgs", "sent_to", "received_from", "threads",
            "first_year", "last_year", "active_recent", "project", "institutional", "music", "two_way",
            "bteb_isolated", "candidate_bucket", "in_aperto_crm", "in_bteb_crm",
            "recent_subjects", "folders"]
    with open(csv_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for d in derived:
            if d["personal"] and not d["in_vault"] and d["candidate_bucket"]:
                w.writerow(d)
    os.chmod(csv_path, 0o600)

    open_path = DATA_DIR / "06_MAIL_ARCHIVE_OPEN_THREADS.csv"
    with open(open_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, extrasaction="ignore", fieldnames=["thread_key", "project", "messages", "last_iso",
                                           "last_from", "subject", "participants"])
        w.writeheader()
        for r in open_threads:
            w.writerow(r)
    os.chmod(open_path, 0o600)

    news_path = DATA_DIR / "07_MAIL_ARCHIVE_NEWSLETTER_SENDERS.csv"
    with open(news_path, "w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, extrasaction="ignore", fieldnames=["email", "name", "domain", "msgs", "first_year", "last_year"])
        w.writeheader()
        for d in derived:
            if d["news_sender"]:
                w.writerow(d)
    os.chmod(news_path, 0o600)

    # ── PII-free summary (Brain) ────────────────────────────────────────────
    new = [d for d in derived if d["personal"] and not d["in_vault"] and d["candidate_bucket"]]
    y2 = [m["year"] for m in parsed if m["year"]]
    summary = {
        "version": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "source": "apple-mail-v10 maildir + bteb mailbox (local Mac archive)",
        "messages": {
            "total": len(parsed),
            "apple_mail": sum(1 for m in parsed if m["source"] == "apple-mail"),
            "bteb": sum(1 for m in parsed if m["source"] == "bteb"),
            "outbound": sum(1 for m in parsed if m["direction"] == "out"),
            "inbound": sum(1 for m in parsed if m["direction"] == "in"),
            "min_year": min(y2) if y2 else 0,
            "max_year": max(y2) if y2 else 0,
            "bulk_or_newsletter": sum(1 for m in parsed if m["is_bulk"]),
            "newsletter": sum(1 for m in parsed if m["is_news"]),
        },
        "conversations": {
            "total": conv["total"],
            "multi_message": conv["multi"],
            "awaiting_reply_365d": conv["awaiting"],
            "awaiting_reply_90d": conv["awaiting_90d"],
            "active_90d": conv["active_90d"],
            "active_365d": conv["active_365d"],
            "awaiting_by_project": dict(Counter(r["project"] or "—" for r in open_threads)),
            "active_90d_by_project": dict(conv["by_project_active_90d"].most_common()),
        },
        "contacts": {
            "unique_seen": len(derived),
            "personal": sum(1 for d in derived if d["personal"]),
            "bulk_or_newsletter_senders": sum(1 for d in derived if d["bulk_sender"]),
            "newsletter_senders": sum(1 for d in derived if d["news_sender"]),
            "newsletter_senders_messages": sum(d["msgs"] for d in derived if d["news_sender"]),
            "matched_existing_vault": sum(1 for d in derived if d["in_vault"]),
            "matched_aperto_crm": sum(1 for d in derived if d["in_aperto_crm"]),
            "matched_bteb_crm": sum(1 for d in derived if d["in_bteb_crm"]),
            "new_candidates_total": len(new),
            "new_by_bucket": dict(Counter(d["candidate_bucket"] for d in new).most_common()),
            "new_by_project": dict(Counter(d["project"] or "—" for d in new).most_common()),
            "new_two_way": sum(1 for d in new if d["two_way"]),
            "new_institutional": sum(1 for d in new if d["institutional"]),
            "new_music_signal": sum(1 for d in new if d["music"]),
            "new_bteb_isolated": sum(1 for d in new if d["bteb_isolated"]),
            "new_active_2023_2026": sum(1 for d in new if d["active_recent"]),
        },
    }
    # sanity: no email addresses in summary
    blob = json.dumps(summary, ensure_ascii=False)
    if "@" in blob:
        raise SystemExit("summary contains an email address — refusing to export")
    if not args.no_export:
        SUMMARY_OUT.parent.mkdir(parents=True, exist_ok=True)
        SUMMARY_OUT.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ── local report (PII, 0600) ────────────────────────────────────────────
    report = build_report(summary, derived, open_threads, parsed, vault)
    rep_path = DATA_DIR / "INFORME_MAIL_ARCHIVE.md"
    rep_path.write_text(report, encoding="utf-8")
    os.chmod(rep_path, 0o600)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"local report: {rep_path} ({time.time()-t0:.1f}s)", flush=True)


def build_report(summary, derived, open_threads, parsed, vault):
    L = []
    a = L.append
    a("# Informe — Archivo de correo (Apple Mail + BTEB) · SOLO LOCAL")
    a("")
    a(f"_Generado {summary['generated_at']} · PII solo local (0600) · resumen sin PII en el Brain: `HOMEOFFICE/mail/MAIL-ARCHIVE-SUMMARY.json`_")
    a("")
    m = summary["messages"]
    a("## 1. Cobertura")
    a(f"- **{m['total']:,} mensajes** ({m['apple_mail']:,} Apple Mail + {m['bteb']:,} BTEB) · {m['min_year']}–{m['max_year']}")
    a(f"- Salida: {m['outbound']:,} · Entrada: {m['inbound']:,} · bulk/newsletter: {m['bulk_or_newsletter']:,} (newsletter {m['newsletter']:,})")
    a("")
    c = summary["conversations"]
    a("## 2. Conversaciones (hilos)")
    a(f"- **{c['total']:,} conversaciones** · {c['multi_message']:,} con varios mensajes · {c['active_365d']:,} activas en 365d · {c['active_90d']:,} en 90d")
    a(f"- **Esperando respuesta:** {c['awaiting_reply_365d']:,} (últimos 12 meses) · {c['awaiting_reply_90d']:,} (últimos 90 días)")
    a(f"- Activas 90d por proyecto: " + ", ".join(f"{k}:{v}" for k, v in c["active_90d_by_project"].items()))
    a("")
    a("### Hilos esperando respuesta (últimos 12 meses, top 40)")
    a("| fecha | proyecto | msgs | de | asunto |")
    a("|---|---|---:|---|---|")
    for r in open_threads[:40]:
        a(f"| {r['last_iso']} | {r['project'] or '—'} | {r['messages']} | {r['last_from']} | {r['subject'][:90]} |")
    a("")
    k = summary["contacts"]
    a("## 3. Contactos")
    a(f"- Direcciones vistas: {k['unique_seen']:,} · personales: {k['personal']:,} · senders bulk/newsletter: {k['bulk_or_newsletter_senders']:,} (newsletter {k['newsletter_senders']:,})")
    a(f"- Ya en bóveda 15a: {k['matched_existing_vault']:,} · CRM Aperto: {k['matched_aperto_crm']:,} · CRM BTEB: {k['matched_bteb_crm']:,}")
    a(f"- **Candidatos nuevos:** {k['new_candidates_total']:,} → " + ", ".join(f"{b}:{n}" for b, n in k["new_by_bucket"].items()))
    a(f"  - por proyecto: " + ", ".join(f"{b}:{n}" for b, n in k["new_by_project"].items()))
    a(f"  - bidireccionales: {k['new_two_way']:,} · institucionales: {k['new_institutional']:,} · señal musical: {k['new_music_signal']:,} · BTEB aislado: {k['new_bteb_isolated']:,}")
    a("")
    for bucket, title in [
        ("newsletter", "Newsletter (nuevos, bidireccionales, señal musical) — solo no-BTEB"),
        ("newsletter_or_outreach", "Newsletter / outreach (institucionales, señal musical)"),
        ("agency_outreach", "Outreach agencias (institucionales, proyecto Aperto/AFAM/HomeCloud)"),
        ("agency_personal", "Agencias (personales, proyecto)"),
        ("music_one_way", "Música unidireccional (revisar)"),
        ("bteb_isolated", "BTEB aislado (solo BTEB, NUNCA Aperto/newsletter)"),
    ]:
        rows = [d for d in derived if d["personal"] and not d["in_vault"] and d["candidate_bucket"] == bucket]
        if not rows:
            continue
        a(f"### {title} ({len(rows)})")
        a("| email | nombre | msgs | ↓/↑ | años | proyecto | señal | últimos asuntos |")
        a("|---|---|---:|---|---|---|---|---|")
        for d in rows[:25]:
            a(f"| {d['email']} | {d['name']} | {d['msgs']} | {d['received_from']}/{d['sent_to']} | "
              f"{d['first_year']}–{d['last_year']} | {d['project'] or '—'} | "
              f"{'music' if d['music'] else ''}{' inst' if d['institutional'] else ''} | {d['recent_subjects'][:70]} |")
        a("")
    a("## 4. Archivos")
    a("- `05_MAIL_ARCHIVE_NEW_CONTACTS.csv` — candidatos nuevos (todos los buckets)")
    a("- `06_MAIL_ARCHIVE_OPEN_THREADS.csv` — hilos esperando respuesta")
    a("- `07_MAIL_ARCHIVE_NEWSLETTER_SENDERS.csv` — remitentes de newsletters/bulk")
    a("- `mail_archive.sqlite` — mensajes + contactos consultables")
    a("- Brain (sin PII): `HOMEOFFICE/mail/MAIL-ARCHIVE-SUMMARY.json`")
    a("")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main()
