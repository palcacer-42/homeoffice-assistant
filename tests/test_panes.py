"""Pane requests must be inert without a launcher and exact with one."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from homeoffice import panes
from homeoffice.tui import _write_agent_context, _write_office_context


class PanesTest(unittest.TestCase):
    def test_disabled_by_default(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HO_PANES", None)
            os.environ.pop("REX_BLOCK", None)  # fuera de Rex: sin multiplexor no hay panel
            self.assertFalse(panes.enabled())
            self.assertFalse(panes.request(["ho", "view", "/tmp/x.md"]))

    def test_direct_mode_inside_rex_block(self) -> None:
        """Sin launcher, dentro de un bloque Rex, el propio cockpit puede abrir el panel."""
        with mock.patch.dict(os.environ, {"REX_BLOCK": "block:abc"}, clear=False):
            os.environ.pop("HO_PANES", None)
            with mock.patch.object(panes, "REX", "/usr/bin/rex"):
                self.assertTrue(panes.enabled())
                started: list[str] = []
                fake = mock.Mock()
                fake.start.side_effect = lambda: started.append("started")
                with mock.patch.object(panes.threading, "Thread", return_value=fake) as th:
                    self.assertTrue(panes.request(["ho", "view", "/tmp/x.md"], label="x"))
                self.assertEqual(started, ["started"])  # nunca bloquea el curses
                self.assertEqual(th.call_args.kwargs.get("daemon"), True)

    def test_ho_panes_zero_disables_direct_mode(self) -> None:
        with mock.patch.dict(os.environ, {"REX_BLOCK": "block:abc", "HO_PANES": "0"}, clear=False):
            with mock.patch.object(panes, "REX", "/usr/bin/rex"):
                self.assertFalse(panes.enabled())

    def test_keep_open_leaves_a_shell_where_the_document_was(self) -> None:
        """Cerrar el visor no debe devolverte a casa: la shell abre en $PWD (el doc)."""
        cmd = panes._command(["ho", "view", "/tmp/x.md"], keep_open=True)
        self.assertEqual(cmd[:2], ["/bin/sh", "-lc"])
        self.assertIn("ho view /tmp/x.md", cmd[2])
        self.assertIn('"$PWD"', cmd[2])          # la shell cae donde acaba de estar el visor
        self.assertIn('exec "${SHELL:-/bin/sh}" -l', cmd[2])
        # sin keep_open, el argv va tal cual (nada de envoltorios)
        self.assertEqual(panes._command(["ho", "view", "/tmp/x.md"], keep_open=False),
                         ["ho", "view", "/tmp/x.md"])

    def test_rex_is_found_even_when_it_is_not_on_path(self) -> None:
        """El CLI de la app de macOS vive dentro del bundle: `which rex` no lo ve."""
        with mock.patch.object(panes, "REX", ""):
            with mock.patch.object(panes.shutil, "which", return_value=None):
                found = panes.rex()
        expected = next((p for p in panes.REX_CANDIDATES if Path(p).is_file()), "")
        self.assertEqual(found, expected)          # portable: cada máquina resuelve la suya
        self.assertTrue(panes.REX_CANDIDATES[0].startswith("/Applications/Rex.app"))

    def test_ho_rex_bin_wins(self) -> None:
        with mock.patch.object(panes, "REX", ""):
            with mock.patch.dict(os.environ, {"HO_REX_BIN": "/custom/rex"}, clear=False):
                self.assertEqual(panes.rex(), "/custom/rex")
        with mock.patch.object(panes, "REX", ""):
            os.environ.pop("HO_REX_BIN", None)
            panes.rex()

    def test_float_is_one_server_call_in_the_cockpit_window(self) -> None:
        """El bug de Alex: `-s <block>` no es un session id y abría el panel en otra sesión."""
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: float = 10.0) -> mock.Mock:
            calls.append(cmd)
            if cmd[1:3] == ["block", "inspect"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps(
                        {"session_id": "session:1", "block": {"window_id": "window:9"}}
                    ),
                    stderr="",
                )
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        body = panes.payload(["ho", "view", "/tmp/x.md"], label="x.md", mode="float")
        with mock.patch.object(panes, "REX", "/usr/bin/rex"):
            with mock.patch.object(panes, "rex_block", return_value="block:cockpit"):
                with mock.patch.object(panes, "_run", side_effect=fake_run):
                    self.assertTrue(panes.open_pane(body))
        self.assertEqual(len(calls), 2, calls)  # inspect + new_layer, nada más
        self.assertEqual(calls[1][:3], ["/usr/bin/rex", "api", "call"])
        self.assertEqual(calls[1][3], "session.new_layer")
        sent = json.loads(calls[1][4])
        self.assertEqual(sent["session_id"], "session:1")
        self.assertEqual(sent["window_id"], "window:9")
        self.assertFalse(sent["focus"])
        self.assertEqual(len(sent["bounds"]), 4)
        self.assertEqual(sent["layout"]["block"]["flavor"], "com.superlogical.terminal.shell")
        self.assertEqual(sent["layout"]["block"]["options"]["command"], ["ho", "view", "/tmp/x.md"])

    def test_emits_one_osc_and_roundtrips(self) -> None:
        written: list[bytes] = []
        fake = io.BytesIO()

        def capture(fd: int, data: bytes) -> int:
            written.append(data)
            return len(data)

        with mock.patch.dict(os.environ, {"HO_PANES": "1", "HO_REMOTE_HOST": "pi"}, clear=False):
            with mock.patch("homeoffice.panes.os.write", side_effect=capture):
                self.assertTrue(
                    panes.request(
                        ["ho", "view", "/tmp/x.md"],
                        cwd="/tmp",
                        label="x.md",
                        keep_open=True,
                    )
                )
                self.assertTrue(fake.getvalue() in (b"",))
        self.assertEqual(len(written), 1)
        blob = written[0]
        self.assertTrue(blob.startswith(panes.OSC_PREFIX.encode()))
        self.assertTrue(blob.endswith(panes.OSC_SUFFIX.encode()))
        body = blob[len(panes.OSC_PREFIX) : -len(panes.OSC_SUFFIX)].decode()
        req = panes.decode(body)
        self.assertEqual(req["argv"], ["ho", "view", "/tmp/x.md"])
        self.assertEqual(req["cwd"], "/tmp")
        self.assertTrue(req["remote"])
        self.assertTrue(req["keep_open"])
        self.assertFalse(req["focus"])
        self.assertEqual(req["mode"], "float")

    def test_mode_defaults_to_float_and_is_overridable(self) -> None:
        captured: list[bytes] = []
        env = {k: v for k, v in os.environ.items() if k != "HO_PANE_MODE"}
        env["HO_PANES"] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(panes.default_mode(), "float")
        env["HO_PANE_MODE"] = "split"
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(panes.default_mode(), "split")
            with mock.patch("homeoffice.panes.os.write", side_effect=lambda fd, d: captured.append(d) or len(d)):
                panes.request(["less", "/tmp/x"])
            req = panes.decode(captured[0][len(panes.OSC_PREFIX) : -len(panes.OSC_SUFFIX)].decode())
            self.assertEqual(req["mode"], "split")
        env.pop("HO_PANE_MODE")
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("homeoffice.panes.os.write", side_effect=lambda fd, d: captured.append(d) or len(d)):
                panes.request(["pi"], mode="window")
            req = panes.decode(captured[-1][len(panes.OSC_PREFIX) : -len(panes.OSC_SUFFIX)].decode())
            self.assertEqual(req["mode"], "window")
            # An unknown mode never leaks through as-is.
            with mock.patch("homeoffice.panes.os.write", side_effect=lambda fd, d: captured.append(d) or len(d)):
                panes.request(["pi"], mode="bogus")
            req = panes.decode(captured[-1][len(panes.OSC_PREFIX) : -len(panes.OSC_SUFFIX)].decode())
            self.assertEqual(req["mode"], "float")

    def test_remote_host_defaults_to_local(self) -> None:
        env = {k: v for k, v in os.environ.items() if k != "HO_REMOTE_HOST"}
        env["HO_PANES"] = "1"
        captured: list[bytes] = []
        with mock.patch.dict(os.environ, env, clear=True):
            with mock.patch("homeoffice.panes.os.write", side_effect=lambda fd, d: captured.append(d) or len(d)):
                panes.request(["less", "/tmp/x"])
            req = panes.decode(captured[0][len(panes.OSC_PREFIX) : -len(panes.OSC_SUFFIX)].decode())
            self.assertFalse(req["remote"])


class AgentContextTest(unittest.TestCase):
    """`p`/`C` must seed context on disk and stay idle (no argv prompt)."""

    def test_task_context_is_written_as_agents_md(self) -> None:
        cfg = {"brain_shared_dir": "/brain/SHARED"}
        task = {"id": 7, "title": "Pressemappe an Anna", "project": "BTEB",
                "due_date": "2026-12-12", "notes": "/brain/SHARED/INBOX/j.md"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
            work = _write_agent_context(cfg, "tasks", task, [("file", "/brain/SHARED/INBOX/j.md")])
            text = (work / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("T#7", text)
            self.assertIn("BTEB", text)
            self.assertIn("espera mis instrucciones", text)
            self.assertIn("Never send, publish, pay", text)

    def test_office_context_is_idle_and_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp}):
            work = _write_office_context()
            text = (work / "AGENTS.md").read_text(encoding="utf-8")
            self.assertIn("Espera mis instrucciones", text)
            self.assertIn("Solo lectura", text)


if __name__ == "__main__":
    unittest.main()
