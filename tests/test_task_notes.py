"""Anotaciones de tarea: comentar sin reescribir, con autor y fecha."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date
from pathlib import Path

from homeoffice.db import Database


class TaskNotesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("HOMEOFFICE_OFFICE_DB")
        os.environ["HOMEOFFICE_OFFICE_DB"] = os.path.join(self.tmp.name, "office.db")
        self.db = Database(os.path.join(self.tmp.name, "ho.db"))
        self.tid = self.db.add_task("Preparar dossier", "Aperto", "2027-01-10", "high", "")

    def tearDown(self) -> None:
        self.db.close()
        if self.old is None:
            os.environ.pop("HOMEOFFICE_OFFICE_DB", None)
        else:
            os.environ["HOMEOFFICE_OFFICE_DB"] = self.old
        self.tmp.cleanup()

    def test_note_is_appended_with_author_and_keeps_the_task(self) -> None:
        nid = self.db.add_task_note(self.tid, "hablado con Enrico", author="homeoffice@workstation")
        self.assertTrue(nid)
        notes = self.db.list_task_notes(self.tid)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["body"], "hablado con Enrico")
        self.assertEqual(notes[0]["author"], "homeoffice@workstation")
        self.assertTrue(notes[0]["created_at"])
        # la tarea sigue como estaba: ni título ni estado cambian
        task = next(t for t in self.db.list_tasks("open") if t["id"] == self.tid)
        self.assertEqual(task["title"], "Preparar dossier")
        self.assertEqual(task["status"], "open")

    def test_notes_stack_oldest_first_and_are_never_overwritten(self) -> None:
        self.db.add_task_note(self.tid, "primera", author="a")
        self.db.add_task_note(self.tid, "segunda", author="b")
        bodies = [n["body"] for n in self.db.list_task_notes(self.tid)]
        self.assertEqual(bodies, ["primera", "segunda"])

    def test_blank_note_is_refused(self) -> None:
        self.assertEqual(self.db.add_task_note(self.tid, "   \n "), 0)
        self.assertEqual(self.db.list_task_notes(self.tid), [])

    def test_map_and_recent_views(self) -> None:
        other = self.db.add_task("Otra", "BTEB", "", "normal", "")
        self.db.add_task_note(self.tid, "a1")
        self.db.add_task_note(self.tid, "a2")
        self.db.add_task_note(self.tid, "a3")
        self.db.add_task_note(other, "b1")
        mapped = self.db.task_notes_map([self.tid, other], limit=2)
        self.assertEqual([n["body"] for n in mapped[self.tid]], ["a2", "a3"])
        self.assertEqual([n["body"] for n in mapped[other]], ["b1"])
        recent = self.db.recent_task_notes(3)
        self.assertEqual([n["body"] for n in recent], ["b1", "a3", "a2"])
        self.assertEqual(recent[0]["task_title"], "Otra")

    def test_empty_map_does_not_query(self) -> None:
        self.assertEqual(self.db.task_notes_map([]), {})

    # --- propuesta semanal: tareas cuya última nota ya tiene >30 días ---------
    def test_stale_open_tasks_finds_only_old_annotations_still_open(self) -> None:
        old = self.db.add_task("Vieja abierta", "BTEB", "", "normal")
        self.db.add_task_note(old, "decidir en enero", author="a")
        fresh = self.db.add_task("Reciente", "Aperto", "", "normal")
        self.db.add_task_note(fresh, "esto es de ayer", author="a")
        closed = self.db.add_task("Cerrada con nota vieja", "AFAM", "", "normal")
        self.db.add_task_note(closed, "ya no", author="a")
        self.db.complete_task(closed)
        self.db.conn.executemany(
            "UPDATE task_notes SET created_at = ? WHERE task_id = ?",
            [("2026-10-01T09:00:00Z", old), ("2026-12-13T09:00:00Z", fresh),
             ("2026-09-01T09:00:00Z", closed)],
        )
        self.db.conn.commit()
        rows = self.db.stale_open_tasks(30, today=date(2026, 12, 14))
        ids = [r["id"] for r in rows]
        self.assertEqual(ids, [old])                 # la cerrada no se propone
        self.assertEqual(rows[0]["last_note_body"], "decidir en enero")
        self.assertTrue(rows[0]["last_note_at"].startswith("2026-10-01"))
        # con 60 días sigue entrando (es más vieja que el corte); la de ayer nunca
        self.assertEqual([r["id"] for r in self.db.stale_open_tasks(60, today=date(2026, 12, 14))], [old])


if __name__ == "__main__":
    unittest.main()
