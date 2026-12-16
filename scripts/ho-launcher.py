#!/usr/bin/env python3
"""ho — HomeOffice launcher (client side).

Two jobs, one binary:

1. **Pass-through** — every `ho ...` runs on the Pi over SSH, because the Pi owns
   the canonical SQLite DB. Same contract as the old shell wrapper.

2. **Pane broker** — `ho tui` runs through a pty that this process owns. It
   scans the stream for `ESC ] 1337 ; HoPane=<b64> BEL` requests emitted by
   `homeoffice.panes`, strips them before the terminal sees them, and turns each
   one into a real multiplexer pane:

       rex split --split right --ratio 40 --focus=false --label VIEWER -- <cmd>

   `mode: "float"` (the default) is **one** server call — `rex block inspect`
   resolves the cockpit's session and window, then `session.new_layer` creates a
   floating layer in that same window, so the viewer/agent opens where the human
   can move and arrange it while the cockpit stays where it is. The older
   `rex split` + `pane.float` pair needed two round-trips, guessed the session
   from a block id and could land the pane elsewhere; that is gone.
   `mode: "split"` keeps it tiled beside the cockpit; `mode: "window"` uses
   `rex run` for a separate window/tab. Override with `HO_PANE_MODE`.

   Panes are spawned on a worker thread: a Rex round-trip must never stall the
   pty loop and freeze the cockpit while it waits.

   So the cockpit never draws windows and never cedes its terminal: the
   multiplexer is the window manager, on whichever device the human is using.
   Requests carry `remote=true` when the command must run on the Pi (where the
   files and `pi` actually live), so a viewer or agent pane opens next to the
   cockpit on the Mac while reading Pi files.

Set HO_PANES_LOG to relocate the pane log (default ~/.local/state/homeoffice/panes.log).
"""

from __future__ import annotations

import base64
import fcntl
import json
import os
import pty
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import termios
import threading
import tty
import urllib.error
import urllib.request
from pathlib import Path

HOST = os.environ.get("HOMEOFFICE_PI_HOST", "pi")
DEFAULT_API_URL = os.environ.get("HOMEOFFICE_API_URL", "http://127.0.0.1:4003")
# Where the live app lives on the Pi; used to resolve `ho view` without depending
# on the Pi's CLI already knowing that subcommand (it may lag behind a deploy).
REMOTE_APP = os.environ.get("HOMEOFFICE_PI_APP", "/srv/homeoffice/app")
# Where a `rex` CLI can live. The macOS app ships it inside the bundle and does NOT
# put it on PATH — a bare which("rex") returned None there, so this launcher silently
# fell back to plain ssh and `ho tui` never opened a panel on the Mac at all.
REX_CANDIDATES = (
    "/Applications/Rex.app/Contents/Helpers/Rex Server.rex/Contents/MacOS/rex",
    "/run/current-system/sw/bin/rex",
    str(Path.home() / ".nix-profile" / "bin" / "rex"),
    "/opt/homebrew/bin/rex",
    "/usr/local/bin/rex",
)


def find_rex() -> str:
    """First usable Rex CLI on this machine; "" when there is none."""
    explicit = (os.environ.get("HO_REX_BIN") or "").strip()
    if explicit:
        return explicit
    found = shutil.which("rex")
    if found:
        return found
    return next((p for p in REX_CANDIDATES if Path(p).is_file()), "")


REX = find_rex()
OSC_PREFIX = b"\x1b]1337;HoPane="
OSC_SUFFIX = b"\x07"
LOG = Path(os.environ.get("HO_PANES_LOG", str(Path.home() / ".local" / "state" / "homeoffice" / "panes.log")))
BRIEFING_FALLBACK = Path.home() / "Antigravity_Brain" / "SHARED" / "HOMEOFFICE" / "BRIEFING.md"

_child: subprocess.Popen | None = None
_slave_fd: int = -1


def log(*parts: object) -> None:
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(" ".join(str(p) for p in parts) + "\n")
    except OSError:
        pass


# Where a floating layer sits, as [x, y, w, h] fractions of the window.
FLOAT_BOUNDS = (0.50, 0.07, 0.48, 0.86)
FLOAT_STEP = 0.025
_float_slots = 0
_slot_blocks: dict[str, str] = {}
_slot_lock = threading.Lock()


def _tty_size() -> tuple[int, int] | None:
    try:
        cols, rows = os.get_terminal_size(0)
    except OSError:
        return None
    return max(1, cols), max(1, rows)


def _apply_size(fd: int) -> None:
    size = _tty_size()
    if not size or fd < 0:
        return
    cols, rows = size
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
    except OSError:
        pass


# --------------------------------------------------------------- passthrough
def _ssh(argv: list[str], *, force_tty: bool = False) -> int:
    tty_flag = ["-t"] if (force_tty or (os.isatty(0) and os.isatty(1))) else []
    cmd = "TERM=xterm-256color FORCE_COLOR=1 " + shlex.join(["ho", *argv])
    return subprocess.call(
        ["ssh", *tty_flag, "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", HOST, cmd]
    )


def remote_env() -> str:
    host = shlex.quote(HOST)
    return f"HO_PANES=1 HO_REMOTE_HOST={host} "


# ------------------------------------------------------------------- viewers
_VIEW_INDEX_NAMES = ("README-invio.md", "README.md", "README.txt", "index.md", "INDEX.md")


def local_view(raw: str) -> int:
    """Read-only pager on *this* machine (the launcher's own device)."""
    path = Path(raw).expanduser()
    if path.is_dir():
        chosen = next((path / n for n in _VIEW_INDEX_NAMES if (path / n).is_file()), None)
        if chosen is None:
            for p in sorted(path.iterdir()):
                if p.is_file() and p.suffix.lower() in (".md", ".markdown", ".txt", ".pdf"):
                    chosen = p
                    break
        if chosen is not None:
            path = chosen
        else:
            print(f"# {path.name}/\n")
            for p in sorted(path.iterdir(), key=lambda x: (not x.is_file(), x.name.lower())):
                if not p.name.startswith("."):
                    print(f"  {p.name}{'/' if p.is_dir() else ''}")
            return 0
    if not path.is_file():
        print(f"view: not a file: {raw}", file=sys.stderr)
        return 1
    target = str(path)
    if path.suffix.lower() == ".pdf":
        if shutil.which("pdftotext") and shutil.which("less"):
            os.execvp("sh", ["sh", "-c", 'pdftotext -layout "$1" - 2>/dev/null | less -R', "sh", target])
    for name, args in (
        ("glow", ["glow", "-p", target]),
        ("bat", ["bat", "--style=plain", "--paging=always", "--wrap=auto", target]),
        ("batcat", ["batcat", "--style=plain", "--paging=always", "--wrap=auto", target]),
        ("less", ["less", "-R", target]),
    ):
        if shutil.which(name):
            os.execvp(name, args)
    print(path.read_text(encoding="utf-8", errors="replace"))
    return 0


# ---------------------------------------------------------------- pane spawn
def _bounds() -> list[float]:
    """Cascade floating layers so a new viewer never lands exactly on the last."""
    global _float_slots
    x, y, w, h = FLOAT_BOUNDS
    slot = _float_slots % 4
    _float_slots += 1
    x = max(0.0, min(x - slot * FLOAT_STEP, 1.0 - w))
    y = max(0.0, min(y + slot * FLOAT_STEP * 0.5, 1.0 - h))
    return [round(x, 3), round(y, 3), w, h]


def _keep_open_tail() -> str:
    """Deja una shell abierta donde acaba de estar el programa.

    `$PWD` es el directorio del documento porque el visor arranca ahí: al cerrar el
    documento no hay que navegar otra vez hasta el fichero que estabas leyendo. Y
    `$HO_DOC` queda exportado, así que `ho pi-doc` retoma ese mismo documento.
    """
    return (
        '; printf "\\n[fin] visor cerrado — shell abierta en %s\\n" "$PWD"'
        '; [ -n "$HO_DOC" ] && printf "     para retomarlo con pi: ho pi-doc  ·  Ctrl-D cierra el panel\\n"'
        '; exec "${SHELL:-/bin/sh}" -l'
    )


def _doc_of(argv: list[str]) -> str:
    if len(argv) >= 3 and argv[0] == "ho" and argv[1] == "view":
        return str(argv[2])
    return ""


def _keep_open(argv: list[str], doc: str = "") -> list[str]:
    prefix = f"export HO_DOC={shlex.quote(doc)}; " if doc else ""
    return ["/bin/sh", "-lc", prefix + shlex.join(argv) + _keep_open_tail()]


def spawn_float(cmd: list[str], cwd: str, label: str, focus: bool, anchor: str, slot: str = "") -> None:
    """One server call: a floating layer in the cockpit's own window.

    `rex block inspect` answers both the session and the window of the anchor
    (the cockpit block). Feeding a block id to `-s` — the old approach — made the
    API guess, which is how a pane could open in another session.
    """
    if not anchor:
        log("float-no-anchor", label)
        return
    try:
        if slot:
            with _slot_lock:
                old_id = _slot_blocks.pop(slot, "")
            if old_id:
                try:
                    subprocess.run(
                        [REX, "block", "close", old_id],
                        capture_output=True,
                        text=True,
                        timeout=5,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
        info = subprocess.run(
            [REX, "block", "inspect", anchor, "--json"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        data = json.loads(info.stdout or "{}")
        session_id = str(data.get("session_id") or "")
        window_id = str((data.get("block") or {}).get("window_id") or "")
        if not session_id or not window_id:
            log("float-no-target", (info.stdout or info.stderr or "").strip()[:200])
            return
        options: dict[str, object] = {"command": cmd}
        if cwd:
            options["cwd"] = cwd
        body = {
            "session_id": session_id,
            "window_id": window_id,
            "bounds": _bounds(),
            "focus": bool(focus),
            "layout": {
                "block": {
                    "flavor": "com.superlogical.terminal.shell",
                    "label": label,
                    "options": options,
                }
            },
        }
        out = subprocess.run(
            [REX, "api", "call", "session.new_layer", json.dumps(body)],
            capture_output=True,
            text=True,
            timeout=15,
        )
        ok = out.returncode == 0
        if ok and slot and (out.stdout or "").strip():
            try:
                res = json.loads(out.stdout)
                bid = str(res.get("block_id") or (res.get("block") or {}).get("id") or res.get("id") or "")
                if bid:
                    with _slot_lock:
                        _slot_blocks[slot] = bid
            except (ValueError, TypeError):
                pass
        log("spawned-floating" if ok else "float-failed", label, session_id, window_id,
            (out.stdout or out.stderr or "").strip()[:200])
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError) as exc:
        log("float-failed", exc, label)


def handle_pane(blob: str) -> None:
    try:
        req = json.loads(base64.urlsafe_b64decode(blob.encode("ascii")).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a bad request must never kill the TUI
        log("bad-request", exc)
        return
    argv = [str(a) for a in req.get("argv") or []]
    if not argv or not REX:
        log("ignored", argv, "rex" if REX else "no-rex")
        return
    cwd = str(req.get("cwd") or "")
    remote = bool(req.get("remote"))
    keep_open = bool(req.get("keep_open"))
    if remote:
        if len(argv) >= 3 and argv[0] == "ho" and argv[1] == "view":
            # Resolve the viewer through the app package so a pane works even when
            # the Pi's installed `ho` predates the `view` subcommand — and start in
            # the document's directory, so the shell left open afterwards lands there.
            doc_dir = cwd or REMOTE_APP
            inner = (
                f"cd {shlex.quote(doc_dir)} && PYTHONPATH={shlex.quote(REMOTE_APP)} "
                + shlex.join(["python3", "-m", "homeoffice.view", *argv[2:]])
            )
        else:
            inner = (f"cd {shlex.quote(cwd)} && " if cwd else "") + shlex.join(argv)
        if keep_open:
            # The shell must survive on the machine that owns the files (the Pi),
            # not on this client: keep the SSH session alive instead of wrapping ssh.
            doc = _doc_of(argv)
            inner = (f"export HO_DOC={shlex.quote(doc)}; " if doc else "") + inner + _keep_open_tail()
            keep_open = False
        cmd = ["ssh", "-t", "-o", "ConnectTimeout=6", "-o", "BatchMode=yes", HOST, inner]
    else:
        cmd = argv

    mode = str(req.get("mode") or "float").strip().lower()
    if mode not in ("split", "window", "float"):
        mode = "float"
    anchor = os.environ.get("REX_BLOCK") or ""
    label = str(req.get("label") or "")[:60]
    focus = bool(req.get("focus"))
    slot = str(req.get("slot") or "").strip()[:32]
    pane_cwd = cwd if (cwd and not remote) else ""
    if keep_open:
        cmd = _keep_open(cmd, _doc_of(argv))
    if mode == "float":
        threading.Thread(
            target=spawn_float,
            args=(cmd, pane_cwd, label, focus, anchor, slot),
            name="ho-float",
            daemon=True,
        ).start()
        log("float-requested", label)
        return
    if mode == "split":
        rex = [REX, "split", "--split", str(req.get("split") or "right"), "--ratio", str(int(req.get("ratio") or 40))]
        if anchor:
            rex += ["-b", anchor]
    else:
        rex = [REX, "run"]
    if pane_cwd:
        rex += ["-c", pane_cwd]
    if label:
        rex += ["--label", label]
    rex += ["--focus" if focus else "--focus=false"]
    rex += ["--", *cmd]
    try:
        subprocess.Popen(rex, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        log("spawned", *rex)
    except OSError as exc:
        log("spawn-failed", exc, *rex)


def drain(buf: bytes) -> tuple[bytes, bytes]:
    """Strip complete pane requests from `buf`; keep partial prefixes for later."""
    out: list[bytes] = []
    while True:
        i = buf.find(OSC_PREFIX)
        if i < 0:
            keep = 0
            for k in range(len(OSC_PREFIX), 0, -1):
                if buf.endswith(OSC_PREFIX[:k]):
                    keep = k
                    break
            cut = len(buf) - keep
            out.append(buf[:cut])
            return b"".join(out), buf[cut:]
        j = buf.find(OSC_SUFFIX, i)
        if j < 0:
            out.append(buf[:i])
            return b"".join(out), buf[i:]
        out.append(buf[:i])
        handle_pane(buf[i + len(OSC_PREFIX) : j].decode("ascii", "ignore"))
        buf = buf[j + 1 :]


# ----------------------------------------------------------------- pty proxy
def _on_winch(signum: int, frame: object) -> None:  # noqa: ARG001
    _apply_size(_slave_fd)
    if _child is not None and _child.poll() is None:
        try:
            os.kill(_child.pid, signal.SIGWINCH)
        except OSError:
            pass


def _make_controlling_tty(slave: int) -> None:  # pragma: no cover - preexec only
    os.setsid()
    try:
        fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
    except OSError:
        pass


def _panes_ready() -> bool:
    """True only when Rex is present and can anchor or open panes here."""
    if not REX:
        return False
    mode = (os.environ.get("HO_PANE_MODE") or "float").strip().lower()
    return bool(os.environ.get("REX_BLOCK")) or mode in ("split", "window")


def proxy(argv: list[str]) -> int:
    global _child, _slave_fd
    override = (os.environ.get("HO_PTY_CMD") or "").strip()
    if not (os.isatty(0) and os.isatty(1)) or (not _panes_ready() and not override):
        return _ssh(argv)

    master, slave = pty.openpty()
    _slave_fd = slave
    _apply_size(slave)
    cmd = remote_env() + "TERM=xterm-256color FORCE_COLOR=1 " + shlex.join(["ho", *argv])
    override = (os.environ.get("HO_PTY_CMD") or "").strip()
    spawn = shlex.split(override) if override else [
        "ssh", "-t", "-o", "ConnectTimeout=4", "-o", "BatchMode=yes", HOST, cmd
    ]
    child = subprocess.Popen(
        spawn,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        preexec_fn=lambda: _make_controlling_tty(slave),
        close_fds=True,
    )
    _child = child
    old_handler = signal.signal(signal.SIGWINCH, _on_winch)
    saved = termios.tcgetattr(0)
    tty.setraw(0)
    buffer = b""
    try:
        while True:
            try:
                ready, _, _ = select.select([0, master], [], [], 0.5)
            except InterruptedError:
                continue
            if 0 in ready:
                try:
                    data = os.read(0, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                os.write(master, data)
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                clean, buffer = drain(buffer + data)
                if clean:
                    os.write(1, clean)
            if child.poll() is not None and not ready:
                break
    finally:
        signal.signal(signal.SIGWINCH, old_handler)
        termios.tcsetattr(0, termios.TCSADRAIN, saved)
        for fd in (master,):
            try:
                os.close(fd)
            except OSError:
                pass
    # Flush any bytes still buffered after the child exits.
    clean, _ = drain(buffer)
    if clean:
        try:
            os.write(1, clean)
        except OSError:
            pass
    return child.wait()


def find_ho_python() -> str:
    """Locate ho-python (Python + Textual) on the client machine."""
    explicit = (os.environ.get("HO_PYTHON") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    found = shutil.which("ho-python")
    if found:
        return found
    for cand in (
        Path.home() / ".nix-profile" / "bin" / "ho-python",
        Path("/run/current-system/sw/bin/ho-python"),
    ):
        if cand.is_file():
            return str(cand)
    return ""


def find_local_app() -> str:
    """Locate the local homeoffice-assistant checkout containing tui_modern."""
    candidates = [
        os.environ.get("HOMEOFFICE_LOCAL_APP") or "",
        str(Path.home() / "Projects" / "homeoffice-assistant"),
        str(Path(__file__).resolve().parent.parent),
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw).expanduser()
        if (p / "homeoffice" / "tui_modern" / "__main__.py").is_file():
            return str(p)
    return ""


def _web_auth_header(app_dir: str = "") -> str:
    """Basic auth for :4003 from env or the local app's config.json (never the Brain)."""
    user = os.environ.get("HOMEOFFICE_WEB_USER", "")
    passwd = os.environ.get("HOMEOFFICE_WEB_PASS", "")
    if not passwd and app_dir:
        try:
            cfg = json.loads((Path(app_dir) / "config.json").read_text(encoding="utf-8"))
            web = cfg.get("web") or {}
            user = user or str(web.get("user") or "")
            passwd = passwd or str(web.get("pass") or "")
        except (OSError, json.JSONDecodeError, TypeError):
            pass
    if not passwd:
        return ""
    return "Basic " + base64.b64encode(f"{user}:{passwd}".encode()).decode()


def api_reachable(url: str, timeout: float = 1.5, auth_header: str = "") -> tuple[bool, int]:
    """Health check against :4003. A 401 still means the server is up (auth required)."""
    headers = {"Authorization": auth_header} if auth_header else {}
    req = urllib.request.Request(f"{url.rstrip('/')}/health", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200)) == 200, int(getattr(resp, "status", 200))
    except urllib.error.HTTPError as exc:
        return exc.code in (200, 401, 403), int(exc.code)
    except (urllib.error.URLError, OSError, TimeoutError, ValueError):
        return False, 0


def launch_modern(ho_py: str, app_dir: str, api_url: str, extra_args: list[str]) -> int:
    env = dict(os.environ)
    env["HOMEOFFICE_API_URL"] = api_url
    prev_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{app_dir}:{prev_pp}" if prev_pp else app_dir
    return subprocess.call([ho_py, "-m", "homeoffice.tui_modern", *extra_args], env=env)


def _launch_tui(rest: list[str], *, force_modern: bool = False) -> int:
    use_classic = "--classic" in rest or (os.environ.get("HO_TUI") or "").strip().lower() == "classic"
    want_modern = force_modern or "--modern" in rest
    clean_rest = [a for a in rest if a not in ("--classic", "--modern")]
    if not use_classic:
        ho_py = find_ho_python()
        app_dir = find_local_app()
        api_url = os.environ.get("HOMEOFFICE_API_URL", DEFAULT_API_URL)
        reachable, status = False, 0
        if ho_py and app_dir:
            reachable, status = api_reachable(api_url, auth_header=_web_auth_header(app_dir))
            if reachable:
                if status == 401:
                    print(
                        "(Modern TUI: :4003 requires Basic auth — set web.user/web.pass in "
                        "config.json or HOMEOFFICE_WEB_USER/HOMEOFFICE_WEB_PASS; refusing to "
                        "downgrade to classic curses)",
                        file=sys.stderr,
                    )
                return launch_modern(ho_py, app_dir, api_url, clean_rest)
        if want_modern:
            print(
                "(Modern TUI unavailable — falling back to classic Pi curses)",
                file=sys.stderr,
            )
    return proxy(["tui", *clean_rest])


# ---------------------------------------------------------------------- main
def main(argv: list[str]) -> int:
    if not argv:
        if os.isatty(0) and os.isatty(1):
            return _launch_tui([])
        rc = _ssh([])
        if rc == 0:
            return 0
        print("(Pi unreachable — showing locally synced Brain briefing)", file=sys.stderr)
        if BRIEFING_FALLBACK.is_file():
            sys.stdout.write(BRIEFING_FALLBACK.read_text(encoding="utf-8", errors="replace"))
            return 0
        return rc

    if argv[0] in ("--classic", "--modern"):
        return _launch_tui(list(argv))

    if argv[0] == "view":
        rest = [a for a in argv[1:] if not a.startswith("-")]
        if rest and Path(rest[0]).expanduser().is_file():
            return local_view(rest[0])
        return _ssh(argv, force_tty=True)

    if argv[0] in ("tui", "ui", "desk"):
        return _launch_tui(list(argv[1:]), force_modern=(argv[0] == "desk"))

    rc = _ssh(argv)
    if rc == 0:
        return 0
    print("(Pi unreachable — showing locally synced Brain briefing)", file=sys.stderr)
    if BRIEFING_FALLBACK.is_file():
        sys.stdout.write(BRIEFING_FALLBACK.read_text(encoding="utf-8", errors="replace"))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
