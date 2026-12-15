"""Keyboard mapping tests for the embedded pi terminal (ho tui)."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

try:
    from homeoffice.tui_modern.terminal import TerminalView, _cockpit_action

    HAS_TERMINAL = True
except ImportError:
    HAS_TERMINAL = False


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


if __name__ == "__main__":
    unittest.main()
