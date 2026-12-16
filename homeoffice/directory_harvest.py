"""Deterministic public directory probe and CSV harvester (pure stdlib).

Discovers and verifies one-page contact directory databases (regional choir
federations, church-music/Kantorei listings, early-music networks, organ
portals) without inventing URLs or contacts. Harvested CSVs land in
`data/contacts_15y/harvests/` (mode 0600, gitignored) and enter `gcontacts`
staging ONLY after explicit promotion into `harvests/approved/`.
"""

from __future__ import annotations

import csv
import html
import json
import os
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .gcontacts import (
    BTEB_LABELS,
    LABEL_BTEB,
    MAIN_SRC_LABELS,
    ContactObservation,
    extract_emails,
)

USER_AGENT = "HomeOfficeDirectoryProbe/1.0 (+https://github.com/palcacer-42/homeoffice-assistant)"

NOISE_EMAIL_PREFIXES = (
    "datenschutz@",
    "impressum@",
    "webmaster@",
    "privacy@",
    "noreply@",
    "no-reply@",
    "donotreply@",
    "do-not-reply@",
    "cookie@",
    "cookies@",
    "postmaster@",
    "mailer-daemon@",
    "abuse@",
    "security@",
)

IMAGE_EXT_RE = re.compile(r"\.(?:png|jpe?g|gif|svg|webp|woff2?|ttf|css|js)$", re.IGNORECASE)
PHONE_RE = re.compile(r"(?:\+?\d[\d\s./()\-]{6,}\d)")

DIRECTORY_KEYWORDS = (
    "mitglied",
    "choer",
    "chör",
    "chor",
    "landesverband",
    "verband",
    "verzeichnis",
    "karte",
    "chorkarte",
    "cori",
    "elenco",
    "associazioni",
    "ensemble",
    "festival",
    "organ",
    "musik",
    "kantorei",
    "kirchenmusik",
    "directory",
    "member",
    "gruppen",
    "koor",
    "koren",
    "federacion",
    "rassegn",
    "kontakt",
    "contact",
)

BLOCK_MARKERS = (
    "just a moment...",
    "cf-chl-",
    "cf_chl_",
    "challenge-platform",
    "attention required! | cloudflare",
    "enable javascript and cookies to continue",
    "verify you are human",
)

DEFAULT_HARVESTS_DIR = Path("~/Projects/homeoffice-assistant/data/contacts_15y/harvests").expanduser()


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _slugify(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return cleaned[:64] or "directory"


def _is_valid_contact_email(addr: str) -> bool:
    low = (addr or "").strip().lower()
    if not low or "@" not in low:
        return False
    if any(low.startswith(pref) for pref in NOISE_EMAIL_PREFIXES):
        return False
    domain = low.split("@", 1)[1]
    if IMAGE_EXT_RE.search(domain):
        return False
    return True


def _normalize_text(text: str) -> str:
    return " ".join(html.unescape(text or "").split())


class _DirectoryHTMLParser(HTMLParser):
    """Extract visible text, mailto/text emails, same-domain directory links, and blocks."""

    def __init__(self, base_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self.base_host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
        self._skip_depth = 0
        self._in_title = False
        self.title_parts: list[str] = []
        self.visible_parts: list[str] = []

        self.table_rows = 0
        self.list_items = 0
        self.has_pagination = False

        self._cur_href: str | None = None
        self._cur_anchor_parts: list[str] = []
        self.links: list[tuple[str, str]] = []  # (label, abs_url)
        self.mailto_emails: list[str] = []

        # Row / card block capture for harvesting
        self._block_stack: list[dict[str, Any]] = []
        self.blocks: list[dict[str, Any]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in ("script", "style", "noscript"):
            self._skip_depth += 1
            return
        if t == "title":
            self._in_title = True
        if t == "tr":
            self.table_rows += 1
        elif t == "li":
            self.list_items += 1

        if t in ("tr", "li", "article"):
            self._block_stack.append({"tag": t, "text": [], "emails": [], "links": []})

        if t == "a":
            href = attr_map.get("href", "").strip()
            self._cur_href = href
            self._cur_anchor_parts = []
            low_href = href.lower()
            if low_href.startswith("mailto:"):
                addr_raw = low_href[7:].split("?", 1)[0]
                for em in extract_emails(addr_raw):
                    if _is_valid_contact_email(em):
                        self.mailto_emails.append(em)
                        if self._block_stack:
                            self._block_stack[-1]["emails"].append(em)
            elif any(p in low_href for p in ("page=", "/page/", "seite=", "pagina=")):
                self.has_pagination = True

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript"):
            if self._skip_depth > 0:
                self._skip_depth -= 1
            return
        if t == "title":
            self._in_title = False
        if t == "a" and self._cur_href is not None:
            href = self._cur_href
            label = _normalize_text(" ".join(self._cur_anchor_parts))
            self._cur_href = None
            self._cur_anchor_parts = []
            if href and not href.startswith(("#", "mailto:", "javascript:", "tel:")):
                abs_url = urllib.parse.urljoin(self.base_url, href)
                self.links.append((label, abs_url))
                if label.lower() in ("next", "weiter", "avanti", "siguiente", "suivant", "»", ">"):
                    self.has_pagination = True
                if self._block_stack:
                    self._block_stack[-1]["links"].append((label, abs_url))
        if t in ("tr", "li", "article") and self._block_stack:
            blk = self._block_stack.pop()
            if blk["tag"] == t:
                txt = _normalize_text(" ".join(blk["text"]))
                inline_emails = [e for e in extract_emails(txt) if _is_valid_contact_email(e)]
                all_em: list[str] = []
                for e in [*blk["emails"], *inline_emails]:
                    if e not in all_em:
                        all_em.append(e)
                if all_em:
                    self.blocks.append({"text": txt, "emails": all_em, "links": blk["links"]})

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title_parts.append(data)
        if self._skip_depth > 0:
            return
        self.visible_parts.append(data)
        if self._cur_href is not None:
            self._cur_anchor_parts.append(data)
        if self._block_stack:
            self._block_stack[-1]["text"].append(data)


def default_http_fetch(url: str, timeout: int = 20) -> tuple[int, str, str, str]:
    """Fetch a public URL via stdlib urllib. Returns (status, final_url, content_type, body)."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "de,it,en;q=0.8",
        },
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            final_url = str(resp.geturl() or url)
            ctype = str(resp.headers.get("Content-Type") or "")
            raw = resp.read(2_000_000)
            charset = resp.headers.get_content_charset() or "utf-8"
            body = raw.decode(charset, errors="replace")
            return status, final_url, ctype, body
    except urllib.error.HTTPError as exc:
        raw = b""
        try:
            raw = exc.read(500_000)
        except Exception:
            pass
        return int(exc.code), str(exc.geturl() or url), str(exc.headers.get("Content-Type") or ""), raw.decode("utf-8", errors="replace")


def _same_site(host_a: str, host_b: str) -> bool:
    a = host_a.lower().lstrip("www.")
    b = host_b.lower().lstrip("www.")
    return bool(a and b and (a == b or a.endswith("." + b) or b.endswith("." + a)))


def _analyze_html(final_url: str, body: str) -> tuple[_DirectoryHTMLParser, list[str], list[tuple[str, str]], str]:
    parser = _DirectoryHTMLParser(final_url)
    parser.feed(body or "")
    parser.close()

    visible_text = _normalize_text(" ".join(parser.visible_parts))
    seen_em: set[str] = set()
    emails: list[str] = []
    for em in [*parser.mailto_emails, *extract_emails(visible_text)]:
        if _is_valid_contact_email(em) and em not in seen_em:
            seen_em.add(em)
            emails.append(em)

    base_host = (urllib.parse.urlsplit(final_url).hostname or "").lower()
    seen_url: set[str] = set()
    dir_links: list[tuple[str, str]] = []
    for label, abs_url in parser.links:
        parsed = urllib.parse.urlsplit(abs_url)
        if parsed.scheme not in ("http", "https"):
            continue
        if not _same_site(parsed.hostname or "", base_host):
            continue
        clean_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))
        if clean_url == final_url or clean_url in seen_url:
            continue
        haystack = f"{label} {parsed.path} {parsed.query}".lower()
        if any(kw in haystack for kw in DIRECTORY_KEYWORDS):
            seen_url.add(clean_url)
            dir_links.append((label or parsed.path or clean_url, clean_url))

    return parser, emails, dir_links, visible_text


def probe_directory_url(
    url: str,
    *,
    timeout: int = 20,
    fetcher=None,
) -> dict[str, Any]:
    """Read-only probe of a directory URL returning zero-PII structural yield metrics."""
    fetch_fn = fetcher or default_http_fetch
    checked_at = _utc_now()
    try:
        status, final_url, ctype, body = fetch_fn(url, timeout)
    except Exception as exc:
        return {
            "url": url,
            "final_url": url,
            "http_status": 0,
            "content_type": "",
            "title": "",
            "visible_chars": 0,
            "emails_found": 0,
            "sample_domains": [],
            "directory_links_count": 0,
            "sample_directory_links": [],
            "list_items": 0,
            "table_rows": 0,
            "has_pagination": False,
            "verdict": "ERROR",
            "error": str(exc)[:240],
            "checked_at": checked_at,
        }

    low_body = (body or "").lower()
    is_blocked = any(m in low_body for m in BLOCK_MARKERS)

    if status >= 400:
        verdict = "BLOCKED_OR_JS" if (status in (403, 429, 503) and is_blocked) else "ERROR"
        return {
            "url": url,
            "final_url": final_url,
            "http_status": status,
            "content_type": ctype,
            "title": "",
            "visible_chars": len(body or ""),
            "emails_found": 0,
            "sample_domains": [],
            "directory_links_count": 0,
            "sample_directory_links": [],
            "list_items": 0,
            "table_rows": 0,
            "has_pagination": False,
            "verdict": verdict,
            "error": f"HTTP {status}",
            "checked_at": checked_at,
        }

    parser, emails, dir_links, visible_text = _analyze_html(final_url, body)
    title = _normalize_text(" ".join(parser.title_parts))[:160]
    vis_chars = len(visible_text)

    if is_blocked or vis_chars < 200:
        verdict = "BLOCKED_OR_JS"
    elif len(emails) >= 5:
        verdict = "HIGH_YIELD_EMAILS"
    elif len(dir_links) >= 5:
        verdict = "UMBRELLA_DIRECTORY"
    else:
        verdict = "LOW_YIELD"

    sample_domains: list[str] = []
    seen_dom: set[str] = set()
    for em in emails:
        dom = em.split("@", 1)[1]
        if dom not in seen_dom:
            seen_dom.add(dom)
            sample_domains.append(dom)
        if len(sample_domains) >= 5:
            break

    return {
        "url": url,
        "final_url": final_url,
        "http_status": status,
        "content_type": ctype,
        "title": title,
        "visible_chars": vis_chars,
        "emails_found": len(emails),
        "sample_domains": sample_domains,
        "directory_links_count": len(dir_links),
        "sample_directory_links": dir_links[:12],
        "list_items": parser.list_items,
        "table_rows": parser.table_rows,
        "has_pagination": parser.has_pagination,
        "verdict": verdict,
        "error": "",
        "checked_at": checked_at,
    }


def _validate_harvest_firewall(domain: str, provenance: str) -> None:
    if domain not in ("main", "bteb"):
        raise ValueError(f"Invalid domain '{domain}'; expected 'main' or 'bteb'")
    prov = (provenance or "").strip()
    if domain == "bteb":
        if prov in MAIN_SRC_LABELS or prov.startswith("Src/Aperto") or prov.startswith("Src/Gmail-15y"):
            raise ValueError(f"Firewall violation: main provenance '{prov}' cannot target domain='bteb'")
    if domain == "main":
        if prov in BTEB_LABELS or prov.startswith("Src/BTEB") or prov == LABEL_BTEB:
            raise ValueError(f"Firewall violation: BTEB provenance '{prov}' cannot target domain='main'")


def _guess_block_name(block: dict[str, Any], primary_email: str) -> str:
    for label, abs_url in block.get("links") or []:
        if label and "@" not in label and len(label) >= 3:
            return label[:120]
    txt = block.get("text") or ""
    cleaned = txt.replace(primary_email, " ")
    cleaned = PHONE_RE.sub(" ", cleaned)
    cleaned = _normalize_text(cleaned)
    parts = [p.strip(" ,;|-·") for p in re.split(r"[|\n·•]", cleaned) if p.strip(" ,;|-·")]
    if parts:
        return parts[0][:120]
    return primary_email.split("@", 1)[0]


def _guess_block_website(block: dict[str, Any], source_url: str) -> str:
    src_host = (urllib.parse.urlsplit(source_url).hostname or "").lower()
    for _lbl, abs_url in block.get("links") or []:
        host = (urllib.parse.urlsplit(abs_url).hostname or "").lower()
        if host and not _same_site(host, src_host):
            return abs_url
    return source_url


def harvest_directory_url(
    url: str,
    *,
    region: str,
    country: str,
    kind: str,
    provenance: str,
    domain: str = "main",
    language: str = "",
    follow_links: int = 0,
    pace_seconds: float = 0.5,
    timeout: int = 20,
    out_dir: Path | None = None,
    fetcher=None,
) -> dict[str, Any]:
    """Extract reviewable contact rows from a verified public directory into a 0600 CSV."""
    _validate_harvest_firewall(domain, provenance)
    fetch_fn = fetcher or default_http_fetch
    harvested_at = _utc_now()

    pages_to_visit: list[str] = [url]
    visited: set[str] = set()
    rows_by_email: dict[str, dict[str, str]] = {}
    pages_fetched = 0

    while pages_to_visit:
        cur_url = pages_to_visit.pop(0)
        if cur_url in visited:
            continue
        visited.add(cur_url)
        status, final_url, _ctype, body = fetch_fn(cur_url, timeout)
        pages_fetched += 1
        if status >= 400 or not body:
            continue

        parser, page_emails, dir_links, _vis = _analyze_html(final_url, body)

        if cur_url == url and follow_links > 0:
            for _lbl, child_url in dir_links[:follow_links]:
                if child_url not in visited:
                    pages_to_visit.append(child_url)

        captured_emails: set[str] = set()
        for blk in parser.blocks:
            blk_emails = blk["emails"]
            if not blk_emails:
                continue
            primary = blk_emails[0]
            captured_emails.update(blk_emails)
            if primary in rows_by_email:
                continue
            name = _guess_block_name(blk, primary)
            phone_m = PHONE_RE.search(blk.get("text") or "")
            phone = phone_m.group(0).strip() if phone_m else ""
            website = _guess_block_website(blk, final_url)
            rows_by_email[primary] = {
                "domain": domain,
                "provenance": provenance,
                "kind": kind,
                "name": name,
                "organization": name,
                "email": primary,
                "extra_emails": ", ".join(blk_emails[1:]),
                "phone": phone,
                "city_region": region,
                "country": country,
                "language": language or country,
                "website": website,
                "source_url": final_url,
                "harvested_at": harvested_at,
            }

        for em in page_emails:
            if em in captured_emails or em in rows_by_email:
                continue
            local_guess = em.split("@", 1)[0].replace(".", " ").replace("-", " ").title()
            rows_by_email[em] = {
                "domain": domain,
                "provenance": provenance,
                "kind": kind,
                "name": local_guess,
                "organization": local_guess,
                "email": em,
                "extra_emails": "",
                "phone": "",
                "city_region": region,
                "country": country,
                "language": language or country,
                "website": final_url,
                "source_url": final_url,
                "harvested_at": harvested_at,
            }

        if pages_to_visit and pace_seconds > 0:
            time.sleep(pace_seconds)

    target_dir = out_dir or DEFAULT_HARVESTS_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(target_dir, 0o700)
    except OSError:
        pass

    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    csv_path = target_dir / f"{stamp}_{_slugify(provenance or region)}_{_slugify(region)}.csv"
    fieldnames = [
        "domain", "provenance", "kind", "name", "organization", "email",
        "extra_emails", "phone", "city_region", "country", "language",
        "website", "source_url", "harvested_at",
    ]
    rows = [rows_by_email[k] for k in sorted(rows_by_email)]
    with csv_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    try:
        os.chmod(csv_path, 0o600)
    except OSError:
        pass

    return {
        "csv_path": str(csv_path),
        "rows_extracted": len(rows),
        "pages_fetched": pages_fetched,
        "domain": domain,
        "provenance": provenance,
        "region": region,
    }


def load_approved_harvests(harvests_root: Path | None = None) -> list[ContactObservation]:
    """Load ContactObservations ONLY from <harvests_root>/approved/*.csv."""
    root = harvests_root or DEFAULT_HARVESTS_DIR
    approved_dir = root / "approved"
    if not approved_dir.is_dir():
        return []

    out: list[ContactObservation] = []
    for csv_file in sorted(approved_dir.glob("*.csv")):
        with csv_file.open("r", encoding="utf-8", errors="replace") as fh:
            for r in csv.DictReader(fh):
                domain = (r.get("domain") or "main").strip().lower()
                provenance = (r.get("provenance") or "Src/Harvest-Directory").strip()
                _validate_harvest_firewall(domain, provenance)
                emails = extract_emails(r.get("email") or "")
                if not emails:
                    continue
                extra = extract_emails(r.get("extra_emails") or "")
                kinds = [k.strip() for k in (r.get("kind") or "").split(",") if k.strip()]
                extra_labels = [LABEL_BTEB] if domain == "bteb" else []
                out.append(
                    ContactObservation(
                        domain=domain,
                        primary_email=emails[0],
                        extra_emails=[e for e in extra if e != emails[0]],
                        display_name=(r.get("name") or "").strip(),
                        organization=(r.get("organization") or "").strip(),
                        phone=(r.get("phone") or "").strip(),
                        city_region=(r.get("city_region") or "").strip(),
                        country=(r.get("country") or "").strip(),
                        website=(r.get("website") or "").strip(),
                        source_label=provenance,
                        extra_labels=extra_labels,
                        kind_labels=kinds or ["Kind/Promoter-Curator"],
                        language=(r.get("language") or "").strip(),
                        status="Harvested (Approved)",
                        details=f"Source: {(r.get('source_url') or '').strip()}",
                        fallback_slug=f"harvest-{_slugify(emails[0])}",
                    )
                )
    return out


def render_probe_text(res: dict[str, Any]) -> str:
    """Render concise human-readable summary of a probe_directory_url() result."""
    lines = [
        f"URL:      {res['final_url']} (HTTP {res['http_status']})",
        f"Verdict:  {res['verdict']}" + (f" ({res['error']})" if res.get("error") else ""),
        f"Title:    {res.get('title') or '—'}",
        f"Metrics:  emails={res['emails_found']} · dir_links={res['directory_links_count']} · "
        f"li={res['list_items']} · tr={res['table_rows']} · chars={res['visible_chars']} · "
        f"pagination={res['has_pagination']}",
    ]
    if res.get("sample_domains"):
        lines.append("Domains:  " + ", ".join(res["sample_domains"]))
    if res.get("sample_directory_links"):
        lines.append("Child directory links (top):")
        for lbl, link in res["sample_directory_links"][:10]:
            lines.append(f"  · {lbl[:48]} -> {link}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="Probe or harvest public contact directories")
    parser.add_argument("--probe", default="", help="Probe a URL for directory yield (read-only)")
    parser.add_argument("--harvest", default="", help="Harvest contacts from a verified URL into 0600 CSV")
    parser.add_argument("--region", default="Unknown", help="Region/state label")
    parser.add_argument("--country", default="DE", help="2-letter country code")
    parser.add_argument("--kind", default="Kind/Choir-Kantorei", help="Canonical Kind/* label")
    parser.add_argument("--provenance", default="Src/Harvest-Directory", help="Canonical Src/* provenance label")
    parser.add_argument("--domain", default="main", choices=["main", "bteb"], help="Firewall domain")
    parser.add_argument("--language", default="", help="Language code")
    parser.add_argument("--follow", type=int, default=0, help="Max same-domain child directory links to follow")
    parser.add_argument("--timeout", type=int, default=20, help="HTTP timeout seconds")
    parser.add_argument("--json", action="store_true", help="Output JSON")

    args = parser.parse_args(argv)
    if args.probe:
        res = probe_directory_url(args.probe, timeout=args.timeout)
        print(json.dumps(res, indent=2, ensure_ascii=False) if args.json else render_probe_text(res))
        return 0 if res["verdict"] != "ERROR" else 1

    if args.harvest:
        res = harvest_directory_url(
            args.harvest,
            region=args.region,
            country=args.country,
            kind=args.kind,
            provenance=args.provenance,
            domain=args.domain,
            language=args.language,
            follow_links=args.follow,
            timeout=args.timeout,
        )
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    parser.print_help()
    return 2
