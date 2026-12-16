"""Task workflow: pending/waiting reactivation when a reply mail arrives."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path

from homeoffice import mail as mailmod
from homeoffice.db import Database


class TaskWorkflowTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.old = os.environ.get("HOMEOFFICE_OFFICE_DB")
        os.environ["HOMEOFFICE_OFFICE_DB"] = str(self.root / "office.db")
        self.db = Database(self.root / "ho.db")
        self.tid = self.db.add_task("Comprobar web de Micha", "Aperto", "2026-12-20", "normal", "")
        self.db.wait_task(self.tid, waiting_on="Micha", until_date="2026-12-22")

    def tearDown(self) -> None:
        self.db.close()
        if self.old is None:
            os.environ.pop("HOMEOFFICE_OFFICE_DB", None)
        else:
            os.environ["HOMEOFFICE_OFFICE_DB"] = self.old
        self.tmp.cleanup()

    def test_reply_reopens_waiting_task_with_note(self) -> None:
        res = self.db.reactivate_waiting_tasks_for_mail(
            sender="Micha Becker <micha@example.com>",
            subject="Re: web para la rutina",
            url="https://mail.google.com/mail/u/0/#all/m1",
            received_at="2026-12-15",
        )
        self.assertEqual([r["id"] for r in res], [self.tid])
        task = next(t for t in self.db.list_tasks("open") if t["id"] == self.tid)
        self.assertEqual(task["status"], "open")
        self.assertEqual(task["waiting_on"], "")
        notes = self.db.list_task_notes(self.tid)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["author"], "ho·mail")
        self.assertIn("Respuesta recibida de Micha", notes[0]["body"])
        self.assertIn("Re: web para la rutina", notes[0]["body"])
        self.assertIn("https://mail.google.com", notes[0]["body"])
        self.assertIn("2026-12-15", notes[0]["body"])

    def test_non_matching_or_outbound_does_not_reopen(self) -> None:
        db2 = self.db
        tid2 = db2.add_task("Esperar a Anna", "BTEB", "", "normal", "")
        db2.wait_task(tid2, waiting_on="Anna", until_date="")
        # Sender Micha matches only the Micha task, never Anna's.
        res = db2.reactivate_waiting_tasks_for_mail(
            sender="Micha <micha@example.com>",
            subject="web",
            url="https://mail.google.com/mail/u/0/#all/m2",
            received_at="2026-12-15",
        )
        self.assertEqual([r["id"] for r in res], [self.tid])
        still = next(t for t in db2.list_tasks("waiting") if t["id"] == tid2)
        self.assertEqual(still["status"], "waiting")
        self.assertEqual(still["waiting_on"], "Anna")

    def test_matching_is_whole_token_sender_only(self) -> None:
        tid_anna = self.db.add_task("Esperar a Anna", "BTEB", "", "normal", "")
        self.db.wait_task(tid_anna, waiting_on="Anna", until_date="")
        # 'Annabelle' must not match the token 'Anna'.
        res = self.db.reactivate_waiting_tasks_for_mail(
            sender="Annabelle <annabelle@example.com>",
            subject="Hola",
            url="https://mail.google.com/mail/u/0/#all/m3",
            received_at="2026-12-15",
        )
        self.assertEqual(res, [])
        # A random sender mentioning Anna in the subject must not match either.
        res = self.db.reactivate_waiting_tasks_for_mail(
            sender="Newsletter <news@example.com>",
            subject="Anna ha publicado algo",
            url="https://mail.google.com/mail/u/0/#all/m4",
            received_at="2026-12-15",
        )
        self.assertEqual(res, [])
        still = next(t for t in self.db.list_tasks("waiting") if t["id"] == tid_anna)
        self.assertEqual(still["waiting_on"], "Anna")

    def test_import_sidecar_reactivates_incoming_but_not_outbound(self) -> None:
        sidecar = self.root / "MAIL-2026-12-15.json"
        sidecar.write_text(
            json.dumps(
                {
                    "version": 1,
                    "generated": "2026-12-15",
                    "rows": [
                        {
                            "thread_id": "m1",
                            "bucket": "info",
                            "project": "Aperto",
                            "subject": "Re: web para la rutina",
                            "title": "Re: web para la rutina",
                            "sender_name": "Micha",
                            "sender_addr": "micha@example.com",
                            "to": "owner@example.com",
                            "date": "2026-12-15",
                            "deadline": "",
                            "event": "",
                            "unread": False,
                            "starred": False,
                            "outbound": False,
                            "score": 25,
                            "age_days": 0,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        res = mailmod.import_sidecar(sidecar, self.db)
        self.assertEqual([r["id"] for r in res["waiting_reactivated"]], [self.tid])
        task = next(t for t in self.db.list_tasks("open") if t["id"] == self.tid)
        self.assertEqual(task["status"], "open")
        self.assertIn("Re: web para la rutina", self.db.list_task_notes(self.tid)[0]["body"])

        # Outbound mail from the same person must never reactivate a waiting task.
        tid3 = self.db.add_task("Esperar respuesta de Micha 2", "Aperto", "", "normal", "")
        self.db.wait_task(tid3, waiting_on="Micha", until_date="")
        sidecar2 = self.root / "MAIL-2026-12-16.json"
        sidecar2.write_text(
            json.dumps(
                {
                    "version": 1,
                    "generated": "2026-12-16",
                    "rows": [
                        {
                            "thread_id": "m2",
                            "bucket": "info",
                            "project": "Aperto",
                            "subject": "Lo que te decía",
                            "title": "Lo que te decía",
                            "sender_name": "Micha",
                            "sender_addr": "micha@example.com",
                            "to": "owner@example.com",
                            "date": "2026-12-16",
                            "deadline": "",
                            "event": "",
                            "unread": False,
                            "starred": False,
                            "outbound": True,
                            "score": 10,
                            "age_days": 0,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        res2 = mailmod.import_sidecar(sidecar2, self.db)
        self.assertEqual(res2["waiting_reactivated"], [])
        still = next(t for t in self.db.list_tasks("waiting") if t["id"] == tid3)
        self.assertEqual(still["waiting_on"], "Micha")


if __name__ == "__main__":
    unittest.main()
