"""Unit tests for the expanded :4003 JSON API in homeoffice/web.py."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from homeoffice import office_db as odb, web
from homeoffice.db import Database


class TestWebJsonApi(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.brain = self.root / "SHARED"
        (self.brain / "HOMEOFFICE" / "office").mkdir(parents=True)
        (self.brain / "PROJECTS").mkdir(parents=True)
        (self.brain / "NOTES" / "01-fleet").mkdir(parents=True)

        self.todo_path = self.brain / "HOMEOFFICE" / "office" / "TODO-2026-12-14.md"
        self.todo_path.write_text(
            "# TODO 2026-12-14\n\n"
            "- [ ] **[Aperto] [MUST] Enviar dossier Bologna** · ~20 min · 2026-12-20\n"
            "\n## Decisiones para Alex\n- Confirmar repertorio\n"
            "\n## Registro\n- 09:00 arranque\n",
            encoding="utf-8",
        )
        self.tasks_md = self.brain / "TASKS.md"
        self.tasks_md.write_text(
            "# TASKS\n\n## 2026-12-01 — pi (pi) — Infra\n"
            "- [ ] [HomeCloud] Revisar backup semanal\n",
            encoding="utf-8",
        )
        (self.brain / "PROJECTS" / "ManagementAgency-Anna-Todo.md").write_text(
            "- [ ] Enviar dosier a Potsdam\n", encoding="utf-8"
        )

        self.db_path = self.root / "homeoffice.db"
        self.office_db_path = self.root / "office.db"
        self.cfg = {
            "db_path": str(self.db_path),
            "output_dir": str(self.brain / "HOMEOFFICE"),
            "brain_shared_dir": str(self.brain),
            "office": {"db_path": str(self.office_db_path)},
            "ai_gateway": {"base_url": "http://127.0.0.1:9", "model": "test-model", "ui_triage_batch": 2},
            "profile": {
                "academic_urgent_keywords": ["afam023", "liuto"],
                "academic_watch_keywords": ["conservatorio"],
                "academic_exclude_keywords": ["chitarra", "direzione di coro"],
                "academic_puntual_keywords": ["tablatura", "intavolatura"],
                "agency_roster": ["Alex Example"],
            },
            "sources": {"rss_feeds": [{"name": "miz_nachrichten", "project": "none"}]},
            "web": {"host": "127.0.0.1", "port": 0},
        }

        with Database(self.db_path) as db:
            self.acad_id, _ = db.upsert_item({
                "desk": "academic",
                "source": "inpa",
                "external_id": "a1",
                "url": "https://example.org/afam-tablatura",
                "title": "Corso di tablatura e liuto per chitarra",
                "institution": "Conservatorio di Bologna",
                "rule_priority": "high",
                "raw_text": "tablatura liuto",
            })
            self.bteb_id, _ = db.upsert_item({
                "desk": "agency",
                "source": "rema",
                "external_id": "g1",
                "url": "https://example.org/bteb",
                "title": "Naturtrompete und Barocktrompeten Festival",
                "institution": "Potsdam",
                "rule_priority": "high",
                "raw_text": "barocktrompete",
            })
            self.miz_id, _ = db.upsert_item({
                "desk": "agency",
                "source": "miz_nachrichten",
                "external_id": "g2",
                "url": "https://example.org/miz",
                "title": "Kulturpolitik Meldung",
                "institution": "MIZ",
                "rule_priority": "low",
                "raw_text": "politik",
            })
            self.task_id = db.add_task(
                "Revisar contrato Bologna",
                project="Aperto",
                due_date="2026-12-20",
                notes="SHARED/TASKS.md",
            )

        self.server = web.create_server(self.cfg, host="127.0.0.1", port=0)
        port = self.server.server_address[1]
        self.base = f"http://127.0.0.1:{port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, path: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict | list]:
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        req = urllib.request.Request(f"{self.base}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return err.code, json.loads(err.read().decode("utf-8"))

    def test_today_get_toggle_and_note(self) -> None:
        code, data = self._req("/api/today")
        self.assertEqual(code, 200)
        assert isinstance(data, dict)
        self.assertEqual(data["open"], 1)
        self.assertEqual(data["items"][0]["project_key"], "aperto")

        code, tog = self._req("/api/today/toggle", "POST", {"row_id": 0})
        self.assertEqual(code, 200)
        self.assertTrue(tog["done"])

        code, note = self._req("/api/today/note", "POST", {"body": "Aprobado por correo", "author": "alex@mac"})
        self.assertEqual(code, 201)
        self.assertTrue(note["ok"])
        self.assertIn("Aprobado por correo (alex@mac)", self.todo_path.read_text(encoding="utf-8"))

    def test_items_enrichment_and_project_none(self) -> None:
        code, acad = self._req("/api/items?desk=academic")
        self.assertEqual(code, 200)
        assert isinstance(acad, list)
        self.assertEqual(len(acad), 1)
        self.assertTrue(acad[0]["puntual_hits"])

        code, wrapped = self._req("/api/items?desk=agency&wrapped=1")
        self.assertEqual(code, 200)
        assert isinstance(wrapped, dict)
        self.assertEqual(wrapped["offsplit_sector_count"], 1)
        by_id = {x["id"]: x for x in wrapped["items"]}
        self.assertEqual(by_id[self.bteb_id]["classified_project"], "bteb")
        self.assertEqual(by_id[self.miz_id]["classified_project"], "none")

        code, res = self._req(f"/api/items/{self.bteb_id}/project", "POST", {"project": "none"})
        self.assertEqual(code, 200)
        self.assertEqual(res["project"], "none")

        code, bad = self._req(f"/api/items/{self.bteb_id}/project", "POST", {"project": "invalid"})
        self.assertEqual(code, 400)
        self.assertFalse(bad["ok"])

    def test_tasks_lifecycle_and_notes(self) -> None:
        code, created = self._req(
            "/api/tasks",
            "POST",
            {"title": "Nueva tarea", "project": "BTEB", "due_date": "2026-12-22", "notes": "https://example.org/x"},
        )
        self.assertEqual(code, 201)
        tid = created["id"]

        code, nres = self._req(f"/api/tasks/{tid}/note", "POST", {"body": "Primera nota", "author": "alex@mac"})
        self.assertEqual(code, 201)
        self.assertTrue(nres["ok"])

        code, tasks_data = self._req("/api/tasks")
        self.assertEqual(code, 200)
        assert isinstance(tasks_data, dict)
        self.assertIn(str(tid), tasks_data["notes_map"])
        self.assertTrue(tasks_data.get("bteb_shared_todos"))
        t_row = next(t for t in tasks_data["open"] if t["id"] == tid)
        self.assertEqual(t_row["project_key"], "bteb")
        self.assertEqual(t_row["targets"][0]["value"], "https://example.org/x")

        code, wres = self._req(f"/api/tasks/{tid}/wait", "POST", {"waiting_on": "Anna", "until_date": "2099-01-01"})
        self.assertEqual(code, 200)
        code, tasks_data2 = self._req("/api/tasks")
        self.assertEqual(len(tasks_data2["parked_waiting"]), 1)

        code, rres = self._req(f"/api/tasks/{tid}/reopen", "POST", {})
        self.assertEqual(code, 200)
        code, dres = self._req(f"/api/tasks/{tid}/done", "POST", {})
        self.assertEqual(code, 200)

    def test_spine_migrate_and_firewall(self) -> None:
        code, mig = self._req("/api/spine/migrate", "POST", {})
        self.assertEqual(code, 200)
        self.assertTrue(mig["ok"])
        self.assertGreaterEqual(mig["tasks"], 1)

        code, spine_data = self._req("/api/spine?filter=task")
        self.assertEqual(code, 200)
        ent = spine_data["entities"][0]
        self.assertEqual(ent["project"], "aperto")

        # Firewall must block aperto -> bteb
        code, fw = self._req(
            "/api/spine/project",
            "POST",
            {"uid": ent["uid"], "current_project": "aperto", "target_project": "bteb"},
        )
        self.assertEqual(code, 200)
        self.assertFalse(fw["ok"])
        self.assertTrue(fw["firewall_blocked"])

        # Allowed move: aperto -> afam
        code, ok_mv = self._req(
            "/api/spine/project",
            "POST",
            {"uid": ent["uid"], "current_project": "aperto", "target_project": "afam"},
        )
        self.assertEqual(code, 200)
        self.assertTrue(ok_mv["ok"])
        self.assertFalse(ok_mv["firewall_blocked"])

    def test_brain_and_chat_and_docs_and_update(self) -> None:
        code, br = self._req("/api/brain")
        self.assertEqual(code, 200)
        self.assertEqual(br["open"], 1)
        line = br["items"][0]["line"]

        code, bnote = self._req("/api/brain/note", "POST", {"line": line, "body": "Verificado", "author": "alex@mac"})
        self.assertEqual(code, 201)
        self.assertTrue(bnote["ok"])

        code, bdone = self._req("/api/brain/done", "POST", {"line": line})
        self.assertEqual(code, 200)
        self.assertTrue(bdone["ok"])

        conn = odb.connect(str(self.office_db_path))
        try:
            conn.execute(
                "INSERT INTO chat_messages (ts, thread, role, text, model, seconds, ok) VALUES (?, 'office', 'user', 'hola', 'm', 0.1, 1)",
                ("2026-12-14T10:00:00Z",),
            )
            conn.commit()
        finally:
            conn.close()
        code, ch = self._req("/api/chat/history?thread=office")
        self.assertEqual(code, 200)
        self.assertEqual(len(ch["messages"]), 1)

        code, ov = self._req("/api/overview")
        self.assertEqual(code, 200)
        assert isinstance(ov, dict)
        self.assertIn("mail_status", ov)
        self.assertIn("yesterday_by_project", ov)
        self.assertIn("ragu", ov)
        self.assertIn("projects", ov)

        code, ms = self._req("/api/mail/status")
        self.assertEqual(code, 200)
        assert isinstance(ms, dict)
        self.assertIn("gmail", ms)
        self.assertIn("bteb", ms)

        with mock.patch("homeoffice.web.search_documents", return_value=(True, [{"title": "Contrato.pdf"}], "")):
            code, ds = self._req("/api/docs/search", "POST", {"query": "contrato"})
            self.assertEqual(code, 200)
            self.assertTrue(ds["ok"])
            self.assertEqual(ds["results"][0]["title"], "Contrato.pdf")

        with mock.patch("homeoffice.web.collect_academic_desk", return_value={"added": 1}), \
             mock.patch("homeoffice.web.collect_agency_desk", return_value={"added": 0}), \
             mock.patch("homeoffice.web.mailmod.import_latest", return_value={"new": 0}), \
             mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": False}), \
             mock.patch("homeoffice.web.generate_briefing", return_value={"briefing_path": "x"}):
            code, up = self._req("/api/update", "POST", {"refresh_mail": False})
            self.assertIn(code, (200, 202))
            for _ in range(30):
                _, st = self._req("/api/update/status")
                if not st["running"]:
                    break
                time.sleep(0.05)
            self.assertFalse(st["running"])
            self.assertEqual(st["added"], 1)


if __name__ == "__main__":
    unittest.main()
