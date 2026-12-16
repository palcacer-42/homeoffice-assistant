"""Keyboard mapping tests for the embedded pi terminal (ho tui)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

try:
    from homeoffice.tui_modern.terminal import TerminalView, _cockpit_action

    HAS_TERMINAL = True
except ImportError:
    HAS_TERMINAL = False
    TerminalView = None  # type: ignore[assignment,misc]
    _cockpit_action = None  # type: ignore[assignment]


@unittest.skipUnless(HAS_TERMINAL, "textual not installed")
class TestCockpitKeys(unittest.TestCase):
    def test_alt_chords_and_macos_option_composition(self) -> None:
        self.assertEqual(_cockpit_action("alt+z"), "action_toggle_zoom")
        # Option+Z on macOS composes the Greek capital omega in Rex/Terminal.app.
        self.assertEqual(_cockpit_action("Ω"), "action_toggle_zoom")
        self.assertEqual(_cockpit_action("Ω", "Ω"), "action_toggle_zoom")
        self.assertEqual(_cockpit_action("", "Ω"), "action_toggle_zoom")
        self.assertEqual(_cockpit_action("ˆ"), "action_toggle_pi")
        self.assertEqual(_cockpit_action("∑"), "action_toggle_quick")
        self.assertEqual(_cockpit_action("∫"), "action_toggle_rail")
        self.assertEqual(_cockpit_action("alt+shift+b"), "action_toggle_rail")
        # Alt+B must stay pi's word-backward, not toggle the sidebar.
        self.assertIsNone(_cockpit_action("alt+b"))
        self.assertEqual(_cockpit_action("π"), "action_work_with_pi_popup")
        self.assertEqual(_cockpit_action("¿"), "action_open_help")
        self.assertIsNone(_cockpit_action("a", "a"))

    def test_modified_navigation_keys_encode_for_xterm(self) -> None:
        view = object.__new__(TerminalView)
        view._cursor_keys_app = False

        def enc(key: str) -> bytes:
            return view._encode_key(SimpleNamespace(key=key, character=None))

        self.assertEqual(enc("pageup"), b"\x1b[5~")
        self.assertEqual(enc("pagedown"), b"\x1b[6~")
        self.assertEqual(enc("ctrl+shift+up"), b"\x1b[1;6A")
        self.assertEqual(enc("ctrl+shift+down"), b"\x1b[1;6B")
        self.assertEqual(enc("alt+up"), b"\x1b[1;3A")
        self.assertEqual(enc("alt+down"), b"\x1b[1;3B")
        self.assertEqual(enc("ctrl+pagedown"), b"\x1b[6;5~")
        self.assertEqual(enc("shift+enter"), b"\x1b[13;2u")
        self.assertEqual(enc("alt+enter"), b"\x1b[13;3u")
        self.assertEqual(enc("alt+backspace"), b"\x1b\x7f")


if HAS_TERMINAL:
    class _MouseView(TerminalView):
        """TerminalView with a fixed screen region for mouse encoding tests."""

        content_region = SimpleNamespace(x=10, y=5)
else:
    class _MouseView:  # placeholder so the module imports without Textual
        pass


def _mouse_view() -> TerminalView:
    view = object.__new__(_MouseView)
    view._screen = SimpleNamespace(columns=80, lines=24)
    view._mouse_modes = set()
    view._mouse_sgr = False
    view._mouse_urxvt = False
    view._focus_reporting = False
    view._mode_tail = ""
    return view


@unittest.skipUnless(HAS_TERMINAL, "textual not installed")
class TestTerminalMouse(unittest.TestCase):
    def _event(self, x: int = 15, y: int = 8, **kw):
        return SimpleNamespace(screen_x=x, screen_y=y, shift=False, meta=False, ctrl=False, **kw)

    def test_tracks_pi_mouse_and_focus_modes(self) -> None:
        view = _mouse_view()
        view._track_modes("\x1b[?1000h\x1b[?1002h\x1b[?1004h\x1b[?1006h")
        self.assertTrue(view._mouse_sgr)
        self.assertTrue(view._focus_reporting)
        self.assertEqual(view._mouse_modes, {1000, 1002})
        self.assertTrue(view._mouse_enabled())
        view._track_modes("\x1b[?1006l\x1b[?1004l\x1b[?1002l\x1b[?1000l")
        self.assertFalse(view._mouse_sgr)
        self.assertFalse(view._focus_reporting)
        self.assertFalse(view._mouse_enabled())

    def test_sgr_wheel_and_drag_encoding(self) -> None:
        view = _mouse_view()
        view._mouse_modes = {1000, 1002}
        view._mouse_sgr = True
        self.assertEqual(view._encode_mouse(self._event(), 64), b"\x1b[<64;6;4M")
        self.assertEqual(view._encode_mouse(self._event(), 65), b"\x1b[<65;6;4M")
        self.assertEqual(
            view._encode_mouse(self._event(), 0, pressed=True, motion=True),
            b"\x1b[<32;6;4M",
        )
        self.assertEqual(view._encode_mouse(self._event(), 0, pressed=False), b"\x1b[<0;6;4m")
        ev = self._event()
        ev.shift = True
        self.assertEqual(view._encode_mouse(ev, 64), b"\x1b[<68;6;4M")

    def test_legacy_x10_encoding(self) -> None:
        view = _mouse_view()
        view._mouse_modes = {1000}
        self.assertEqual(
            view._encode_mouse(self._event(), 64),
            b"\x1b[M" + bytes((96, 38, 36)),
        )


if __name__ == "__main__":
    unittest.main()
