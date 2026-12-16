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
    from textual.widgets import TextArea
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
        (self.brain / "NOTES" / "01-fleet" / "ragu-night-2026-12-14.md").write_text(
            "# ragu-night — 2026-12-14\n\n- mirrored tree: `/tmp/ragu` (100 files)\n- documents in the index: **80** · page-1 proposals: **12**\n",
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
            self.bteb_task_id = db.add_task("Contactar Weimar BTEB", project="BTEB", due_date="2026-12-21")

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
                self.assertEqual(app.tab, "news")
                self.assertGreaterEqual(len(app.view_rows["news"]), 4)

                # Switch tabs via 0..9 and dock click
                await pilot.press("1")
                await pilot.pause(0.08)
                self.assertEqual(app.tab, "today")
                self.assertEqual(len(app.view_rows["today"]), 1)

                await pilot.press("4")
                await pilot.pause(0.1)
                self.assertEqual(app.tab, "bteb")
                self.assertEqual(app.ws_filt("bteb"), "projects")
                bteb_kinds = {r.get("_row_kind") for r in app.view_rows["bteb"]}
                self.assertIn("project", bteb_kinds)
                # Hard firewall: Aperto task must never appear in BTEB tab
                self.assertFalse(any(r.get("title") == "Preparar dosier" for r in app.view_rows["bteb"]))
                # Cycle to tasks, mail, shared and radar subtabs.
                await pilot.press("f")
                await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.ws_filt("bteb"), "tasks")
                self.assertIn("task", {r.get("_row_kind") for r in app.view_rows["bteb"]})
                await pilot.press("f")
                await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.ws_filt("bteb"), "shared")
                self.assertIn("shared", {r.get("_row_kind") for r in app.view_rows["bteb"]})
                await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.ws_filt("bteb"), "radar")
                self.assertIn("radar", {r.get("_row_kind") for r in app.view_rows["bteb"]})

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
                for tname in ("news", "today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain"):
                    btn = app.query_one(f"#rail-tab-{tname}")
                    self.assertGreater(btn.region.height, 0)
                    self.assertGreaterEqual(btn.region.y, rail.region.y)
                    self.assertLess(btn.region.y, rail.region.y + rail.region.height)
                # Rail count text must be visible on tasks row
                self.assertIn("2", str(app.query_one("#rail-tab-tasks").render()))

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

                # Select the radar row on BTEB by cycling to the radar subtab.
                for _ in range(5):
                    await pilot.press("f")
                await pilot.pause(0.1)
                self.assertEqual(app.ws_filt("bteb"), "radar")
                self.assertEqual(app.view_rows["bteb"][0]["_row_kind"], "radar")

                # Star + Undo on BTEB radar row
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
                # Note editor: multi-line TextArea + explicit destination line.
                self.assertEqual(type(app.screen.query_one("#nm-body")).__name__, "TextArea")
                dest_txt = str(app.screen.query_one("#nm-dest").render())
                self.assertIn("Tareas › T#", dest_txt)
                for ch in "Nota Pilot":
                    await pilot.press(ch)
                await pilot.click("#nm-save")
                await pilot.pause(0.2)
                notes_map = app.tasks_data.get("notes_map") or {}
                self.assertTrue(
                    any("Nota Pilot" in n["body"] for lst in notes_map.values() for n in lst)
                )

                # Task workflow: four explicit verbs stay visible on task rows.
                for bid, label in (
                    ("act-done", "Hecho"),
                    ("act-wait", "Pendiente"),
                    ("act-note", "Notas"),
                    ("act-pi", "Agente"),
                ):
                    chip = app.query_one(f"#{bid}")
                    self.assertFalse(chip.has_class("hidden-chip"), bid)
                    self.assertIn(label, str(chip.render()), bid)

                # Agent context carries the task's append-only notes.
                with_notes = app._row_with_task_notes(app.current_row())
                self.assertTrue(any("Nota Pilot" in n["body"] for n in with_notes.get("task_notes") or []))

                # Pendiente opens the compact modal (Micha / date).
                await pilot.press("w")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "WaitModal")
                self.assertIn("PENDIENTE", str(app.screen.query_one("#wait-win").border_title))
                await pilot.press("escape")
                await pilot.pause(0.1)

    async def test_contextual_rail_actions_follow_active_panel(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url)
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.08)

                # News panel: Abrir visible, task-only verbs hidden.
                self.assertIn("PANEL · NOTICIAS", str(app.query_one("#rail-ctx-hdr").render()))
                self.assertFalse(app.query_one("#rail-act-open").has_class("hidden-chip"))
                self.assertTrue(app.query_one("#rail-act-wait").has_class("hidden-chip"))
                self.assertTrue(app.query_one("#rail-act-sort").has_class("hidden-chip"))

                # Mail panel exposes its contextual verbs and labels them.
                await pilot.press("2")
                await pilot.pause(0.1)
                self.assertIn("Respondido", str(app.query_one("#rail-act-done").render()))
                self.assertFalse(app.query_one("#rail-act-star").has_class("hidden-chip"))
                self.assertFalse(app.query_one("#rail-act-sort").has_class("hidden-chip"))

                # Workspace switcher lists every tab by name and jumps with a digit or click.
                await pilot.press("g")
                await pilot.pause(0.08)
                self.assertEqual(type(app.screen).__name__, "WorkspacesModal")
                for tname in ("news", "today", "mail", "academic", "bteb", "aperto", "tasks", "spine", "dev", "brain"):
                    self.assertGreater(app.screen.query_one(f"#ws-{tname}").region.width, 0)
                await pilot.click("#ws-mail")
                await pilot.pause(0.1)
                self.assertEqual(app.tab, "mail")
                await pilot.press("6")
                await pilot.pause(0.1)
                self.assertEqual(app.tab, "tasks")

                # Tasks panel swaps to task verbs; clicking the rail item opens the modal.
                await pilot.press("6")
                await pilot.pause(0.1)
                self.assertFalse(app.query_one("#rail-act-wait").has_class("hidden-chip"))
                self.assertTrue(app.query_one("#rail-act-sort").has_class("hidden-chip"))
                await pilot.click("#rail-act-note")
                await pilot.pause(0.1)
                self.assertEqual(type(app.screen).__name__, "NoteModal")
                await pilot.press("escape")
                await pilot.pause(0.1)

    async def test_projects_section_read_unread_multiselect_and_file_viewer(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url, initial_tab="bteb")
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.08)
                self.assertEqual(app.tab, "bteb")
                self.assertEqual(app.ws_filt("bteb"), "projects")
                project_rows = [r for r in app.view_rows["bteb"] if r.get("_row_kind") == "project"]
                self.assertTrue(project_rows)
                card = project_rows[0]
                self.assertIn("status", card)
                self.assertTrue(any("Confirmar concierto Potsdam" in t["text"] for t in card.get("tasks") or []))
                # Detail shows the project Stand + its checklist.
                lines: list[str] = []
                app._append_project_detail(lines, card)
                detail = "\n".join(lines)
                self.assertIn("Stand", detail)
                self.assertIn("Confirmar concierto Potsdam", detail)

                # Space selects the current row; m toggles read/unread in batch.
                await pilot.press("space")
                await pilot.pause(0.08)
                key = app._entity_key(card)
                self.assertIn(key, app.selected_rows)
                self.assertEqual(app._active_selected_count(), 1)
                await pilot.press("m")
                await pilot.pause(0.2)
                self.assertEqual(app.reads_map.get(key), "unread")
                await pilot.press("m")
                await pilot.pause(0.2)
                self.assertEqual(app.reads_map.get(key), "read")

                # Enter opens the scrollable floating document viewer.
                await pilot.press("enter")
                await pilot.pause(0.2)
                self.assertEqual(type(app.screen).__name__, "FileViewerModal")
                await pilot.pause(0.15)
                self.assertIn("Confirmar concierto Potsdam", str(app.screen._raw))
                await pilot.press("escape")
                await pilot.pause(0.08)

            # Multi-select on the global tasks tab: select both, mark unread, complete both.
            app2 = HomeOfficeModernApp(api_url=self.api_url, initial_tab="tasks")
            async with app2.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app2._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.08)
                self.assertGreaterEqual(len(app2.view_rows["tasks"]), 2)
                await pilot.press("space")
                await pilot.press("j")
                await pilot.press("space")
                await pilot.pause(0.08)
                self.assertEqual(app2._active_selected_count(), 2)
                keys = [app2._entity_key(r) for r in app2.view_rows["tasks"][:2]]
                await pilot.press("m")
                await pilot.pause(0.2)
                for k in keys:
                    self.assertEqual(app2.reads_map.get(k), "unread")
                await pilot.press("x")
                await pilot.pause(0.2)
                self.assertEqual(len(app2.view_rows["tasks"]), 0)

    async def test_plan_pane_is_stable_per_row_and_feeds_pi(self) -> None:
        app = HomeOfficeModernApp(api_url=self.api_url, initial_tab="tasks")
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}):
            async with app.run_test(size=(120, 36)) as pilot:
                await asyncio.wait_for(app._ready_event.wait(), timeout=5.0)
                await pilot.pause(0.1)
                self.assertGreaterEqual(len(app.view_rows["tasks"]), 2)
                ta = app.query_one("#plan-input", TextArea)
                self.assertGreater(app.query_one("#win-plan").region.height, 0)
                key1 = app._entity_key(app.current_row())
                ta.text = "Plan uno: revisar el dossier y llamar a Bologna"
                await pilot.pause(0.05)
                await app.action_save_plan()
                await pilot.pause(0.1)
                plans = app.api.get_plans().get("plans") or {}
                self.assertIn("Plan uno", plans.get(key1, {}).get("body", ""))

                # Moving to another row loads its (empty) plan; coming back restores ours.
                await pilot.press("j")
                await pilot.pause(0.15)
                key2 = app._entity_key(app.current_row())
                self.assertNotEqual(key1, key2)
                self.assertEqual(ta.text, "")
                ta.text = "Plan dos: esperar respuesta"
                await pilot.pause(0.05)
                await app.action_save_plan()
                await pilot.pause(0.1)
                await pilot.press("k")
                await pilot.pause(0.15)
                self.assertIn("Plan uno", ta.text)

                # The plan travels in the context pi reads.
                row = app._row_with_task_notes(app.current_row())
                self.assertIn("Plan uno", row.get("work_plan", ""))
                from homeoffice.tui_modern.app import _agent_context_dir

                wd = _agent_context_dir(app.tab, row, app._selected_targets(), view=app._agent_view_context(row))
                ctx = (wd / "AGENTS.md").read_text(encoding="utf-8")
                self.assertIn("Plan uno", ctx)

                # Enviar a pi hands the plan to the pi terminal as its instruction.
                with mock.patch.object(app, "_start_agent_panel", new=mock.AsyncMock()) as started:
                    await app.action_send_plan_pi()
                    await pilot.pause(0.1)
                    started.assert_awaited_once()
                    args = started.await_args.args
                    self.assertIn("Plan uno", args[1])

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
                # One minimal workspace switcher instead of 10 numeric pills.
                sw = app.query_one("#workspace-switcher")
                self.assertGreater(sw.region.width, 0)
                self.assertLessEqual(sw.region.x + sw.region.width, topbar.region.width)
                self.assertIn("Noticias", str(sw.render()))
                await pilot.click("#workspace-switcher")
                await pilot.pause(0.08)
                self.assertEqual(type(app.screen).__name__, "WorkspacesModal")
                await pilot.press("6")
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
