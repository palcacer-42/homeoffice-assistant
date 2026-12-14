"""`ho pi-doc` — pasar a `pi` el documento que estabas mirando, sin copiar nada.

El visor (`ho view`) se cierra y deja una shell en el directorio del documento con
`HO_DOC` exportado. Desde esa misma panel se escribe `ho pi-doc` y `pi` arranca con
el fichero en contexto (`AGENTS.md`), igual que la tecla `p` del cockpit: sin prompt
en argv, sin tokens gastados hasta que Alex escriba.

Why not a giant argv prompt: the cockpit already learned that lesson (2026-12-13) —
the context lives in `AGENTS.md` inside the working directory, `pi` reads it, and
the prompt itself is only "espera mis instrucciones".
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

# How much of the document travels as context. The office prompts cap every file at
# 40 lines for exactly this reason: a big file becomes a degenerate first turn.
DOC_LINES = 40
DOC_CHARS = 6000


def resolve_path(raw: str) -> Path | None:
    """The document: argument, else `$HO_DOC` (exported by the viewer pane)."""
    candidate = (raw or os.environ.get("HO_DOC") or "").strip()
    if not candidate:
        return None
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        return path.resolve() if path.exists() else path
    except OSError:
        return path


def context_dir(path: Path) -> Path:
    """One directory per document, stable across runs (so `pi` can be resumed)."""
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    key = hashlib.sha1(str(path).encode("utf-8")).hexdigest()[:10]
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "-" for ch in path.stem)[:40] or "doc"
    return Path(base) / "homeoffice" / "agent" / f"doc-{safe}-{key}"


def read_excerpt(path: Path, lines: int = DOC_LINES, chars: int = DOC_CHARS) -> str:
    """First lines of the document, capped. Unreadable file → a note, never an error."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return f"(no se pudo leer el documento: {type(exc).__name__})"
    head = text.splitlines()[:lines]
    out = "\n".join(head)
    if len(out) > chars:
        out = out[:chars] + "\n…"
    total = len(text.splitlines())
    if total > len(head):
        out += f"\n… ({total - len(head)} líneas más en el fichero)"
    return out


def build_context(path: Path, *, targets: list[str] | None = None) -> str:
    """The `AGENTS.md` body `pi` reads: what this document is, and the guardrails."""
    excerpt = read_excerpt(path)
    extra = ""
    if targets:
        extra = "\nRelacionado:\n" + "\n".join(f"- {t}" for t in targets if t) + "\n"
    return (
        f"# Contexto: documento abierto en el visor\n\n"
        f"Vengo del visor (`ho view`); este es el documento que estaba mirando.\n\n"
        f"- **Documento:** `{path}`\n"
        f"- **Directorio:** `{path.parent}`\n"
        f"- **Tamaño:** {path.stat().st_size if path.exists() else 0} bytes\n"
        f"{extra}\n"
        f"## Primeras {DOC_LINES} líneas\n\n"
        f"```text\n{excerpt}\n```\n\n"
        "## Guardarraíles\n\n"
        "- **Espera mis instrucciones; no empieces por tu cuenta.** Lee lo que haga falta y pregunta.\n"
        "- El documento es del brain: **append-only**, no se reescribe ni se borra texto de otro agente.\n"
        "- Nada se envía, se publica, se paga ni se agenda sin que yo lo apruebe explícitamente.\n"
        "- Cortafuegos BTEB ↔ Aperto: no mezcles los dos mundos ni sus datos.\n"
        "- Sin credenciales, sin PII. Si algo no lo sabes, escribe `[VERIFY]` en vez de inventarlo.\n"
    )


def write_context(path: Path, *, targets: list[str] | None = None) -> Path:
    """Write `AGENTS.md` into the document's own context directory and return it."""
    work_dir = context_dir(path)
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "AGENTS.md").write_text(build_context(path, targets=targets), encoding="utf-8")
    return work_dir


def pi_command(cfg: dict[str, Any]) -> list[str]:
    """The same command the cockpit's `p` builds (pi_bin + model + extra_args)."""
    import shutil

    agent = (cfg or {}).get("agent") or {}
    pi_bin = (agent.get("pi_bin") or "").strip() or shutil.which("pi") or "pi"
    cmd = [pi_bin]
    model = (agent.get("model") or "").strip()
    if model:
        cmd += ["--model", model]
    cmd += list(agent.get("extra_args") or [])
    return cmd


def cmd_pi_doc(cfg: dict[str, Any], raw_path: str = "", *, dry_run: bool = False) -> int:
    """`ho pi-doc [PATH]`: write the context and hand the terminal to `pi`."""
    import subprocess

    path = resolve_path(raw_path)
    if path is None:
        print(
            "pi-doc: no sé qué documento abrir.\n"
            "  Uso: ho pi-doc <ruta>   ·   dentro del panel del visor: ho pi-doc (lee $HO_DOC)",
            flush=True,
        )
        return 2
    if not path.exists():
        print(f"pi-doc: no existe: {path}", flush=True)
        return 1
    work_dir = write_context(path)
    cmd = pi_command(cfg)
    if dry_run:
        print(f"contexto: {work_dir / 'AGENTS.md'}")
        print(f"cwd pi:   {work_dir}")
        print(f"documento: {path}")
        print(f"comando:  {' '.join(cmd)}")
        return 0
    print(
        f"pi arranca con {path.name} en contexto ({work_dir / 'AGENTS.md'}) — espera tus instrucciones.",
        flush=True,
    )
    try:
        return subprocess.call(cmd, cwd=str(work_dir))
    except FileNotFoundError:
        print(f"pi-doc: no encuentro '{cmd[0]}'. Ajusta agent.pi_bin o HOMEOFFICE_PI_BIN.", flush=True)
        return 127
