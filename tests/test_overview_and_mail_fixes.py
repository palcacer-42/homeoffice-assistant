"""Unit tests for mail identity/priority fixes, BTEB shared todos, ragu intel, and recent work analysis."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from homeoffice import mail as mailmod, overview as ovmod, today as todaymod
from homeoffice.db import Database
from homeoffice.desks.briefing import read_bteb_shared_todos
from homeoffice.newsletter import build_newsletter


class TestOverviewAndMailFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.brain = self.root / "SHARED"
        (self.brain / "HOMEOFFICE" / "office").mkdir(parents=True)
        (self.brain / "HOMEOFFICE" / "mail").mkdir(parents=True)
        (self.brain / "HOMEOFFICE" / "newsletter").mkdir(parents=True)
        (self.brain / "PROJECTS").mkdir(parents=True)
        (self.brain / "NOTES" / "01-fleet").mkdir(parents=True)
        (self.brain / "NOTES" / "05-guides").mkdir(parents=True)
        (self.brain / "INBOX").mkdir(parents=True)
        self.db_path = self.root / "homeoffice.db"
        self.cfg = {
            "db_path": str(self.db_path),
            "output_dir": str(self.brain / "HOMEOFFICE"),
            "brain_shared_dir": str(self.brain),
            "mail": {
                "self_emails": ["pedro@example.org", "management@bteb.example"],
                "extra_project_rules": {"BTEB": ["johann", "schütz"], "Aperto": ["mazzacorati"]},
            },
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_today_and_newsletter_match_decisiones_para_pedro(self) -> None:
        todo_path = self.brain / "HOMEOFFICE" / "office" / "TODO-2026-12-15.md"
        todo_path.write_text(
            "# TODO 2026-12-15\n\n"
            "- [ ] **[Aperto] Revisar Mazzacorati** · 2026-12-15\n\n"
            "## Decisiones para Pedro\n\n"
            "- **[Correo] Konzert Sonntag** — ¿qué afinación?\n"
            "- **[Aperto] REMArkable 2027** — ¿solicitud enviada?\n\n"
            "## Registro\n",
            encoding="utf-8",
        )
        parsed = todaymod.load(self.brain, "2026-12-15")
        self.assertEqual(len(parsed["decisions"]), 2)
        with Database(self.db_path) as db:
            res = build_newsletter(self.cfg, db, day=date(2026, 12, 15), write=False)
        self.assertEqual(res["decisions"], 2)
        self.assertIn("Konzert Sonntag", res["markdown"])

    def test_mail_config_identity_and_unread_priority_on_import(self) -> None:
        thread = {
            "thread_id": "t-out-1",
            "from": "Pedro <pedro@example.org>",
            "to": "other@example.net",
            "subject": "Re: Prueba",
            "snippet": "Hola",
            "labels": [],
            "list_unsub": False,
            "bulk": False,
            "date": datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        }
        cl = mailmod.classify(thread, date(2026, 12, 15), self.cfg)
        self.assertTrue(cl["outbound"])
        self.assertEqual(cl["bucket"], "waiting")

        sidecar = self.brain / "HOMEOFFICE" / "mail" / "MAIL-2026-12-15.json"
        sidecar.write_text(
            json.dumps({
                "version": 1,
                "generated": "2026-12-15",
                "generated_at": "2026-12-15T10:01:00Z",
                "stats": {"messages": 2, "threads": 1, "buckets": {"answer": 1}},
                "rows": [
                    {
                        "thread_id": "t-morning-1",
                        "bucket": "answer",
                        "project": "",
                        "subject": "Konzert Sonntag",
                        "title": "RESPONDER · Konzert Sonntag",
                        "sender_name": "Andreas Kessler",
                        "sender_addr": "kantor@example.de",
                        "to": "pedro@example.org",
                        "date": "2026-12-15",
                        "deadline": "",
                        "event": "",
                        "unread": True,
                        "starred": False,
                        "outbound": False,
                        "score": 21,
                        "age_days": 0,
                    }
                ],
            }),
            encoding="utf-8",
        )
        with Database(self.db_path) as db:
            res = mailmod.import_sidecar(sidecar, db)
            self.assertEqual(res["new"], 1)
            items = db.list_items(desk="mail")
            self.assertEqual(items[0]["rule_priority"], "high")
            self.assertIn("unread", items[0]["matched_keywords"])
            ms = mailmod.mail_status(self.cfg, db)
            self.assertTrue(ms["gmail"]["present"])
            self.assertEqual(ms["gmail"]["unread"], 1)

    def test_analyze_recent_work_ragu_and_bteb_shared(self) -> None:
        (self.brain / "PROJECTS" / "ManagementAgency.md").write_text(
            "# BTEB\n\n"
            "## 2026-12-14 — 192.168.1.3 (pi)\n"
            "- **Telegram live (14.12.):** grupo BTEB_Agency activo.\n"
            "- **Postfach IMAP:** 809 mails indexados.\n",
            encoding="utf-8",
        )
        (self.brain / "PROJECTS" / "ManagementAgency-Todo-Shared.md").write_text(
            "# Shared\n\n"
            "## Johann — 15 Punkte\n"
            "1. **J-01** Fotografen-Credits — KW 51\n"
            "## Agentur — 10 Punkte\n"
            "1. **A-02** Highlight schneiden — bis 20.12.\n"
            "## Gemeinsam — 3 Punkte\n"
            "1. **G-01** Tourneefenster — bis 15.12.\n",
            encoding="utf-8",
        )
        (self.brain / "NOTES" / "05-guides" / "bteb-website-audit.md").write_text(
            "# BTEB Website Audit\n\n**Date:** 2026-12-14\n\n- Static WebSite X5 Pro site on IONOS.\n",
            encoding="utf-8",
        )
        (self.brain / "NOTES" / "01-fleet" / "ragu-night-2026-12-15.md").write_text(
            "# ragu-night — 2026-12-15\n\n"
            "- mirrored tree: `/tmp/ragu` (1844 files)\n"
            "- documents in the index: **1476** · page-1 proposals: **141**\n",
            encoding="utf-8",
        )
        (self.brain / "NOTES" / "01-fleet" / "ragu-review-sheet-2026-12-15.md").write_text(
            "# ragu naming proposals — review sheet\n\n"
            "91 documents read. Nothing has been renamed or moved.\n\n"
            "| verdict | area | count |\n|---|---|---|\n"
            "| partial | Berlin | 31 |\n| yes | Berlin | 26 |\n| yes | Italia | 7 |\n\n"
            "## yes (33)\n| area | file | issuer | date | title | evidence | reason |\n|---|---|---|---|---|---|---|\n"
            "| Berlin | `SCHUFA.pdf` | **SCHUFA Holding AG** | 2021-01-22 | Datenschutz-Auskunft | `x` |  |\n",
            encoding="utf-8",
        )
        (self.brain / "NOTES" / "01-fleet" / "afam-punteggio-research-plan-2026-12-15.md").write_text(
            "# Plan\n\n- index: **1 476 documents / 5 949 pages**, `paths` 1 513\n",
            encoding="utf-8",
        )

        recent = ovmod.analyze_recent_work(self.brain, None, date(2026, 12, 15))
        self.assertIn("BTEB (Aislado)", recent["by_category"])
        bteb_entries = recent["by_category"]["BTEB (Aislado)"]
        # Bare signature headline must be replaced by real bullet topic
        self.assertFalse(any(e["headline"] == "192.168.1.3 (pi)" for e in bteb_entries))
        self.assertTrue(any("BTEB Website Audit" in e["headline"] for e in bteb_entries))

        ragu = ovmod.collect_ragu_intel(self.brain, self.cfg)
        self.assertEqual(ragu["docs_indexed"], 1476)
        self.assertEqual(ragu["pages_indexed"], 5949)
        self.assertEqual(ragu["proposals_total"], 141)
        self.assertEqual(ragu["verdicts"]["yes"], 33)
        self.assertEqual(ragu["verdicts"]["partial"], 31)
        self.assertTrue(ragu["sample_yes"])

        shared = read_bteb_shared_todos(str(self.brain))
        self.assertEqual(len(shared), 3)
        self.assertEqual(shared[0]["owner"], "Johann")
        self.assertEqual(shared[0]["id"], "J-01")

    def test_newsletter_shows_sent_recent_without_emails(self) -> None:
        day = date(2026, 12, 15)
        (self.brain / "HOMEOFFICE" / "mail" / "MAIL-2026-12-15.md").write_text(
            "# Resumen de Correo — 15.12.2026 (solo lectura)\n\n"
            "## Requiere respuesta (0)\n- — ninguno —\n\n"
            "## Respondidos recientemente — nuestro envío (1)\n"
            "- [Aperto] **INFO · Re: Konzert Sonntag** — Alex, 15.12.2026 · a kantor@example.org · hace 0 días\n\n"
            "## Para información (0)\n- — nada —\n",
            encoding="utf-8",
        )
        db = Database(self.db_path)
        try:
            res = build_newsletter(self.cfg, db, day=day, write=False)
            md = res["markdown"]
            self.assertIn("1 respondidos", md)
            self.assertIn("Respondidos recientemente (tú respondiste) (1)", md)
            self.assertIn("Re: Konzert Sonntag", md)
            self.assertNotIn("@", md)
        finally:
            db.close()

    def test_import_sidecar_reactivates_waiting_only_on_inbound(self) -> None:
        db = Database(self.db_path)
        try:
            tid_in = db.add_task("Esperar respuesta de Andreas Kessler", "personal", "", "normal")
            db.wait_task(tid_in, "Andreas Kessler", "2026-12-18")
            tid_out = db.add_task("Esperar respuesta de Mirjam Sohar", "Aperto", "", "normal")
            db.wait_task(tid_out, "Mirjam Sohar", "2026-12-18")

            sidecar = self.brain / "HOMEOFFICE" / "mail" / "MAIL-2026-12-15.json"
            sidecar.write_text(
                json.dumps({
                    "version": 1,
                    "generated": "2026-12-15",
                    "generated_at": "2026-12-15T12:00:00Z",
                    "rows": [
                        {
                            "thread_id": "tin1",
                            "bucket": "answer",
                            "project": "",
                            "subject": "Konzert Sonntag",
                            "sender_name": "Andreas Kessler",
                            "sender_addr": "kantor@example.org",
                            "date": "2026-12-15",
                            "unread": True,
                            "outbound": False,
                            "score": 60,
                        },
                        {
                            "thread_id": "tout1",
                            "bucket": "info",
                            "project": "Aperto",
                            "subject": "Re: Konzertanfrage",
                            "sender_name": "Alex",
                            "sender_addr": "owner@example.com",
                            "to": "Mirjam Sohar <m@example.org>",
                            "date": "2026-12-15",
                            "unread": False,
                            "outbound": True,
                            "score": 15,
                        },
                    ],
                }),
                encoding="utf-8",
            )
            res = mailmod.import_sidecar(sidecar, db)
            self.assertEqual(len(res["waiting_reactivated"]), 1)
            self.assertEqual(res["waiting_reactivated"][0]["id"], tid_in)
            row_in = db.conn.execute("SELECT status FROM office_tasks WHERE id=?", (tid_in,)).fetchone()
            row_out = db.conn.execute("SELECT status FROM office_tasks WHERE id=?", (tid_out,)).fetchone()
            self.assertEqual(row_in["status"], "open")
            self.assertEqual(row_out["status"], "waiting")
        finally:
            db.close()


if __name__ == "__main__":
    unittest.main()
