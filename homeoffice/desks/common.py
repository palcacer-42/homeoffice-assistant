"""Shared HTTP, HTML, RSS, and deterministic keyword-scoring utilities (stdlib only)."""

from __future__ import annotations

import html
import json
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime
from typing import Any

USER_AGENT = "Mozilla/5.0 (compatible; HomeOfficeAssistant/0.1; +https://homecloud.local)"


def http_get(url: str, timeout: int = 15, headers: dict[str, str] | None = None) -> tuple[int, str]:
    hdrs = {"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        charset = r.headers.get_content_charset() or "utf-8"
        return r.status, r.read().decode(charset, "replace")


def http_post_json(url: str, payload: dict[str, Any], timeout: int = 15) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode("utf-8", "replace"))


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    text = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", raw, flags=re.S | re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = html.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def normalize_date(raw: str | None) -> str:
    """Convert ISO/RFC timestamps into YYYY-MM-DD when possible."""
    if not raw:
        return ""
    s = raw.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2})", s)
    if m:
        return m.group(1)
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return s[:20]


def match_keywords(text: str, keywords: list[str]) -> list[str]:
    low = text.lower()
    hits: list[str] = []
    for kw in keywords:
        k = kw.lower().strip()
        if not k:
            continue
        # Short tokens get word-boundary matching; phrases use substring matching
        if len(k) <= 5 and "/" not in k and " " not in k:
            if re.search(rf"\b{re.escape(k)}\b", low):
                hits.append(kw)
        elif k in low:
            hits.append(kw)
    return hits


def parse_rss_or_atom(xml_text: str) -> list[dict[str, str]]:
    """Parse standard RSS 2.0 or Atom feeds using stdlib xml.etree."""
    root = ET.fromstring(xml_text)
    items: list[dict[str, str]] = []

    # RSS 2.0 <channel><item>
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        pub = (item.findtext("pubDate") or item.findtext("{http://purl.org/dc/elements/1.1/}date") or "").strip()
        desc = (
            item.findtext("{http://purl.org/rss/1.0/modules/content/}encoded")
            or item.findtext("description")
            or ""
        )
        if title and link:
            items.append(
                {
                    "external_id": guid,
                    "title": html.unescape(title),
                    "url": link,
                    "published_at": normalize_date(pub),
                    "raw_text": strip_html(desc),
                }
            )

    if items:
        return items

    # Atom <entry>
    ns = {"a": "http://www.w3.org/2005/Atom"}
    for entry in root.findall(".//a:entry", ns) or root.findall(".//entry"):
        title = (entry.findtext("a:title", namespaces=ns) or entry.findtext("title") or "").strip()
        link_el = entry.find("a:link[@href]", ns) or entry.find("link[@href]")
        link = link_el.attrib.get("href", "").strip() if link_el is not None else ""
        eid = (entry.findtext("a:id", namespaces=ns) or entry.findtext("id") or link).strip()
        pub = (
            entry.findtext("a:updated", namespaces=ns)
            or entry.findtext("a:published", namespaces=ns)
            or entry.findtext("updated")
            or ""
        ).strip()
        summary = (
            entry.findtext("a:content", namespaces=ns)
            or entry.findtext("a:summary", namespaces=ns)
            or entry.findtext("summary")
            or ""
        )
        if title and link:
            items.append(
                {
                    "external_id": eid,
                    "title": html.unescape(title),
                    "url": link,
                    "published_at": normalize_date(pub),
                    "raw_text": strip_html(summary),
                }
            )
    return items


def extract_links_from_html(base_url: str, page_html: str, link_regex: str) -> list[dict[str, str]]:
    """Extract unique (url, title) pairs matching link_regex from an HTML page."""
    pattern = re.compile(link_regex, re.I)
    seen: set[str] = set()
    results: list[dict[str, str]] = []
    for href, inner in re.findall(r'<a[^>]+href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', page_html, flags=re.S | re.I):
        href = html.unescape(href).strip()
        if not pattern.search(href):
            continue
        abs_url = urllib.parse.urljoin(base_url, href)
        if abs_url in seen:
            continue
        title = strip_html(inner)
        if len(title) < 6:
            # Derive readable title from URL slug if anchor wraps an image/icon
            slug = urllib.parse.urlparse(abs_url).path.rstrip("/").split("/")[-1]
            title = slug.replace("-", " ").replace("_", " ").strip().title()
        if len(title) < 6:
            continue
        seen.add(abs_url)
        results.append({"url": abs_url, "title": title})
    return results


def fetch_searxng(base_url: str, query: str, time_range: str = "month") -> list[dict[str, str]]:
    """Query a self-hosted SearXNG instance's JSON API."""
    params = urllib.parse.urlencode({"q": query, "format": "json", "time_range": time_range})
    url = f"{base_url.rstrip('/')}/search?{params}"
    _, body = http_get(url, timeout=15, headers={"Accept": "application/json"})
    data = json.loads(body)
    out: list[dict[str, str]] = []
    for r in data.get("results", [])[:15]:
        if r.get("url") and r.get("title"):
            out.append(
                {
                    "external_id": r["url"],
                    "url": r["url"],
                    "title": r["title"].strip(),
                    "published_at": normalize_date(r.get("publishedDate") or ""),
                    "raw_text": (r.get("content") or "").strip(),
                }
            )
    return out
