"""Proyecto de cada fila: BTEB o Aperto — la pared de fuego, aplicada en la vista.

Tres fuentes, en este orden (la primera que responde manda):

1. ``items.item_project`` — lo que Alex decidió a mano en el cockpit (tecla ``c``).
2. ``items.ai_project`` — lo que el triaje local respondió al clasificar el ítem.
3. Palabras clave deterministas sobre título / institución / texto.

El resultado es siempre una de ``bteb``, ``aperto``, ``both`` (sirve a los dos) o
``""`` (sin clasificar). Los ítems sin clasificar **no se esconden**: se muestran
en las dos pestañas marcados como pendientes de clasificar, porque esconderlos
sería justo el error que la pared de fuego quiere evitar.

Nada de red, nada de IA: esto tiene que funcionar sin músculo y sin caché.
"""

from __future__ import annotations

import json
import re
from typing import Any, Iterable

PROJECT_KEYS = ("bteb", "aperto")
PROJECT_LABELS = {"bteb": "BTEB", "aperto": "Aperto"}
UNCLASSIFIED = ""        # aún sin decidir: se muestra en las dos pestañas
BOTH = "both"            # sirve a los dos proyectos
NONE_OF = "none"         # noticia de sector: no aplica a ninguna agencia

# Palabras clave deterministas. Se comparan como palabra completa (con límites
# Unicode) para que "organ" no dispare con "organización".
DEFAULT_KEYWORDS: dict[str, tuple[str, ...]] = {
    "bteb": (
        "bteb",
        "barocktrompete",
        "barocktrompeten",
        "barocktrompetenensemble",
        "naturtrompete",
        "naturtrompeten",
        "trompete",
        "trompeten",
        "trompetist",
        "trompetista",
        "trumpet",
        "trumpets",
        "trumpeter",
        "trompette",
        "trompettes",
        "trompettiste",
        "tromba",
        "trompeta",
        "trompetas",
        "clarino",
        "timpani",
        "timpano",
        "timpanist",
        "pauken",
        "pauke",
        "timbales",
        "blechbläser",
        "blechblaser",
        "brass ensemble",
        "brass",
        "orgelkonzert",
        "orgelzyklus",
        "orgelreihe",
        "organ cycle",
        "organ series",
    ),
    "aperto": (
        "aperto",
        "aperto artists",
        "alex example",
        "alex example",
        "laute",
        "lauten",
        "lutenist",
        "lute",
        "liuto",
        "liutista",
        "tiorba",
        "theorbo",
        "theorbist",
        "theorbe",
        "arciliuto",
        "archlute",
        "chitarra",
        "chitarrista",
        "baroque guitar",
        "guitare baroque",
        "guitarra barroca",
        "vihuela",
        "viola da gamba",
        "gambist",
        "cornetto",
        "zink",
        "sackbut",
        "dulcian",
        "clavicembalo",
        "cembalo",
        "harpsichord",
        "clave",
        "voz latina",
        "mecatl",
        "corde pelli",
        "anima shirvani",
        "arlecchino",
        "viaggio musicale",
        "les musiques du roi",
        "volcania",
        "ensemble vocal",
        "vocal ensemble",
        "soprano",
        "mezzo",
        "contratenor",
        "countertenor",
        "alto solista",
    ),
}

# Nombres libres (roster del CRM, tareas, espina) → clave de proyecto.
_ALIASES: tuple[tuple[str, str], ...] = (
    ("bteb", "bteb"),
    ("barocktrompeten", "bteb"),
    ("barocktrompete", "bteb"),
    ("aperto", "aperto"),
    ("voz latina", "aperto"),
    ("mecatl", "aperto"),
    ("corde pelli", "aperto"),
    ("anima shirvani", "aperto"),
    ("arlecchino", "aperto"),
    ("viaggio musicale", "aperto"),
    ("volcania", "aperto"),
    ("les musiques du roi", "aperto"),
    ("alex example", "aperto"),
    ("solo", "aperto"),
)

_cache: dict[tuple[str, str], re.Pattern[str]] = {}


def _kw_re(keyword: str) -> re.Pattern[str]:
    pat = _cache.get(("kw", keyword))
    if pat is None:
        pat = re.compile(rf"(?<!\w){re.escape(keyword)}(?!\w)", re.IGNORECASE)
        _cache[("kw", keyword)] = pat
    return pat


def keywords_for(cfg: dict[str, Any] | None, project: str) -> tuple[str, ...]:
    """Palabras clave del proyecto, ampliables desde ``config.profile``.

    ``config.profile.project_keywords`` = ``{"bteb": [...], "aperto": [...]}``
    añade términos a los de serie; nunca los sustituye (una config vieja no
    puede dejar la pared de fuego sin vocabulario).
    """
    extra: list[str] = []
    profile = (cfg or {}).get("profile") or {}
    raw = profile.get("project_keywords") or {}
    if isinstance(raw, dict):
        val = raw.get(project)
        if isinstance(val, str):
            extra = [val]
        elif isinstance(val, Iterable):
            extra = [str(x) for x in val if str(x).strip()]
    base = DEFAULT_KEYWORDS.get(project, ())
    seen = {k.lower() for k in base}
    out = list(base)
    for term in extra:
        low = term.strip().lower()
        if low and low not in seen:
            seen.add(low)
            out.append(low)
    return tuple(out)


def normalize_name(value: Any) -> str:
    """``"BTEB"`` → ``bteb``, ``"Aperto Artists"`` → ``aperto``, resto → ``""``."""
    text = str(value or "").strip().lower()
    if not text:
        return UNCLASSIFIED
    if text in PROJECT_KEYS:
        return text
    if text in (BOTH, "ambos", "both"):
        return BOTH
    if text in (NONE_OF, "ninguno", "sector", "no aplica", "n/a"):
        return NONE_OF
    for needle, key in _ALIASES:
        if needle in text:
            return key
    return UNCLASSIFIED


def ai_project_of(item: dict[str, Any]) -> str:
    """Proyecto tal como lo dijo el triaje (columna nueva o lista de encajes)."""
    direct = normalize_name(item.get("ai_project"))
    if direct:
        return direct
    matched: Any = item.get("ai_matched_projects") or []
    if isinstance(matched, str):
        try:
            matched = json.loads(matched)
        except (ValueError, TypeError):
            matched = [matched]
    if not isinstance(matched, (list, tuple)):
        return UNCLASSIFIED
    found = {normalize_name(x) for x in matched}
    found.discard(UNCLASSIFIED)
    if not found:
        return UNCLASSIFIED
    if len(found) > 1:
        return BOTH
    return next(iter(found))


def item_text(item: dict[str, Any]) -> str:
    parts = [
        str(item.get("title") or ""),
        str(item.get("institution") or ""),
        str(item.get("location") or ""),
        str(item.get("ai_category") or ""),
        str(item.get("ai_summary") or ""),
        str(item.get("ai_next_action") or ""),
        str(item.get("raw_text") or "")[:900],
    ]
    matched = item.get("matched_keywords")
    if isinstance(matched, str) and matched.strip().startswith("["):
        try:
            matched = json.loads(matched)
        except (ValueError, TypeError):
            matched = None
    if isinstance(matched, (list, tuple)):
        parts.append(" ".join(str(x) for x in matched))
    return " ".join(p for p in parts if p)


def keyword_scores(cfg: dict[str, Any] | None, text: str) -> dict[str, int]:
    low = text.lower()
    scores: dict[str, int] = {}
    for project in PROJECT_KEYS:
        hits = sum(1 for kw in keywords_for(cfg, project) if _kw_re(kw).search(low))
        scores[project] = hits
    return scores


def source_projects(cfg: dict[str, Any] | None) -> dict[str, str]:
    """``config.sources.*[].project`` → proyecto fijo por fuente.

    Una fuente puede declarar a quién sirve (o ``none`` si es prensa de sector).
    Es la ruta durable: se decide una vez en config y no fila por fila.
    """
    sources = (cfg or {}).get("sources") or {}
    out: dict[str, str] = {}
    for key in ("rss_feeds", "html_watchers"):
        for entry in sources.get(key) or []:
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            value = str(entry.get("project") or "").strip().lower()
            if name and value in (BOTH, NONE_OF, *PROJECT_KEYS):
                out[name] = value
    return out


def classify(cfg: dict[str, Any] | None, item: dict[str, Any]) -> str:
    """Proyecto efectivo: ``bteb`` · ``aperto`` · ``both`` · ``none`` · ``""``.

    Orden: marca humana → veredicto del triaje → proyecto declarado por la fuente
    → palabras clave. La fuente va antes que las palabras clave porque una fuente
    entera (p. ej. prensa de sector) sabe mejor a quién sirve que un titular.
    """
    manual = normalize_name(item.get("item_project"))
    if manual in PROJECT_KEYS or manual in (BOTH, NONE_OF):
        return manual
    decided = ai_project_of(item)
    if decided in PROJECT_KEYS or decided == BOTH:
        return decided
    declared = source_projects(cfg).get(str(item.get("source") or ""))
    if declared:
        return declared

    scores = keyword_scores(cfg, item_text(item))
    bteb, aperto = scores.get("bteb", 0), scores.get("aperto", 0)
    if bteb and not aperto:
        return "bteb"
    if aperto and not bteb:
        return "aperto"
    if bteb and aperto:
        return BOTH
    return UNCLASSIFIED


def in_scope(project: str, scope: str | None) -> bool:
    """¿Entra esta fila en el foco global de proyecto? ``scope`` None = todo."""
    if project == NONE_OF:
        return True  # "no aplica" nunca se filtra por proyecto: no es de nadie
    if not scope:
        return True
    if project == BOTH:
        return True
    if project == UNCLASSIFIED:
        # Sin clasificar se muestra en las dos pestañas: esconderlo sería peor.
        return scope in PROJECT_KEYS
    return project == scope


def scope_label(scope: str | None) -> str:
    if scope in PROJECT_KEYS:
        return PROJECT_LABELS[scope]
    return "Todos"


def badge(project: str) -> str:
    if project == "bteb":
        return "BTEB"
    if project == "aperto":
        return "Aperto"
    if project == BOTH:
        return "BTEB+Aperto"
    if project == NONE_OF:
        return "Sector"
    return "¿proyecto?"
