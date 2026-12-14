"""Textual Pilot end-to-end tests for homeoffice.tui_modern against a live :4003 test server."""

from __future__ import annotations

import asyncio
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

try:
    import textual  # noqa: F401
    from homeoffice.tui_modern.app import HomeOfficeModernApp

    HAS_TEXTUAL = True
except ImportError:
    HAS_TEXTUAL = False

from homeoffice import office as officemod, office_db as odb, web
from homeoffice.db import Database


@unittest.skipUnless(HAS_TEXTUAL, "textual not installed")
class TestTuiModernPilot(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._old_no_state = os.environ.get("HOMEOFFICE_TUI_NO_STATE")
        os.environ["HOMEOFFICE_TUI_NO_STATE"] = "1"
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.brain = self.root / "SHARED"
        (self.brain / "HOMEOFFICE" / "office").mkdir(parents=True)
        (self.brain / "HOMEOFFICE" / "newsletter").mkdir(parents=True)
        (self.brain / "PROJECTS").mkdir(parents=True)
        (self.brain / "NOTES" / "01-fleet").mkdir(parents=True)

        (self.brain / "HOMEOFFICE" / "office" / "TODO-2026-12-14.md").write_text(
            "# TODO 2026-12-14\n\n"
            "- [ ] **[Aperto] [MUST] Revisar dossier Bologna** · ~15 min · 2026-12-20\n"
            "\n## Decisiones para Alex\n- Confirmar viaje en enero\n",
            encoding="utf-8",
        )
        (self.brain / "HOMEOFFICE" / "newsletter" / "2026-12-14.md").write_text(
            "# Boletín 2026-12-14\n\n- Todo en orden.\n",
            encoding="utf-8",
        )
        (self.brain / "TASKS.md").write_text(
            "# TASKS\n\n## 2026-12-01 — pi (pi) — HomeCloud\n- [ ] [HomeCloud] Revisar discos\n",
            encoding="utf-8",
        )
        (self.brain / "PROJECTS" / "ManagementAgency-Anna-Todo.md").write_text(
            "- [ ] Confirmar concierto Potsdam\n",
            encoding="utf-8",
        )

        self.db_path = self.root / "homeoffice.db"
        self.office_db_path = self.root / "office.db"
        self.cfg = {
            "db_path": str(self.db_path),
            "output_dir": str(self.brain / "HOMEOFFICE"),
            "brain_shared_dir": str(self.brain),
            "office": {"db_path": str(self.office_db_path)},
            "ai_gateway": {"base_url": "http://127.0.0.1:9", "model": "test-model"},
            "profile": {
                "academic_urgent_keywords": ["afam023", "liuto"],
                "academic_watch_keywords": ["conservatorio"],
                "academic_exclude_keywords": ["chitarra"],
                "academic_puntual_keywords": ["tablatura"],
                "agency_roster": ["Alex Example"],
            },
            "sources": {},
            "web": {"host": "127.0.0.1", "port": 0},
        }

        with Database(self.db_path) as db:
            self.bteb_id, _ = db.upsert_item({
                "desk": "agency",
                "source": "rema",
                "external_id": "b1",
                "url": "https://example.org/potsdam",
                "title": "Barocktrompeten Festival Potsdam",
                "institution": "Potsdam",
                "rule_priority": "high",
                "raw_text": "barocktrompete",
            })
            db.upsert_item({
                "desk": "academic",
                "source": "inpa",
                "external_id": "a1",
                "url": "https://example.org/afam023",
                "title": "AFAM023 Liuto Bologna",
                "institution": "Conservatorio Bologna",
                "rule_priority": "urgent",
                "raw_text": "liuto afam023",
            })
            db.upsert_item({
                "desk": "mail",
                "source": "gmail",
                "external_id": "m1",
                "url": "https://mail.google.com/mail/u/0/#all/m1",
                "title": "Contrato Bologna Festival",
                "institution": "Bologna Festival",
                "rule_priority": "urgent",
            })
            self.task_id = db.add_task("Preparar dosier", project="Aperto", due_date="2026-12-20")

        conn = odb.connect(str(self.office_db_path))
        try:
            officemod.migrate_projects(conn)
            officemod.migrate_tasks(conn, str(self.db_path))
            conn.commit()
        finally:
            conn.close()

        self.server = web.create_server(self.cfg, host="127.0.0.1", port=0)
        port = self.server.server_address[1]
        self.api_url = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()
        if self._old_no_state is None:
            os.environ.pop("HOMEOFFICE_TUI_NO_STATE", None)
        else:
            os.environ["HOMEOFFICE_TUI_NO_STATE"] = self._old_no_state

    async def test_navigation_zoom_quick_palette_and_modals(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url)
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.05)
                self.assertEqual(app.tab, "today")
                self.assertEqual(len(app.view_rows["today"]), 1)

                # Switch tabs via 1..9 and dock click
                await pilot.press("4")
                await pilot.pause(0.1)
                self.assertEqual(app.tab, "bteb")
                self.assertEqual(len(app.view_rows["bteb"]), 1)

                await pilot.click("#rail-tab-tasks")
                await pilot.pause(0.1)
                self.assertEqual(app.tab, "tasks")

                # Layout & fit checks at 120x36 (rail + list + detail, zero clipping)
                rail = app.query_one("#win-rail")
                w_list = app.query_one("#win-list")
                w_detail = app.query_one("#win-detail")
                strip = app.query_one("#action-strip")
                dock = app.query_one("#dock")
                tbl = app.query_one("#main-table")
                self.assertGreaterEqual(w_detail.region.width, 40)
                self.assertLessEqual(strip.virtual_size.width, strip.region.width)
                self.assertLessEqual(dock.virtual_size.width, dock.region.width)
                self.assertLessEqual(tbl.virtual_size.width, tbl.region.width)
                self.assertLessEqual(rail.virtual_size.width, rail.region.width)
                for tname in ("today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain"):
                    btn = app.query_one(f"#rail-tab-{tname}")
                    self.assertGreater(btn.region.height, 0)
                    self.assertGreaterEqual(btn.region.y, rail.region.y)
                    self.assertLess(btn.region.y, rail.region.y + rail.region.height)
                # Rail count text must be visible on tasks row
                self.assertIn("1", str(app.query_one("#rail-tab-tasks").render()))

                # Clicking an ActionChip triggers NoteModal on tasks
                await pilot.click("#act-note")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "NoteModal")
                await pilot.press("escape")
                await pilot.pause(0.1)

                # Window focus, zoom, and bottom quick drawer toggle (W)
                await pilot.press("z")
                await pilot.pause(0.05)
                self.assertTrue(app.zoomed)
                await pilot.press("z")
                self.assertFalse(app.zoomed)

                await pilot.press("W")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "QuickModal")
                await pilot.press("W")
                await pilot.pause(0.1)
                self.assertNotEqual(type(app.screen).__name__, "QuickModal")

                # Sidebar toggle (b)
                await pilot.press("b")
                await pilot.pause(0.05)
                self.assertFalse(app.rail_open)
                self.assertGreater(w_list.region.width, 45)
                await pilot.press("b")
                await pilot.pause(0.05)
                self.assertTrue(app.rail_open)

                # Search & clear
                await pilot.press("slash")
                await pilot.pause(0.05)
                for ch in "dosier":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause(0.1)
                self.assertEqual(app.query, "dosier")
                await pilot.press("ctrl+u")
                await pilot.pause(0.1)
                self.assertEqual(app.query, "")

                # Command palette opens and closes cleanly
                await pilot.press("ctrl+p")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "CommandPalette")
                await pilot.press("escape")
                await pilot.pause(0.1)

                # Modals: Boletín, Doctor, Chat
                await pilot.press("N")
                await pilot.pause(0.15)
                self.assertEqual(type(app.screen).__name__, "NewsletterModal")
                await pilot.press("escape")
                await pilot.pause(0.1)

                await pilot.press("D")
                await pilot.pause(0.15)
                self.assertEqual(type(app.screen).__name__, "DoctorModal")
                await pilot.press("escape")
                await pilot.pause(0.1)

                await pilot.press("C")
                await pilot.pause(0.15)
                self.assertEqual(type(app.screen).__name__, "ChatModal")
                await pilot.press("escape")
                await pilot.pause(0.1)

    async def test_mutations_star_undo_task_note_and_classify(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url, initial_tab="bteb")
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.05)
                self.assertEqual(app.tab, "bteb")

                # Star + Undo on BTEB
                await pilot.press("s")
                await pilot.pause(0.2)
                self.assertEqual(app.view_rows["bteb"][0]["user_state"], "starred")
                await pilot.press("U")
                await pilot.pause(0.2)
                self.assertEqual(app.view_rows["bteb"][0]["user_state"], "new")

                # Classify modal -> mark as 'both' via 'm'
                await pilot.press("c")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "ClassifyModal")
                await pilot.press("m")
                await pilot.pause(0.2)
                self.assertEqual(app.view_rows["bteb"][0]["classified_project"], "both")

                # Create task via 'n'
                await pilot.press("n")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "TaskFormModal")
                for ch in "Llamar a Bologna":
                    await pilot.press(ch)
                await pilot.click("#tf-save")
                await pilot.pause(0.2)
                self.assertEqual(app.tab, "tasks")
                self.assertTrue(any(t["title"] == "Llamar a Bologna" for t in app.view_rows["tasks"]))

                # Annotate task via 'a'
                await pilot.press("a")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "NoteModal")
                for ch in "Nota Pilot":
                    await pilot.press(ch)
                await pilot.click("#nm-save")
                await pilot.pause(0.2)
                notes_map = app.tasks_data.get("notes_map") or {}
                self.assertTrue(
                    any("Nota Pilot" in n["body"] for lst in notes_map.values() for n in lst)
                )

    async def test_responsive_narrow_and_stacked_layouts(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url)
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(96, 28)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.08)
                self.assertFalse(app.rail_open)
                compact = app.query_one("#compact-tabs")
                topbar = app.query_one("#topbar")
                self.assertTrue(compact.has_class("visible"))
                self.assertLessEqual(compact.region.x + compact.region.width, topbar.region.width)
                for tname in ("today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain"):
                    self.assertGreater(app.query_one(f"#compact-tab-{tname}").region.width, 0)

                await pilot.click("#compact-tab-tasks")
                await pilot.pause(0.08)
                self.assertEqual(app.tab, "tasks")

            app2 = HomeOfficeModernApp(api_url=self.api_url)
            async with app2.run_test(size=(72, 24)) as pilot:
                await asyncio.wait_for(app2._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.08)
                ws = app2.query_one("#workspace")
                self.assertTrue(ws.has_class("stacked"))
                self.assertGreater(
                    app2.query_one("#win-detail").region.y,
                    app2.query_one("#win-list").region.y,
                )


if __name__ == "__main__":
    unittest.main()
