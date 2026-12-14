"""Chat with `pi` from inside the office (phone, terminal, TUI later).

Model choice follows the split the user asked for:
  - **routine** work (collect, triage, digests, office shifts) stays local via
    `ai-gateway` → Mac oMLX / Ryzen;
  - **conversation** runs on the cloud model (`deepseek-flash`, pi's default).

Tool policy is deliberately narrow in v1: `read, write, edit, grep, find, ls`.
No `bash`. The reason is blast radius, not distrust: a chat box that can run shell
commands from a phone is one typo away from an incident. Anything that needs
*action* goes through the protocol that already exists — a handoff note in
`SHARED/INBOX/`, which the office shift picks up. Set `chat.tools` to widen it
when you want (e.g. add `bash`), and the change is visible in the UI badge.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from typing import Any

from . import office_db as odb

DEFAULT_CHAT = {
    "model": "",                 # empty = pi's defaultModel (currently deepseek-flash)
    "tools": "read,write,edit,grep,find,ls",
    "timeout_seconds": 240,
    "history": 6,                # turns of context injected into the prompt
    "brain": "/srv/homeoffice/Antigravity_Brain/SHARED",
    "pi_bin": "pi",
}

CHARTER = """Eres el asistente operativo de la oficina de Alex Example.

REGLAS NO NEGOCIABLES
- Nunca envíes, publiques, pagues ni firmes nada. Prepara y pide el visto bueno.
- BTEB y Aperto Artists son mundos separados: nunca cruces datos entre ambos.
- El Brain es append-only y firmado: `## YYYY-MM-DD — <hostname> (<agente>)`.
- Documentos y credenciales no salen de las máquinas locales.
- Si un dato no está en los documentos o en el Brain, escribe [VERIFICAR] en lugar de inventarlo.

CÓMO TRABAJAR
- No tienes acceso a la shell. Para que algo ocurra en la oficina escribe un handoff en
  INBOX/ siguiendo `SHARED/pi/skills/homeoffice-handoff/SKILL.md` (front-matter
  status: open, y luego el cuerpo) e indica al usuario que la oficina lo procesará.
- Para consultar datos de la oficina lee los archivos del Brain; nunca inventes cifras.
- Responde breve, en español, indicando las rutas de los archivos que toques.
"""


def _pi_bin(conf: dict[str, Any]) -> str:
    """Resolve `pi` even when the service has no PATH (systemd unit case)."""
    cand = conf["pi_bin"]
    if os.path.isabs(cand) and os.path.exists(cand):
        return cand
    found = shutil.which(cand)
    if found:
        return found
    for guess in ("/run/current-system/sw/bin/pi",
                  os.path.expanduser("~/.npm-global/bin/pi"),
                  "/usr/local/bin/pi"):
        if os.path.exists(guess):
            return guess
    return cand


def chat_cfg(cfg: dict[str, Any]) -> dict[str, Any]:
    out = dict(DEFAULT_CHAT)
    out.update({k: v for k, v in (cfg.get("chat") or {}).items() if v not in (None, "")})
    if os.environ.get("HOMEOFFICE_CHAT_MODEL"):
        out["model"] = os.environ["HOMEOFFICE_CHAT_MODEL"]
    if os.environ.get("HOMEOFFICE_CHAT_TOOLS"):
        out["tools"] = os.environ["HOMEOFFICE_CHAT_TOOLS"]
    return out


def _history(conn, thread: str, limit: int) -> list[dict[str, Any]]:
    rows = [dict(r) for r in conn.execute(
        "SELECT role, text FROM chat_messages WHERE thread = ? AND ok = 1"
        " ORDER BY id DESC LIMIT ?", (thread, limit * 2))]
    return list(reversed(rows))


def _office_context(cfg: dict[str, Any]) -> str:
    """Small, factual briefing: who exists, what is open. No secrets."""
    conn = odb.connect(odb.db_path(cfg))
    try:
        projects = [dict(r) for r in conn.execute(
            "SELECT key, domain, policy_json FROM projects ORDER BY key")]
        open_tasks = [dict(r) for r in conn.execute(
            "SELECT project, title, due_date FROM entities WHERE kind='task'"
            " AND status NOT IN ('done','dropped') ORDER BY (due_date IS NULL), due_date LIMIT 8")]
        counts = [dict(r) for r in conn.execute(
            "SELECT kind, status, COUNT(*) n FROM entities GROUP BY kind, status")]
    finally:
        conn.close()
    lines = ["PROYECTOS", *[
        f"- {p['key']} ({p['domain']}) policy={p['policy_json']}" for p in projects]]
    lines += ["", "TAREAS ABIERTAS", *[
        f"- [{t['project']}] {t['title']} (vence {t['due_date'] or '—'})" for t in open_tasks]]
    lines += ["", "CONTEOS", ", ".join(
        f"{c['kind']}/{c['status']}={c['n']}" for c in counts)]
    return "\n".join(lines)


def ask(cfg: dict[str, Any], message: str, thread: str = "office") -> dict[str, Any]:
    """One turn: pi (cloud) in --print mode, tools allowlisted, transcript stored."""
    conf = chat_cfg(cfg)
    conn = odb.connect(odb.db_path(cfg))
    try:
        hist = _history(conn, thread, int(conf["history"]))
        prompt_parts = [CHARTER, "\nESTADO DE LA OFICINA\n" + _office_context(cfg)]
        if hist:
            prompt_parts.append("\nCONVERSACIÓN ANTERIOR\n" + "\n".join(
                f"{h['role']}: {h['text']}" for h in hist))
        prompt_parts.append("\nMENSAJE DEL USUARIO\n" + message)
        prompt = "\n".join(prompt_parts)

        argv = [_pi_bin(conf), "-p", "--tools", conf["tools"]]
        if conf["model"]:
            argv += ["--model", conf["model"]]
        argv.append(prompt)

        started = time.time()
        env = dict(os.environ)
        env.setdefault("PI_CLIPBOARD_OSC52", "1")
        # The systemd unit has no PATH, and `pi` is a node script: without this the
        # child dies with "env: 'node': No such file or directory".
        parts = [os.path.dirname(_pi_bin(conf)),
                 os.path.expanduser("~/.nix-profile/bin"),   # node lives here
                 "/run/current-system/sw/bin",
                 os.path.expanduser("~/.npm-global/bin"), "/usr/local/bin", "/usr/bin", "/bin"]
        parts += [p for p in (env.get("PATH") or "").split(":") if p]
        env["PATH"] = ":".join(dict.fromkeys(parts))
        try:
            cp = subprocess.run(argv, capture_output=True, text=True,
                                cwd=conf["brain"], env=env,
                                timeout=int(conf["timeout_seconds"]))
            reply = (cp.stdout or "").strip() or (cp.stderr or "").strip()
            ok = cp.returncode == 0
        except subprocess.TimeoutExpired:
            reply, ok = f"tiempo agotado tras {conf['timeout_seconds']}s", False
        except FileNotFoundError:
            reply, ok = "pi no encontrado en el PATH de esta máquina", False
        elapsed = round(time.time() - started, 1)

        model = conf["model"] or "default (deepseek-flash)"
        now = odb.now()
        conn.execute("INSERT INTO chat_messages (ts,thread,role,text,model,seconds,ok)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (now, thread, "user", message, model, None, 1))
        conn.execute("INSERT INTO chat_messages (ts,thread,role,text,model,seconds,ok)"
                     " VALUES (?,?,?,?,?,?,?)",
                     (now, thread, "assistant", reply, model, elapsed, 1 if ok else 0))
        conn.commit()
        return {"reply": reply, "ok": ok, "seconds": elapsed, "model": model,
                "tools": conf["tools"]}
    finally:
        conn.close()


def history(cfg: dict[str, Any], thread: str = "office", limit: int = 40) -> list[dict[str, Any]]:
    conn = odb.connect(odb.db_path(cfg))
    try:
        rows = [dict(r) for r in conn.execute(
            "SELECT ts, role, text, model, seconds, ok FROM chat_messages"
            " WHERE thread = ? ORDER BY id DESC LIMIT ?", (thread, limit))]
    finally:
        conn.close()
    return list(reversed(rows))
