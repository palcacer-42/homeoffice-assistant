"""Desk 2: Aperto Artists & BTEB Concert Management Scout."""

from __future__ import annotations

from typing import Any

from ..db import Database
from .common import (
    extract_links_from_html,
    fetch_searxng,
    http_get,
    match_keywords,
    parse_rss_or_atom,
    strip_html,
)

CALL_WORDS = ("open call", "call for", "applications", "bewerbung", "ausschreibung", "deadline", "showcase", "audition")


def classify_agency(cfg: dict[str, Any], text: str) -> tuple[str, list[str]]:
    kws = cfg["profile"].get("agency_keywords", [])
    hits = match_keywords(text, kws)
    low = text.lower()
    has_call = any(w in low for w in CALL_WORDS)
    if has_call and hits:
        return "urgent", hits
    if has_call or len(hits) >= 2:
        return "high", hits
    if hits:
        return "normal", hits
    return "low", []


def collect_agency_desk(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    stats = {"desk": "agency", "added": 0, "seen": 0, "errors": [], "by_source": {}}

    # 1. RSS feeds tagged desk == agency
    for feed in cfg["sources"].get("rss_feeds", []):
        if not feed.get("enabled", True) or feed.get("desk") != "agency":
            continue
        name = feed["name"]
        f_added = 0
        f_seen = 0
        try:
            _, xml_text = http_get(feed["url"], timeout=15)
            for e in parse_rss_or_atom(xml_text):
                f_seen += 1
                priority, hits = classify_agency(cfg, f"{e['title']} {e['raw_text']}")
                _, is_new = db.upsert_item(
                    {
                        "desk": "agency",
                        "source": name,
                        "external_id": e["external_id"],
                        "url": e["url"],
                        "title": e["title"],
                        "published_at": e["published_at"],
                        "raw_text": e["raw_text"],
                        "rule_priority": priority,
                        "matched_keywords": hits,
                    }
                )
                if is_new:
                    f_added += 1
        except Exception as exc:
            stats["errors"].append(f"RSS {name}: {exc}")
        stats["added"] += f_added
        stats["seen"] += f_seen
        stats["by_source"][name] = {"added": f_added, "seen": f_seen}

    # 2. HTML link/diff watchers tagged desk == agency
    for watcher in cfg["sources"].get("html_watchers", []):
        if not watcher.get("enabled", True) or watcher.get("desk") != "agency":
            continue
        name = watcher["name"]
        w_added = 0
        w_seen = 0
        try:
            _, body = http_get(watcher["url"], timeout=15)
            mode = watcher.get("mode", "page_diff")
            if mode == "links":
                links = extract_links_from_html(watcher["url"], body, watcher["link_regex"])
                for lnk in links[:25]:
                    w_seen += 1
                    priority, hits = classify_agency(cfg, lnk["title"])
                    # Keep REMA items at least 'normal' so AI can inspect European early music calls
                    if name == "rema_news" and priority == "low":
                        priority = "normal"
                    _, is_new = db.upsert_item(
                        {
                            "desk": "agency",
                            "source": name,
                            "external_id": lnk["url"],
                            "url": lnk["url"],
                            "title": lnk["title"],
                            "rule_priority": priority,
                            "matched_keywords": hits,
                        }
                    )
                    if is_new:
                        w_added += 1
            else:
                text = strip_html(body)
                first_seen, changed = db.check_page_snapshot(name, watcher["url"], text)
                w_seen = 1
                if changed and not first_seen:
                    priority, hits = classify_agency(cfg, text[:4000])
                    _, is_new = db.upsert_item(
                        {
                            "desk": "agency",
                            "source": name,
                            "external_id": f"{name}::{hash(text)}",
                            "url": watcher["url"],
                            "title": f"[Page Changed] {name}",
                            "raw_text": text[:4000],
                            "rule_priority": "high" if priority == "low" else priority,
                            "matched_keywords": hits,
                        }
                    )
                    if is_new:
                        w_added += 1
        except Exception as exc:
            stats["errors"].append(f"Watch {name}: {exc}")
        stats["added"] += w_added
        stats["seen"] += w_seen
        stats["by_source"][name] = {"added": w_added, "seen": w_seen}

    # 3. Optional SearXNG discovery queries
    sx = cfg["sources"].get("searxng", {})
    if sx.get("enabled"):
        for q in sx.get("queries", []):
            if q.get("desk") != "agency":
                continue
            qname = q["name"]
            q_added = 0
            q_seen = 0
            try:
                results = fetch_searxng(sx["base_url"], q["q"], q.get("time_range", "month"))
                for r in results:
                    q_seen += 1
                    priority, hits = classify_agency(cfg, f"{r['title']} {r['raw_text']}")
                    _, is_new = db.upsert_item(
                        {
                            "desk": "agency",
                            "source": qname,
                            "external_id": r["external_id"],
                            "url": r["url"],
                            "title": r["title"],
                            "published_at": r["published_at"],
                            "raw_text": r["raw_text"],
                            "rule_priority": "normal" if priority == "low" else priority,
                            "matched_keywords": hits,
                        }
                    )
                    if is_new:
                        q_added += 1
            except Exception as exc:
                stats["errors"].append(f"SearXNG {qname}: {exc}")
            stats["added"] += q_added
            stats["seen"] += q_seen
            stats["by_source"][qname] = {"added": q_added, "seen": q_seen}

    return stats
