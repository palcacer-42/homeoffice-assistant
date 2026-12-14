"""`ho pi-doc`: pasar el documento del visor a pi con el contexto en AGENTS.md."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from homeoffice import pidoc


class PiDocTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.doc = self.root / "TASKS.md"
        self.doc.write_text("# Tareas\n" + "\n".join(f"- [ ] item {i}" for i in range(60)), encoding="utf-8")
        self.old_state = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = str(self.root / "state")

    def tearDown(self) -> None:
        if self.old_state is None:
            os.environ.pop("XDG_STATE_HOME", None)
        else:
            os.environ["XDG_STATE_HOME"] = self.old_state
        self.tmp.cleanup()

    def test_context_carries_path_excerpt_and_guardrails(self) -> None:
        work = pidoc.write_context(self.doc)
        body = (work / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn(str(self.doc), body)
        self.assertIn("item 0", body)
        self.assertIn("espera mis instrucciones".lower(), body.lower())
        self.assertIn("[VERIFY]", body)
        self.assertIn("BTEB", body)
        self.assertIn("más en el fichero", body)      # recorte avisado, no silencioso
        self.assertEqual(body.count("item "), 39)     # tope de 40 líneas (la 1ª es el título)

    def test_context_dir_is_stable_per_document(self) -> None:
        self.assertEqual(pidoc.context_dir(self.doc), pidoc.context_dir(self.doc))
        other = self.root / "otro.md"
        other.write_text("x", encoding="utf-8")
        self.assertNotEqual(pidoc.context_dir(self.doc), pidoc.context_dir(other))

    def test_path_falls_back_to_HO_DOC_exported_by_the_viewer(self) -> None:
        with self._env({"HO_DOC": str(self.doc)}):
            self.assertEqual(pidoc.resolve_path(""), self.doc.resolve())
        with self._env({"HO_DOC": str(self.doc)}):
            self.assertEqual(pidoc.resolve_path(str(self.root / "otro.md")), self.root / "otro.md")
        with self._env({"HO_DOC": ""}):
            self.assertIsNone(pidoc.resolve_path(""))

    def test_dry_run_reports_without_launching_pi(self) -> None:
        rc = pidoc.cmd_pi_doc({"agent": {"pi_bin": "/nonexistent-pi"}}, str(self.doc), dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(pidoc.cmd_pi_doc({}, str(self.root / "no-existe.md"), dry_run=True), 1)
        self.assertEqual(pidoc.cmd_pi_doc({}, "", dry_run=True), 2)

    def test_unreadable_document_is_not_an_exception(self) -> None:
        self.assertIn("no se pudo leer", pidoc.read_excerpt(self.root / "missing.md"))

    class _env:
        def __init__(self, values: dict[str, str]) -> None:
            self.values = values

        def __enter__(self):
            self.old = {k: os.environ.get(k) for k in self.values}
            os.environ.update(self.values)
            return self

        def __exit__(self, *exc):
            for k, v in self.old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
