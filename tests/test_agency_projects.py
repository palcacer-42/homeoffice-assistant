"""Unit tests for agency project cards and read/unread marks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from homeoffice import agency_projects as ap
from homeoffice.db import Database


class TestAgencyProjects(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.shared = Path(self.tmp.name) / "SHARED"
        (self.shared / "PROJECTS").mkdir(parents=True)
        (self.shared / "PROJECTS" / "ApertoArtists.md").write_text(
            "# Project: Aperto Artists\n\n**Status:** in development\n\n"
            "## Notas\n- Foco en Bolonia\n\n"
            "## Próximos pasos\n- [ ] Cerrar dossier\n- [x] Abrir carpeta\n\n"
            "## 2026-12-14 — palcacer (pi) — Avance\n- detalle\n",
            encoding="utf-8",
        )
        (self.shared / "PROJECTS" / "ManagementAgency.md").write_text(
            "# Project: BTEB\n\n**Status:** active\n\n- [ ] Enviar pressemappe\n",
            encoding="utf-8",
        )
        (self.shared / "PROJECTS" / "SonateInStileBolognese.md").write_text(
            "# Sonate\n\n**Status:** abierta\n\n- [ ] Fecha objetivo\n",
            encoding="utf-8",
        )
        # Folder README with same top-level doc must not duplicate the card.
        d = self.shared / "PROJECTS" / "SonateInStileBolognese"
        d.mkdir()
        (d / "README.md").write_text("# Sonate README\n\n- [ ] otra\n", encoding="utf-8")
        # Folder without top-level doc becomes its own card.
        d2 = self.shared / "PROJECTS" / "ApertoArtists-coREMA-Grants-2027"
        d2.mkdir()
        (d2 / "README.md").write_text(
            "# coREMA\n\n**Status:** borrador\n\n- [ ] Enviar a Johann\n", encoding="utf-8"
        )
        # General project stays visible as `other`, never force-fitted to an agency.
        (self.shared / "PROJECTS" / "HomeCloud.md").write_text(
            "# HomeCloud\n\n**Status:** activo\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_projects_scopes_tasks_status_notes(self) -> None:
        cards = ap.list_projects(self.shared)
        names = [c["name"] for c in cards]
        self.assertEqual(names.count("SonateInStileBolognese"), 1)
        by_name = {c["name"]: c for c in cards}
        aperto = by_name["ApertoArtists"]
        self.assertEqual(aperto["scope"], "aperto")
        self.assertEqual(aperto["status"], "in development")
        self.assertEqual(aperto["progress"], {"open": 1, "done": 1, "total": 2})
        self.assertIn("Foco en Bolonia", aperto["notes"])
        self.assertEqual(aperto["recent"][0]["date"], "2026-12-14")
        self.assertEqual(aperto["recent"][0]["headline"], "palcacer (pi) — Avance")
        self.assertEqual(by_name["ManagementAgency"]["scope"], "bteb")
        self.assertEqual(by_name["HomeCloud"]["scope"], "other")
        self.assertEqual(by_name["SonateInStileBolognese"]["scope"], "aperto")
        self.assertEqual(by_name["ApertoArtists-coREMA-Grants-2027"]["scope"], "aperto")
        # Filter by scope
        self.assertTrue(all(c["scope"] == "bteb" for c in ap.list_projects(self.shared, "bteb")))

    def test_recent_work_grouped_by_scope(self) -> None:
        overview = {
            "by_category": {
                "BTEB (Aislado)": [{"headline": "Enviado", "source": "PROJECTS/ManagementAgency.md", "when": "hoy"}],
                "Aperto Artists": [{"headline": "Dossier", "source": "PROJECTS/ApertoArtists.md", "when": "ayer"}],
                "HomeOffice / Dev": [{"headline": "TUI", "source": "x.md"}],
            }
        }
        recent = ap.recent_work_by_scope(overview, self.shared)
        self.assertEqual(recent["bteb"][0]["headline"], "Enviado")
        self.assertEqual(recent["aperto"][0]["when"], "ayer")
        self.assertEqual(recent["other"][0]["headline"], "TUI")


class TestReadMarks(unittest.TestCase):
    def test_read_unread_batch_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Database(Path(tmp) / "homeoffice.db") as db:
                self.assertEqual(db.read_marks_map(), {})
                self.assertTrue(db.set_read_marks(["task:1", "project:A.md"], "unread"))
                self.assertEqual(db.read_marks_map(), {"task:1": "unread", "project:A.md": "unread"})
                db.set_read_mark("task:1", "read")
                self.assertEqual(db.read_marks_map()["task:1"], "read")
                # '' clears the override
                db.set_read_mark("task:1", "")
                self.assertNotIn("task:1", db.read_marks_map())
                # invalid state does not raise; treated as clear
                db.set_read_mark("project:A.md", "bogus")
                self.assertNotIn("project:A.md", db.read_marks_map())

    def test_row_plans_roundtrip_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with Database(Path(tmp) / "homeoffice.db") as db:
                self.assertEqual(db.plans_map(), {})
                db.set_plan("task:7", "Llamar a Bologna y confirmar fecha\n- paso 2")
                db.set_plan("project:PROJECTS/ApertoArtists.md", "Revisar roster")
                plans = db.plans_map()
                self.assertIn("Bologna", plans["task:7"]["body"])
                self.assertEqual(plans["project:PROJECTS/ApertoArtists.md"]["body"], "Revisar roster")
                self.assertTrue(plans["task:7"]["updated_at"])
                db.set_plan("task:7", "   ")
                self.assertNotIn("task:7", db.plans_map())
                self.assertFalse(db.set_plan("", "x"))


if __name__ == "__main__":
    unittest.main()
