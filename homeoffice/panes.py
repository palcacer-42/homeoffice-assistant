"""Pane requests — the cockpit never manages windows, it asks the multiplexer.

Why this module exists
----------------------
`ho tui` is a single curses surface. It must *not* grow its own window manager
(splits, tabs, floating modals) when the user already runs Rex, tmux or any
other multiplexer. Instead the TUI asks for a pane, in one of two ways:

1. **Direct Rex** (same machine: `ho tui` runs inside a Rex block):
   this module talks to the Rex server itself — `rex block inspect` resolves the
   cockpit's session and window, then **one** `session.new_layer` call creates
   the floating pane in that very window. No launcher involved.
2. **Launcher** (`ho tui` runs on the Pi, the human sits elsewhere): the TUI
   emits an OSC request on stdout and the local `ho` launcher
   (scripts/ho-launcher.py) turns it into a pane on the client.

    ESC ] 1337 ; HoPane=<base64url(JSON)> BEL

So window management stays in the multiplexer, the TUI stays one window, and
the same request works from every device that runs the launcher (Mac, cachyos,
phone client): the pane opens where the human is looking, not where `ho` runs.

Protocol notes
--------------
* Payload is JSON, base64url-encoded, no newlines — it fits in one terminal
  write and cannot break the screen if a launcher is missing (the bytes are
  harmless control characters).
* `mode` is `float` (default: a **floating layer in the cockpit's own window**,
  which the human can move and arrange without losing the list), `split`
  (`rex split`, tiled beside the cockpit) or `window` (`rex run`, a separate
  tab). Override the default per session with `HO_PANE_MODE=split|window|float`.
  Alex's rule (2026-12-14): viewers and pi open **floating**, so they never
  steal a tab and can be pushed around while the list stays in place.
* Floating is deliberately **one** server call. The old path (`rex split`, then
  the client action `pane.float` with `-s <block>`) needed two Rex round-trips,
  guessed the session from a block id and could land the pane in another
  session — "se salta de sesión, tarda mucho y pierdo el texto original".
* `remote` tells the launcher to run the argv on the SSH host (`ho tui` runs on
  the Pi, where the files and `pi` actually live).
* Emitting is a no-op unless the launcher set ``HO_PANES=1`` or we are inside a
  Rex block on this machine, so every caller can try a pane first and fall back
  to the inline editor/pi. ``HO_PANES=0`` disables panes entirely.
"""

from __future__ import annotations

import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import threading
from pathlib import Path

OSC_PREFIX = "\x1b]1337;HoPane="
OSC_SUFFIX = "\x07"

MODES = ("float", "split", "window")

# Where a floating layer sits, as [x, y, w, h] fractions of the window: right
# side, full height, leaving the cockpit readable on the left.
FLOAT_BOUNDS = (0.50, 0.07, 0.48, 0.86)
FLOAT_STEP = 0.025  # cascade so a second viewer does not hide the first
_float_slots = 0
_slot_blocks: dict[str, str] = {}
_slot_lock = threading.Lock()

REX = os.environ.get("HO_REX_BIN") or ""  # resolved lazily by rex()
# Where a `rex` CLI can live. The macOS app ships it inside the bundle and does NOT
# put it on PATH — with a bare `which("rex")` the launcher silently fell back to
# plain ssh, so `ho tui` never opened a panel at all on the Mac.
REX_CANDIDATES = (
    "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex",
    "/run/current-system/sw/bin/rex",
    str(Path.home() / ".nix-profile" / "bin" / "rex"),
    "/opt/homebrew/bin/rex",
    "/usr/local/bin/rex",
)
LOG = Path(
    os.environ.get(
        "HO_PANES_LOG", str(Path.home() / ".local" / "state" / "homeoffice" / "panes.log")
    )
)
LAST_ERROR = ""


# --------------------------------------------------------------------- helpers
def rex() -> str:
    """Path to the Rex CLI on this machine ("" when there is none)."""
    global REX
    if not REX:
        REX = os.environ.get("HO_REX_BIN") or shutil.which("rex") or ""
        if not REX:
            REX = next((p for p in REX_CANDIDATES if Path(p).is_file()), "")
    return REX


def _log(*parts: object) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(" ".join(str(p) for p in parts) + "\n")
    except OSError:
        pass


def _normalise_mode(value: object) -> str:
    mode = str(value or "").strip().lower()
    return mode if mode in MODES else "float"


def default_mode() -> str:
    """Mode used when a caller does not pick one (env `HO_PANE_MODE`, else float)."""
    return _normalise_mode(os.environ.get("HO_PANE_MODE") or "float")


def remote_host() -> str:
    """SSH host the TUI itself runs on (set by the launcher); "" = local."""
    return (os.environ.get("HO_REMOTE_HOST") or "").strip()


def rex_block() -> str:
    """The Rex block this process runs in, if any (Rex sets it in every pane)."""
    return (os.environ.get("REX_BLOCK") or "").strip()


def launcher_mode() -> bool:
    """The local `ho` launcher is listening for OSC requests."""
    return os.environ.get("HO_PANES") == "1"


def direct_mode() -> bool:
    """We are inside a Rex block on this machine and can talk to Rex ourselves."""
    if os.environ.get("HO_PANES") == "0":
        return False
    return bool(rex_block()) and bool(rex())


def enabled() -> bool:
    """True when a pane request can actually become a window."""
    return launcher_mode() or direct_mode()


KEEP_OPEN_TAIL = (
    '; printf "\\n[fin] visor cerrado — shell abierta en %s\\n" "$PWD"'
    '; [ -n "$HO_DOC" ] && printf "     para retomarlo con pi: ho pi-doc  ·  Ctrl-D cierra el panel\\n"'
    '; exec "${SHELL:-/bin/sh}" -l'
)


def doc_of(argv: list[str]) -> str:
    """The document a viewer argv points at (`ho view PATH`), else ""."""
    if len(argv) >= 3 and argv[0] == "ho" and argv[1] == "view":
        return str(argv[2])
    return ""


def keep_open_command(argv: list[str], keep_open: bool) -> list[str]:
    """Wrap `argv` so the pane survives and a shell opens where the document was."""
    if not keep_open:
        return list(argv)
    doc = doc_of(argv)
    prefix = f"export HO_DOC={shlex.quote(doc)}; " if doc else ""
    return ["/bin/sh", "-lc", prefix + shlex.join(argv) + KEEP_OPEN_TAIL]


def _command(argv: list[str], keep_open: bool) -> list[str]:
    """Keep the pane on screen after its program exits, like `rex split --keep-open`.

    El panel arranca ya en el directorio del documento (el TUI pasa `cwd`), así que
    la shell que queda abierta cae donde estaba el fichero: se puede seguir leyendo
    o tocando lo que acabas de mirar sin volver a navegar.
    """
    return keep_open_command(argv, keep_open)


def _run(cmd: list[str], timeout: float = 10.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def resolve_target(anchor: str) -> tuple[str, str]:
    """(session_id, window_id) of the block we are anchored to — one call, no guessing.

    `rex block inspect` answers both. `-s block:…` does not: the API requires a
    real session id, and the old code fed it a block id, which is exactly how a
    pane ended up in another session.
    """
    out = _run([rex(), "block", "inspect", anchor, "--json"], timeout=8.0)
    if out.returncode != 0 or not out.stdout.strip():
        raise RuntimeError(f"block inspect: {(out.stderr or out.stdout).strip()[:200]}")
    data = json.loads(out.stdout)
    session_id = str(data.get("session_id") or "")
    window_id = str((data.get("block") or {}).get("window_id") or "")
    if not session_id or not window_id:
        raise RuntimeError("block inspect: sin session_id/window_id")
    return session_id, window_id


def _bounds() -> list[float]:
    """Cascade floating layers so a new viewer does not cover the previous one."""
    global _float_slots
    x, y, w, h = FLOAT_BOUNDS
    slot = _float_slots % 4
    _float_slots += 1
    x = x - slot * FLOAT_STEP
    y = y + slot * FLOAT_STEP * 0.5
    x = max(0.0, min(x, 1.0 - w))
    y = max(0.0, min(y, 1.0 - h))
    return [round(x, 3), round(y, 3), w, h]


def open_pane(payload: dict) -> bool:
    """Create the pane on this machine. Blocking; `request` calls it in a thread."""
    global LAST_ERROR
    argv = [str(a) for a in payload.get("argv") or []]
    if not argv or not rex():
        LAST_ERROR = "sin argv o sin rex"
        return False
    mode = _normalise_mode(payload.get("mode"))
    cwd = str(payload.get("cwd") or "")
    label = str(payload.get("label") or "")[:60]
    focus = bool(payload.get("focus"))
    slot = str(payload.get("slot") or "").strip()[:32]
    cmd = _command(argv, bool(payload.get("keep_open")))
    anchor = rex_block()
    try:
        if mode == "float":
            session_id, window_id = resolve_target(anchor) if anchor else ("", "")
            if not session_id:
                LAST_ERROR = "sin REX_BLOCK: no sé en qué ventana abrir"
                return False
            if slot:
                with _slot_lock:
                    old_id = _slot_blocks.pop(slot, "")
                if old_id:
                    try:
                        _run([rex(), "block", "close", old_id], timeout=5.0)
                    except (OSError, subprocess.SubprocessError):
                        pass
            options: dict[str, object] = {"command": cmd}
            if cwd:
                options["cwd"] = cwd
            body = {
                "session_id": session_id,
                "window_id": window_id,
                "bounds": _bounds(),
                "focus": focus,
                "layout": {
                    "block": {
                        "flavor": "com.superlogical.terminal.shell",
                        "label": label,
                        "options": options,
                    }
                },
            }
            out = _run(
                [rex(), "api", "call", "session.new_layer", json.dumps(body)],
                timeout=15.0,
            )
            ok = out.returncode == 0
            if not ok:
                LAST_ERROR = (out.stderr or out.stdout).strip()[:200]
            elif slot and out.stdout.strip():
                try:
                    res = json.loads(out.stdout)
                    bid = str(res.get("block_id") or (res.get("block") or {}).get("id") or res.get("id") or "")
                    if bid:
                        with _slot_lock:
                            _slot_blocks[slot] = bid
                except (ValueError, TypeError):
                    pass
            _log("float", "ok" if ok else "fail", session_id, window_id, label, LAST_ERROR)
            return ok
        rex_cmd = [rex(), "split" if mode == "split" else "run"]
        if mode == "split":
            rex_cmd += ["--split", str(payload.get("split") or "right"), "--ratio", str(int(payload.get("ratio") or 40))]
            if anchor:
                rex_cmd += ["-b", anchor]
        if cwd:
            rex_cmd += ["-c", cwd]
        if label:
            rex_cmd += ["--label", label]
        rex_cmd += ["--focus" if focus else "--focus=false", "--", *cmd]
        out = _run(rex_cmd, timeout=15.0)
        ok = out.returncode == 0
        if not ok:
            LAST_ERROR = (out.stderr or out.stdout).strip()[:200]
        _log("spawned", "ok" if ok else "fail", " ".join(rex_cmd)[:300], LAST_ERROR)
        return ok
    except (OSError, subprocess.SubprocessError, ValueError, json.JSONDecodeError) as exc:
        LAST_ERROR = f"{type(exc).__name__}: {exc}"[:200]
        _log("pane-failed", LAST_ERROR)
        return False


def last_error() -> str:
    return LAST_ERROR


def pop_error() -> str:
    """Read and clear the last failure, so the UI can report it exactly once."""
    global LAST_ERROR
    err, LAST_ERROR = LAST_ERROR, ""
    return err


def payload(
    argv: list[str],
    *,
    cwd: str | None = None,
    split: str = "right",
    ratio: int = 40,
    label: str = "",
    remote: bool | None = None,
    keep_open: bool = False,
    focus: bool = False,
    mode: str | None = None,
    slot: str = "",
) -> dict:
    """The request body shared by the OSC protocol and the direct path."""
    return {
        "argv": [str(a) for a in argv],
        "cwd": str(cwd or ""),
        "split": split,
        "ratio": int(ratio),
        "label": str(label or "")[:60],
        "remote": bool(remote_host()) if remote is None else bool(remote),
        "keep_open": bool(keep_open),
        "focus": bool(focus),
        "mode": default_mode() if mode is None else _normalise_mode(mode),
        "slot": str(slot or "")[:32],
    }


def request(
    argv: list[str],
    *,
    cwd: str | None = None,
    split: str = "right",
    ratio: int = 40,
    label: str = "",
    remote: bool | None = None,
    keep_open: bool = False,
    focus: bool = False,
    mode: str | None = None,
    slot: str = "",
) -> bool:
    """Ask for a pane. Returns True when the request was accepted.

    Callers must fall back to the inline action when this returns False.
    """
    if not argv or not enabled():
        return False
    body = payload(
        argv,
        cwd=cwd,
        split=split,
        ratio=ratio,
        label=label,
        remote=remote,
        keep_open=keep_open,
        focus=focus,
        mode=mode,
        slot=slot,
    )
    if launcher_mode():
        blob = base64.urlsafe_b64encode(
            json.dumps(body, separators=(",", ":")).encode("utf-8")
        ).decode("ascii")
        try:
            os.write(sys.stdout.fileno(), f"{OSC_PREFIX}{blob}{OSC_SUFFIX}".encode("ascii"))
        except (OSError, ValueError):
            return False
        return True
    # Direct: never block the curses loop on a Rex round-trip.
    worker = threading.Thread(target=open_pane, args=(body,), name="ho-pane", daemon=True)
    worker.start()
    return True


def decode(blob: str) -> dict:
    """Inverse of `request` — used by the launcher and by tests."""
    raw = base64.urlsafe_b64decode(blob.encode("ascii"))
    data = json.loads(raw.decode("utf-8"))
    return {
        "argv": [str(a) for a in data.get("argv") or []],
        "cwd": str(data.get("cwd") or ""),
        "split": str(data.get("split") or "right"),
        "ratio": int(data.get("ratio") or 40),
        "label": str(data.get("label") or ""),
        "remote": bool(data.get("remote")),
        "keep_open": bool(data.get("keep_open")),
        "focus": bool(data.get("focus")),
        "mode": _normalise_mode(data.get("mode") or "float"),
        "slot": str(data.get("slot") or "")[:32],
    }
