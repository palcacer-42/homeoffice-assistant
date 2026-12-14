"""Desk 1: Academic & Professorship Radar (Italy AFAM / inPA + Worldwide)."""

from __future__ import annotations

from typing import Any

from ..db import Database
from .common import (
    extract_links_from_html,
    fetch_searxng,
    http_get,
    http_post_json,
    match_keywords,
    normalize_date,
    parse_rss_or_atom,
    strip_html,
)

INPA_SEARCH_URL = "https://portale.inpa.gov.it/concorsi-smart/api/concorso-public-area/search-better"


def excluded_reason(cfg: dict[str, Any], text: str) -> str | None:
    """Cátedras que no encajan con el perfil (guitarra clásica, música coral).

    Se aplica salvo que el texto nombre también un término del núcleo del perfil
    ("chitarra barocca", "liuto", "theorbo", "AFAM023", …): una cátedra de guitarra
    clásica con un apartado de música antigua sigue siendo una cátedra de guitarra
    clásica, pero un bando de laúd que menciona el coro de la escuela no se pierde.
    """
    prof = cfg["profile"]
    low = text.lower()
    if not match_keywords(low, prof.get("academic_exclude_keywords", [])):
        return None
    if match_keywords(low, prof.get("academic_urgent_keywords", [])):
        return None
    return ", ".join(match_keywords(low, prof.get("academic_exclude_keywords", []))[:3]) or "fuera de perfil"


def puntual_hits(cfg: dict[str, Any], text: str) -> list[str]:
    """Proyectos puntuales: laúd como instrumento secundario, tablatura, estilo.

    Alex no oposita a una cátedra de guitarra, pero sí puede dar clases de laúd
    a guitarristas o cursos de tablatura e interpretación. Eso entra como
    oportunidad puntual ("high"), nunca como cátedra urgente.
    """
    prof = cfg["profile"]
    low = text.lower()
    formats = match_keywords(low, prof.get("academic_puntual_keywords", []))
    if not formats:
        return []
    core = match_keywords(low, prof.get("academic_urgent_keywords", []))
    core += [k for k in ("tablatura", "intavolatura", "tablature", "liuto", "lute") if k in low]
    if not core:
        return []
    return [f"puntual:{f}" for f in formats[:3]]


def classify_academic(cfg: dict[str, Any], text: str) -> tuple[str, list[str]]:
    prof = cfg["profile"]
    puntual = puntual_hits(cfg, text)
    if puntual:
        # Un curso/seminario de tablatura o de laúd para guitarristas sí es suyo.
        return "high", puntual
    if excluded_reason(cfg, text):
        # Nunca sube de "low": la cátedra de guitarra clásica y la de coral no son su perfil.
        return "low", []
    urgent_hits = match_keywords(text, prof.get("academic_urgent_keywords", []))
    if urgent_hits:
        return "urgent", urgent_hits

    watch_hits = match_keywords(text, prof.get("academic_watch_keywords", []))
    # Distinguish specific secondary instrument/role hits vs generic "conservatorio"
    strong_secondary = [h for h in watch_hits if h.lower() != "conservatorio"]
    if strong_secondary:
        return "high", watch_hits
    if watch_hits:
        return "low", watch_hits
    return "low", []


def collect_inpa(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    inpa_cfg = cfg["sources"].get("inpa", {})
    if not inpa_cfg.get("enabled", True):
        return {"source": "inpa", "added": 0, "seen": 0, "errors": []}

    page_size = int(inpa_cfg.get("page_size", 25))
    added = 0
    seen = 0
    errors: list[str] = []
    seen_ids: set[str] = set()

    for query in inpa_cfg.get("queries", ["AFAM023", "liuto", "conservatorio"]):
        try:
            url = f"{INPA_SEARCH_URL}?page=0&size={page_size}"
            payload = {"text": query, "categoryId": None, "regioneId": None, "status": ["OPEN"]}
            _, data = http_post_json(url, payload, timeout=15)
        except Exception as exc:
            errors.append(f"inPA query '{query}': {exc}")
            continue

        for entry in data.get("content", []):
            cid = str(entry.get("id") or "")
            if not cid or cid in seen_ids:
                continue
            seen_ids.add(cid)
            seen += 1

            title = (entry.get("titolo") or "").strip()
            desc = strip_html(entry.get("descrizione") or entry.get("descrizioneBreve") or "")
            enti = ", ".join(entry.get("entiRiferimento") or [])
            sedi = ", ".join(entry.get("sedi") or [])
            codice = entry.get("codice") or ""
            full_text = f"{codice} | {title} | {enti} | {sedi} | {desc}"

            priority, hits = classify_academic(cfg, full_text)
            detail_url = f"https://www.inpa.gov.it/bandi-e-avvisi/dettaglio-bando-avviso/?concorso_id={cid}"
            media_id = entry.get("allegatoMediaId")
            if media_id:
                desc = f"{desc}\n\nPDF Bando: https://portale.inpa.gov.it/api/media/{media_id}"

            _, is_new = db.upsert_item(
                {
                    "desk": "academic",
                    "source": "inpa_gov_it",
                    "external_id": cid,
                    "url": detail_url,
                    "title": title,
                    "institution": enti,
                    "location": sedi,
                    "published_at": normalize_date(entry.get("dataPubblicazione")),
                    "deadline_at": normalize_date(entry.get("dataScadenza")),
                    "raw_text": desc,
                    "rule_priority": priority,
                    "matched_keywords": hits,
                }
            )
            if is_new:
                added += 1

    return {"source": "inpa_gov_it", "added": added, "seen": seen, "errors": errors}


def collect_academic_desk(cfg: dict[str, Any], db: Database) -> dict[str, Any]:
    stats = {"desk": "academic", "added": 0, "seen": 0, "errors": [], "by_source": {}}

    # 1. Italy inPA official JSON API
    res = collect_inpa(cfg, db)
    stats["added"] += res["added"]
    stats["seen"] += res["seen"]
    stats["errors"].extend(res["errors"])
    stats["by_source"]["inpa_gov_it"] = res

    # 2. RSS feeds tagged desk == academic
    for feed in cfg["sources"].get("rss_feeds", []):
        if not feed.get("enabled", True) or feed.get("desk") != "academic":
            continue
        name = feed["name"]
        f_added = 0
        f_seen = 0
        try:
            _, xml_text = http_get(feed["url"], timeout=15)
            entries = parse_rss_or_atom(xml_text)
            for e in entries:
                f_seen += 1
                priority, hits = classify_academic(cfg, f"{e['title']} {e['raw_text']}")
                # Academic music job boards are already domain-filtered; elevate unmatched to normal so AI can inspect
                if priority == "low":
                    priority = "normal"
                _, is_new = db.upsert_item(
                    {
                        "desk": "academic",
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

    # 3. HTML watchers tagged desk == academic
    for watcher in cfg["sources"].get("html_watchers", []):
        if not watcher.get("enabled", True) or watcher.get("desk") != "academic":
            continue
        name = watcher["name"]
        w_added = 0
        w_seen = 0
        try:
            _, body = http_get(watcher["url"], timeout=15)
            mode = watcher.get("mode", "page_diff")
            if mode == "links":
                links = extract_links_from_html(watcher["url"], body, watcher["link_regex"])
                for lnk in links[:30]:
                    w_seen += 1
                    priority, hits = classify_academic(cfg, lnk["title"])
                    _, is_new = db.upsert_item(
                        {
                            "desk": "academic",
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
                    priority, hits = classify_academic(cfg, text[:4000])
                    _, is_new = db.upsert_item(
                        {
                            "desk": "academic",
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

    # 4. Optional SearXNG discovery queries
    sx = cfg["sources"].get("searxng", {})
    if sx.get("enabled"):
        for q in sx.get("queries", []):
            if q.get("desk") != "academic":
                continue
            qname = q["name"]
            q_added = 0
            q_seen = 0
            try:
                results = fetch_searxng(sx["base_url"], q["q"], q.get("time_range", "month"))
                for r in results:
                    q_seen += 1
                    priority, hits = classify_academic(cfg, f"{r['title']} {r['raw_text']}")
                    _, is_new = db.upsert_item(
                        {
                            "desk": "academic",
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
