"""Docked, real terminal widget for the ho TUI (pty + pyte).

Runs a command (normally an interactive `pi` session) inside a real
pseudo-terminal and renders its screen with Rich/Textual. This gives the
docked workspace panel a normal terminal view: the agent's own TUI, colours,
cursor, history, notifications — no custom input bar or status strip.

Vendored `pyte` + `wcwidth` live under `_vendor/` so the Nix `ho-python`
environment needs no extra packages.
"""

from __future__ import annotations

import asyncio
import codecs
import fcntl
import os
import pty
import re
import signal
import struct
import sys
import termios
import time
from pathlib import Path
from typing import Any

# Make the vendored pure-Python dependencies importable before pyte loads.
_VENDOR = Path(__file__).resolve().parent / "_vendor"
if _VENDOR.is_dir() and str(_VENDOR) not in sys.path:
    sys.path.insert(0, str(_VENDOR))

import pyte  # noqa: E402
from pyte.screens import Char  # noqa: E402

from rich.color import ColorParseError  # noqa: E402
from rich.style import Style  # noqa: E402
from rich.text import Text  # noqa: E402
from textual.app import ComposeResult  # noqa: E402
from textual.events import Key, Paste, Resize  # noqa: E402
from textual.widget import Widget  # noqa: E402
from textual.containers import Vertical  # noqa: E402

# Catppuccin Mocha palette for the ANSI base colours so the terminal blends
# with the rest of the cockpit while still looking like a real terminal.
_ANSI_COLORS = {
    "black": "#45475a",
    "red": "#f38ba8",
    "green": "#a6e3a1",
    "brown": "#f9e2af",
    "yellow": "#f9e2af",
    "blue": "#89b4fa",
    "magenta": "#cba6f7",
    "cyan": "#94e2d5",
    "white": "#bac2de",
    "brightblack": "#585b70",
    "brightred": "#f38ba8",
    "brightgreen": "#a6e3a1",
    "brightbrown": "#f9e2af",
    "brightyellow": "#f9e2af",
    "brightblue": "#89b4fa",
    "brightmagenta": "#cba6f7",
    "brightcyan": "#94e2d5",
    "brightwhite": "#f5f7ff",
}
_DEFAULT_FG = "#cdd6f4"
_DEFAULT_BG = "#181825"

# Cockpit shortcuts that stay active while the embedded terminal has focus.
_COCKPIT_ACTIONS = {
    "alt+z": "action_toggle_zoom",
    "alt+i": "action_toggle_pi",
    "alt+w": "action_toggle_quick",
    # Alt+B is pi's word-backward; sidebar uses Alt+Shift+B inside the terminal.
    "alt+shift+b": "action_toggle_rail",
    "alt+p": "action_work_with_pi_popup",
    "alt+question_mark": "action_open_help",
    "alt+shift+slash": "action_open_help",
}

# macOS Option composes characters by default (Option+Z -> Ω, Option+I -> ˆ,
# …). When Rex/Terminal.app sends the composed character instead of an Alt
# modifier, translate it back to the cockpit chord instead of typing the
# symbol into pi.
_MAC_OPTION_COMPOSED = {
    "Ω": "alt+z",
    "Ω": "alt+z",
    "ˆ": "alt+i",
    "\u0302": "alt+i",
    "∑": "alt+w",
    "∫": "alt+shift+b",
    "π": "alt+p",
    "¿": "alt+question_mark",
}


def _cockpit_action(key: str, character: str | None = None) -> str | None:
    """Resolve a Textual key (or macOS Option-composed character) to an action."""
    for candidate in (key, character):
        if not candidate:
            continue
        canonical = _MAC_OPTION_COMPOSED.get(candidate, candidate)
        action = _COCKPIT_ACTIONS.get(canonical)
        if action:
            return action
    return None


class _TerminalScreen(pyte.Screen):
    """pyte Screen tolerant of the extra `private` margin keyword."""

    def set_margins(self, *args: Any, **kwargs: Any) -> Any:
        kwargs.pop("private", None)
        return super().set_margins(*args, **kwargs)


class _Display:
    """Rich renderable holding one Text line per terminal row."""

    def __init__(self, lines: list[Text]) -> None:
        self.lines = lines

    def __rich_console__(self, _console: Any, _options: Any) -> Any:
        for line in self.lines:
            yield line


def _rich_color(raw: str, default: str) -> str:
    if not raw or raw == "default":
        return default
    if raw in _ANSI_COLORS:
        return _ANSI_COLORS[raw]
    if re.fullmatch(r"[0-9a-fA-F]{6}", raw):
        return f"#{raw}"
    return raw


def _cell_style(cell: Char) -> Style:
    fg = _rich_color(str(cell.fg), _DEFAULT_FG)
    bg = _rich_color(str(cell.bg), _DEFAULT_BG)
    attrs = {
        "color": fg,
        "bgcolor": bg,
        "bold": bool(cell.bold),
        "italic": bool(cell.italics),
        "underline": bool(cell.underscore),
        "strike": bool(cell.strikethrough),
        "reverse": bool(cell.reverse),
    }
    try:
        return Style(**attrs)
    except (ColorParseError, TypeError):
        return Style(color=_DEFAULT_FG, bgcolor=_DEFAULT_BG)


def _same_style(a: Char, b: Char) -> bool:
    return (
        a.fg == b.fg
        and a.bg == b.bg
        and a.bold == b.bold
        and a.italics == b.italics
        and a.underscore == b.underscore
        and a.strikethrough == b.strikethrough
        and a.reverse == b.reverse
        and a.blink == b.blink
    )


class TerminalView(Widget, can_focus=True):
    """A focusable widget that renders a pty-backed terminal screen."""

    DEFAULT_CSS = """
    TerminalView {
        height: 1fr;
        width: 1fr;
        background: #181825;
        color: #cdd6f4;
    }
    """

    _CTRL_KEYS = {
        "home": "\x1b[H",
        "end": "\x1b[F",
        "insert": "\x1b[2~",
        "delete": "\x1b[3~",
        "pageup": "\x1b[5~",
        "pagedown": "\x1b[6~",
        "shift+tab": "\x1b[Z",
        "f1": "\x1bOP",
        "f2": "\x1bOQ",
        "f3": "\x1bOR",
        "f4": "\x1bOS",
        "f5": "\x1b[15~",
        "f6": "\x1b[17~",
        "f7": "\x1b[18~",
        "f8": "\x1b[19~",
        "f9": "\x1b[20~",
        "f10": "\x1b[21~",
        "f11": "\x1b[23~",
        "f12": "\x1b[24~",
    }

    def __init__(self, *, id: str | None = None, classes: str | None = None) -> None:
        super().__init__(id=id, classes=classes)
        self._fd: int = -1
        self._pid: int = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._screen = _TerminalScreen(80, 24)
        self._stream = pyte.Stream(self._screen)
        self._display = _Display([Text()])
        self._dirty = False
        self._flush_scheduled = False
        self._cursor_keys_app = False
        self._last_esc = 0.0
        # Mouse/focus reporting state negotiated by the child app (DECSET).
        self._mouse_modes: set[int] = set()
        self._mouse_sgr = False
        self._mouse_urxvt = False
        self._focus_reporting = False
        self._mode_tail = ""
        self._drag_button = 0
        self._drag_active = False

    # ------------------------------------------------------------- lifecycle
    def start(self, argv: list[str], *, cwd: str | Path = "") -> None:
        """Stop any previous process and launch argv inside a fresh pty."""
        self.stop()
        cols = max(20, int(self.size.width or 100))
        rows = max(5, int(self.size.height or 30))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env.setdefault("COLORTERM", "truecolor")
        env.setdefault("LANG", "en_US.UTF-8")
        env.setdefault("LC_ALL", "en_US.UTF-8")
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                if cwd:
                    os.chdir(str(cwd))
                os.execvpe(argv[0], argv, env)
            except Exception as exc:  # pragma: no cover - child process
                os.write(2, f"terminal exec failed: {exc}\r\n".encode())
            os._exit(127)
        self._pid = pid
        self._fd = fd
        self._set_winsize(fd, rows, cols)
        self._screen = _TerminalScreen(cols, rows)
        self._stream = pyte.Stream(self._screen)
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._cursor_keys_app = False
        self._last_esc = 0.0
        self._mouse_modes = set()
        self._mouse_sgr = False
        self._mouse_urxvt = False
        self._focus_reporting = False
        self._mode_tail = ""
        self._drag_button = 0
        self._drag_active = False
        try:
            os.set_blocking(fd, False)
        except OSError:
            pass
        self._loop = asyncio.get_running_loop()
        self._loop.add_reader(fd, self._on_readable)
        self._rebuild_display()
        self.refresh()

    def stop(self) -> None:
        loop = self._loop
        fd = self._fd
        pid = self._pid
        self._fd = -1
        self._pid = 0
        if fd >= 0 and loop is not None:
            try:
                loop.remove_reader(fd)
            except Exception:
                pass
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if pid > 0:
            try:
                os.killpg(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            for _ in range(20):
                try:
                    done, _status = os.waitpid(pid, os.WNOHANG)
                except ChildProcessError:
                    break
                if done:
                    break
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
                break

    async def on_unmount(self) -> None:
        self.stop()

    # --------------------------------------------------------------- plumbing
    @staticmethod
    def _set_winsize(fd: int, rows: int, cols: int) -> None:
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        except OSError:
            pass

    def _on_readable(self) -> None:
        fd = self._fd
        if fd < 0:
            return
        chunks: list[bytes] = []
        while True:
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                data = b""
            if not data:
                self._on_eof()
                return
            chunks.append(data)
            if len(data) < 65536:
                break
        if not chunks:
            return
        text = self._decoder.decode(b"".join(chunks))
        if not text:
            return
        # Track DECCKM (application cursor keys) so arrow keys match what the app expects.
        if "\x1b[?1h" in text:
            self._cursor_keys_app = True
        if "\x1b[?1l" in text:
            self._cursor_keys_app = False
        self._track_modes(text)
        try:
            self._stream.feed(text)
        except Exception:
            pass
        self._schedule_flush()

    _MODE_RE = re.compile(r"\x1b\[\?([0-9;]+)([hl])")

    def _track_modes(self, text: str) -> None:
        """Track mouse/focus reporting modes the child enables (1000/1002/1003/1004/1006/1015)."""
        scan = self._mode_tail + text
        self._mode_tail = scan[-32:]
        for match in self._MODE_RE.finditer(scan):
            enable = match.group(2) == "h"
            for part in match.group(1).split(";"):
                if not part.isdigit():
                    continue
                mode = int(part)
                if mode in (1000, 1002, 1003):
                    if enable:
                        self._mouse_modes.add(mode)
                    else:
                        self._mouse_modes.discard(mode)
                elif mode == 1006:
                    self._mouse_sgr = enable
                elif mode == 1015:
                    self._mouse_urxvt = enable
                elif mode == 1004:
                    self._focus_reporting = enable

    def _on_eof(self) -> None:
        fd = self._fd
        if fd >= 0 and self._loop is not None:
            try:
                self._loop.remove_reader(fd)
            except Exception:
                pass
        self._dirty = True
        self._flush_scheduled = False
        self._rebuild_display()
        self.refresh()

    def _schedule_flush(self) -> None:
        self._dirty = True
        if self._flush_scheduled:
            return
        loop = self._loop or asyncio.get_event_loop()
        self._flush_scheduled = True
        loop.call_soon(self._flush)

    def _flush(self) -> None:
        self._flush_scheduled = False
        if not self._dirty:
            return
        self._dirty = False
        self._rebuild_display()
        self.refresh()

    def _write(self, data: bytes) -> None:
        fd = self._fd
        if fd < 0:
            return
        try:
            os.write(fd, data)
        except OSError:
            pass

    @property
    def running(self) -> bool:
        return self._fd >= 0 and self._pid > 0

    def send_line(self, text: str) -> bool:
        """Type one line into the running child and press Enter (no newlines)."""
        if not self.running:
            return False
        line = " ".join(str(text or "").splitlines()).strip()
        if not line:
            return False
        self._write(line.encode("utf-8", errors="replace") + b"\r")
        return True

    # ---------------------------------------------------------------- render
    def _rebuild_display(self) -> None:
        screen = self._screen
        lines: list[Text] = []
        cursor_visible = self.has_focus and not getattr(screen.cursor, "hidden", False)
        for y in range(screen.lines):
            line = screen.buffer[y]
            row = Text()
            style_start = 0
            start_style = _cell_style(line[0])
            for x in range(screen.columns):
                cell: Char = line[x]
                cstyle = _cell_style(cell)
                if x == 0:
                    start_style = cstyle
                row.append(cell.data)
                next_style = cstyle
                if x + 1 < screen.columns:
                    next_style = _cell_style(line[x + 1])
                if not _same_style(cell, line[min(x + 1, screen.columns - 1)]) or x == screen.columns - 1:
                    row.stylize(start_style, style_start, x + 1)
                    style_start = x + 1
                    start_style = next_style
                if cursor_visible and screen.cursor.x == x and screen.cursor.y == y:
                    row.stylize(Style(bgcolor=_DEFAULT_FG, color=_DEFAULT_BG), x, x + 1)
            lines.append(row)
        self._display = _Display(lines)

    def render(self) -> _Display:
        return self._display

    def on_focus(self) -> None:
        self._rebuild_display()
        self.refresh()
        if self._focus_reporting and self._fd >= 0:
            self._write(b"\x1b[I")

    def on_blur(self) -> None:
        self._rebuild_display()
        self.refresh()
        if self._focus_reporting and self._fd >= 0:
            self._write(b"\x1b[O")

    # --------------------------------------------------------------- mouse
    def _mouse_enabled(self) -> bool:
        return bool(self._mouse_modes & {1000, 1002, 1003})

    def _encode_mouse(
        self,
        event: Any,
        button: int,
        *,
        pressed: bool = True,
        motion: bool = False,
    ) -> bytes:
        """Encode a Textual mouse event as xterm mouse reporting (SGR/urxvt/X10).

        `button` is the terminal button code: 0 left, 1 middle, 2 right,
        3 none (motion), 64/65/66/67 wheel up/down/left/right.
        """
        mods = 0
        if getattr(event, "shift", False):
            mods |= 4
        if getattr(event, "meta", False):
            mods |= 8
        if getattr(event, "ctrl", False):
            mods |= 16
        try:
            region = self.content_region
            sx = getattr(event, "screen_x", None)
            sy = getattr(event, "screen_y", None)
            if sx is not None and sy is not None:
                x, y = int(sx) - int(region.x), int(sy) - int(region.y)
            else:
                offset = event.get_content_offset_capture(self)
                x, y = int(offset.x), int(offset.y)
        except Exception:
            x, y = int(getattr(event, "x", 0)), int(getattr(event, "y", 0))
        col = max(1, min(self._screen.columns, x + 1))
        row = max(1, min(self._screen.lines, y + 1))
        code = button + mods + (32 if motion else 0)
        if self._mouse_sgr:
            suffix = "M" if pressed else "m"
            return f"\x1b[<{code};{col};{row}{suffix}".encode()
        if self._mouse_urxvt:
            if not pressed:
                code = 3 + mods + (32 if motion else 0)
            return f"\x1b[{code + 32};{col};{row}M".encode()
        if not pressed:
            code = 3 + mods + (32 if motion else 0)
        return b"\x1b[M" + bytes((min(255, code + 32), min(255, col + 32), min(255, row + 32)))

    def _scroll(self, event: Any, button: int) -> None:
        if self._fd < 0 or not self._mouse_enabled():
            return
        event.stop()
        event.prevent_default()
        self._focus()
        self._write(self._encode_mouse(event, button, pressed=True))

    def _focus(self) -> None:
        try:
            self.focus()
        except Exception:
            pass

    async def on_mouse_scroll_up(self, event: Any) -> None:
        self._scroll(event, 64)

    async def on_mouse_scroll_down(self, event: Any) -> None:
        self._scroll(event, 65)

    async def on_mouse_scroll_left(self, event: Any) -> None:
        self._scroll(event, 66)

    async def on_mouse_scroll_right(self, event: Any) -> None:
        self._scroll(event, 67)

    async def on_mouse_down(self, event: Any) -> None:
        self._focus()
        if self._fd < 0 or not self._mouse_enabled():
            return
        button = int(getattr(event, "button", 0) or 0)
        if button not in (1, 2, 3):
            return
        event.stop()
        event.prevent_default()
        self._drag_button = button - 1
        self._drag_active = True
        try:
            self.capture_mouse()
        except Exception:
            pass
        self._write(self._encode_mouse(event, self._drag_button, pressed=True))

    async def on_mouse_up(self, event: Any) -> None:
        if self._fd < 0 or not self._mouse_enabled():
            return
        event.stop()
        event.prevent_default()
        button = self._drag_button if self._drag_active else 0
        if not self._drag_active:
            raw = int(getattr(event, "button", 0) or 0)
            if raw in (1, 2, 3):
                button = raw - 1
        self._drag_active = False
        try:
            self.release_mouse()
        except Exception:
            pass
        self._write(self._encode_mouse(event, button, pressed=False))

    async def on_mouse_move(self, event: Any) -> None:
        if self._fd < 0 or not self._mouse_enabled():
            return
        if not self._drag_active and 1003 not in self._mouse_modes:
            return
        event.stop()
        event.prevent_default()
        button = self._drag_button if self._drag_active else 3
        self._write(self._encode_mouse(event, button, pressed=True, motion=True))

    async def on_click(self, event: Any) -> None:
        if self._fd >= 0 and self._mouse_enabled():
            event.stop()
            event.prevent_default()

    async def on_resize(self, event: Resize) -> None:
        cols = max(20, int(event.size.width or self.size.width or 80))
        rows = max(5, int(event.size.height or self.size.height or 24))
        if self._fd >= 0:
            self._set_winsize(self._fd, rows, cols)
        if cols != self._screen.columns or rows != self._screen.lines:
            self._screen.resize(rows, cols)
            self._rebuild_display()
            self.refresh()

    # ------------------------------------------------------------- input
    async def on_key(self, event: Key) -> None:
        key = event.key
        # Esc Esc (two quick Escapes) leaves the terminal and focuses the list.
        if key == "escape":
            now = time.monotonic()
            if now - self._last_esc <= 0.6:
                self._last_esc = 0.0
                event.stop()
                self._last_esc = 0.0
                try:
                    self.app.action_focus_list()
                except Exception:
                    pass
                return
            self._last_esc = now
        else:
            self._last_esc = 0.0
        # Cockpit chords that work without leaving terminal focus.
        action = _cockpit_action(key, getattr(event, "character", None))
        if action:
            event.stop()
            fn = getattr(self.app, action, None)
            if callable(fn):
                try:
                    fn()
                except Exception:
                    pass
            return
        if self._fd < 0:
            return
        event.stop()
        data = self._encode_key(event)
        if data:
            self._write(data)

    async def on_paste(self, event: Paste) -> None:
        if self._fd < 0:
            return
        event.stop()
        self._write(event.text.encode("utf-8", errors="replace"))

    def _encode_key(self, event: Key) -> bytes:
        key = event.key
        # Modified navigation keys: xterm encodes modifiers as
        # CSI 1;<1+mask>A for arrows/home/end and CSI <n>;<1+mask>~ for
        # insert/delete/page keys (shift=1, alt=2, ctrl=4). Needed by pi's
        # ctrl+shift+up/down prompt jumps and alt+up/down line scrolling.
        # Mouse wheel/drag reporting is handled in on_mouse_* below.
        parts = key.split("+")
        base = parts[-1].lower()
        mods = 0
        if "shift" in parts[:-1]:
            mods |= 1
        if "alt" in parts[:-1] or "opt" in parts[:-1]:
            mods |= 2
        if "ctrl" in parts[:-1] or "control" in parts[:-1]:
            mods |= 4
        if mods:
            mod_code = 1 + mods
            arrow_letters = {
                "up": "A",
                "down": "B",
                "right": "C",
                "left": "D",
                "home": "H",
                "end": "F",
            }
            if base in arrow_letters:
                return f"\x1b[1;{mod_code}{arrow_letters[base]}".encode()
            tilde_codes = {"insert": 2, "delete": 3, "pageup": 5, "pagedown": 6}
            if base in tilde_codes:
                return f"\x1b[{tilde_codes[base]};{mod_code}~".encode()
            if base in ("enter", "return"):
                return f"\x1b[13;{mod_code}u".encode()
            if base == "backspace" and mods == 2:
                return b"\x1b\x7f"
        prefix = "\x1bO" if self._cursor_keys_app else "\x1b["
        arrows = {
            "up": f"{prefix}A",
            "down": f"{prefix}B",
            "right": f"{prefix}C",
            "left": f"{prefix}D",
            "home": f"{prefix}H" if self._cursor_keys_app else "\x1b[H",
            "end": f"{prefix}F" if self._cursor_keys_app else "\x1b[F",
        }
        if key in arrows:
            return arrows[key].encode()
        if key in self._CTRL_KEYS:
            return self._CTRL_KEYS[key].encode()
        if key == "enter":
            return b"\r"
        if key == "escape":
            return b"\x1b"
        if key == "tab":
            return b"\t"
        if key == "backspace":
            return b"\x7f"
        if key == "space":
            return b" "
        if key.startswith("ctrl+") and len(key) == 6:
            ch = key[-1].lower()
            if "a" <= ch <= "z":
                return bytes([ord(ch) - 96])
        if key.startswith("alt+") and len(key) > 4:
            rest = key[4:]
            if len(rest) == 1:
                return b"\x1b" + rest.encode("utf-8")
        char = event.character
        if char:
            return char.encode("utf-8", errors="replace")
        return b""


class PiTerminal(Vertical):
    """Docked pi panel: a clean, real terminal view of an interactive pi."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.border_title = "4 · PI"
        self.border_subtitle = "terminal · Alt+Z zoom · Esc Esc al cockpit"

    def compose(self) -> ComposeResult:
        yield TerminalView(id="pi-term")

    @property
    def running(self) -> bool:
        try:
            return bool(self.query_one("#pi-term", TerminalView).running)
        except Exception:
            return False

    def send_line(self, text: str) -> bool:
        try:
            return self.query_one("#pi-term", TerminalView).send_line(text)
        except Exception:
            return False

    async def start(
        self,
        *,
        work_dir: str | Path,
        instruction: str = "",
        label: str = "",
        detail: str = "",
        argv: list[str] | None = None,
    ) -> None:
        try:
            self.border_title = f"4 · PI · {label[:34]}" if label else "4 · PI"
            self.border_subtitle = "terminal · Alt+Z zoom · Esc Esc al cockpit"
        except Exception:
            pass
        term = self.query_one("#pi-term", TerminalView)
        if argv is None:
            import shutil

            pi_bin = shutil.which("pi") or "pi"
            argv = [pi_bin]
            if str(instruction or "").strip():
                # Real integration: hand pi the plan/instruction now so it starts
                # working instead of idling until the human re-types it.
                argv += ["--", str(instruction).strip()]
        term.start(argv, cwd=work_dir)

    async def stop(self) -> None:
        try:
            self.query_one("#pi-term", TerminalView).stop()
        except Exception:
            pass
