"""Hybrid AI router talking to the Pi's ai-gateway (:4000).

Design:
- Probes GET /health on ai-gateway first.
- If a fast floating muscle (Mac oMLX or Ryzen Ollama) is online for `chat`,
  drains queued items via /v1/chat/completions.
- If no fast muscle is online (and require_muscle=True), gracefully skips batch
  AI work so the 4 GB Pi never stalls on slow CPU inference; items stay queued
  in SQLite until Mac or Ryzen wakes up.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any


SYSTEM_PROMPT = """You are the HomeOffice Secretary for Alex Example:
- Historical plucked-strings specialist (Renaissance/Baroque lute, theorbo, Baroque guitar, basso continuo, early music; Italian AFAM sector AFAM023 / legacy COMA/02).
- OUT OF PROFILE: classical/modern guitar *chairs* (CODI/02 concorso/cattedra), choral conducting and choral-music *chairs* (COMI/01–02), school choirs. Score them 0-25 regardless of how well written the bando is.
- IN PROFILE AS ONE-OFF WORK (puntual, 60-75): teaching lute/theorbo as a SECOND instrument to guitarists, courses/seminars/masterclasses on tablature (intavolatura) and interpretive style, early-music workshops. These are not chairs — they are short engagements, and they do fit him.
- Managing Director of Aperto Artists (Aperto Concert Management, Berlin/International), representing Barocktrompeten Ensemble Berlin (BTEB), Alex Example Solo, Ensemble Voz Latina, Mecatl, Corde Pelli e Passioni, and 5 Tier-2 early-music ensembles.

Evaluate ONE incoming web item and return STRICT JSON ONLY (no markdown, no extra text) with these exact keys:
{
  "relevant": true or false,
  "score": integer 0-100,
  "category": "afam" | "academic_world" | "agency_call" | "agency_news" | "noise",
  "deadline": "YYYY-MM-DD" or null,
  "matched_projects": ["project names from the roster that fit, or empty list"],
  "project": "bteb" | "aperto" | "both" | "none",
  "summary_short": "1-2 concise sentences in Spanish explaining what this is and why it matters (or doesn't).",
  "next_action": "Concrete next step in Spanish (e.g. 'Revisar requisitos del Allegato B antes del 20 dic' or 'Ignorar — instrumento no compatible')."
}

Scoring guide:
- 85-100: Actionable direct match (AFAM023/COMA/02 lute/early music professorship or conservatory vacancy, OR an open call / Bewerbung / residency / showcase accepting ensemble applications for BTEB / Alex Solo / Aperto Tier 1).
- 65-84: Actionable secondary match (Italian Conservatorio chamber-music or musicology bando, international early-music teaching job, one-off lute/tablature teaching for guitarists, or concrete funding/grant/festival call).
- 40-59: Non-actionable industry news (concert reviews, album releases, appointment announcements with no open call) — NEVER score pure news above 55.
- 0-39: Unrelated instrument/role (violin, oboe, orchestral chorus, choral conducting, classical guitar, 19th-c. conducting, admin staff) or expired/generic noise.
"""


def check_muscle(cfg: dict[str, Any]) -> dict[str, Any]:
    """Query ai-gateway /health and decide whether fast chat muscle is available."""
    gw = cfg["ai_gateway"]
    base = gw["base_url"].rstrip("/")
    preferred = set(gw.get("preferred_upstreams", ["mac-omlx", "ryzen-ollama", "mac-ollama"]))
    try:
        req = urllib.request.Request(f"{base}/health", headers={"Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=5) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as exc:
        return {"reachable": False, "muscle_online": False, "active_chat": [], "error": str(exc)}

    upstreams = data.get("upstreams", {})
    active_chat: list[str] = []
    preferred_chat: list[str] = []
    for name, info in upstreams.items():
        if info.get("state") == "up" and info.get("role") in ("chat", "both", None):
            active_chat.append(name)
            if name in preferred:
                preferred_chat.append(name)

    muscle_online = bool(preferred_chat) if gw.get("require_muscle", True) else bool(active_chat)
    return {
        "reachable": True,
        "muscle_online": muscle_online,
        "active_chat": active_chat,
        "preferred_chat": preferred_chat,
        "raw": data,
    }


_RULES_CACHE: dict[str, tuple[float, str]] = {}
RULES_TTL_SECONDS = 600


def learned_rules_block(cfg: dict[str, Any]) -> str:
    """Distilled rules from the learning ledger, for the system prompt.

    Cached for 10 minutes so a long triage batch re-reads the office DB once, not
    per item. Never fatal: a broken/missing ledger must not stop the triage.
    """
    try:
        import time

        from . import learn
        from . import office_db as odb

        path = odb.db_path(cfg)
        cached = _RULES_CACHE.get(path)
        if cached and (time.time() - cached[0]) < RULES_TTL_SECONDS:
            return cached[1]
        conn = odb.connect(path)
        try:
            block = learn.rules_prompt(conn)
        finally:
            conn.close()
        _RULES_CACHE[path] = (time.time(), block)
        return block
    except Exception:  # noqa: BLE001 - learning must never break scoring
        return ""


def _rules_suffix(cfg: dict[str, Any]) -> str:
    block = learned_rules_block(cfg)
    return f"\n\n{block}" if block else ""


def cap_score(score: int, rule_priority: str) -> int:
    """Clamp AI score by deterministic rule_priority so noise cannot float up."""
    clamped = max(0, min(100, int(score)))
    prio = (rule_priority or "").strip().lower()
    if prio == "high":
        return min(clamped, 75)
    if prio == "low":
        return min(clamped, 40)
    return clamped


def _extract_json_object(text: str) -> dict[str, Any]:
    """Strip <think> tags / code fences and parse the JSON object."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
    cleaned = re.sub(r"\s*```$", "", cleaned)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValueError(f"No JSON object found in model output: {cleaned[:200]}")
    return json.loads(cleaned[start : end + 1])


def triage_item(cfg: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
    """Call ai-gateway /v1/chat/completions to score & summarize a single item."""
    gw = cfg["ai_gateway"]
    base = gw["base_url"].rstrip("/")
    roster_lines = "\n".join(f"- {r}" for r in cfg["profile"].get("agency_roster", []))
    user_prompt = (
        f"Desk: {item['desk']}\n"
        f"Source: {item['source']}\n"
        f"Title: {item['title']}\n"
        f"Institution: {item.get('institution', '')}\n"
        f"Location: {item.get('location', '')}\n"
        f"Published: {item.get('published_at', '')}\n"
        f"Known deadline: {item.get('deadline_at', '')}\n"
        f"URL: {item['url']}\n"
        f"Rule priority: {item.get('rule_priority', '')} (matched: {item.get('matched_keywords', '')})\n\n"
        f"Agency Roster Reference:\n{roster_lines}\n\n"
        f"Content excerpt:\n{(item.get('raw_text') or '')[:2600]}"
    )

    payload: dict[str, Any] = {
        "model": gw.get("model", "homecloud-chat:latest"),
        "temperature": 0.1,
        "max_tokens": 450,
        "reasoning_effort": "none",
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT + _rules_suffix(cfg)},
            {"role": "user", "content": user_prompt},
        ],
    }
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if gw.get("api_key"):
        headers["Authorization"] = f"Bearer {gw['api_key']}"

    req = urllib.request.Request(
        f"{base}/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    timeout = int(gw.get("timeout_seconds", 60))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            resp = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"ai-gateway HTTP {exc.code}: {body}") from exc

    msg = resp["choices"][0]["message"]
    content = msg.get("content") or ""
    if not content.strip():
        raise ValueError("Empty content from model (possible thinking-model trap)")

    parsed = _extract_json_object(content)
    score = cap_score(int(parsed.get("score", 0)), str(item.get("rule_priority") or ""))
    matched = parsed.get("matched_projects") or []
    if isinstance(matched, str):
        matched = [matched]
    project = str(parsed.get("project") or "").strip().lower()
    if project not in ("bteb", "aperto", "both", "none"):
        project = ""
    return {
        "relevant": bool(parsed.get("relevant", score >= 50)),
        "score": score,
        "category": str(parsed.get("category", "noise")),
        "deadline": parsed.get("deadline") or item.get("deadline_at") or "",
        "matched_projects": [str(x) for x in matched if x],
        "project": project,
        "summary_short": str(parsed.get("summary_short", "")).strip(),
        "next_action": str(parsed.get("next_action", "")).strip(),
    }
