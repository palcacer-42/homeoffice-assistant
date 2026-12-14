"""`ho project`: propuesta → aprobación → marca, sin aplicar nada por sorpresa."""

from __future__ import annotations

import os
import tempfile
import unittest
from types import SimpleNamespace

from homeoffice import projects as P
from homeoffice.db import Database
from homeoffice.project_cmd import cmd_project


class TestProjectCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.old_env = os.environ.get("HOMEOFFICE_OFFICE_DB")
        os.environ["HOMEOFFICE_OFFICE_DB"] = os.path.join(self.tmp, "office.db")
        self.cfg = {
            "db_path": os.path.join(self.tmp, "ho.db"),
            "brain_shared_dir": self.tmp,
            "output_dir": self.tmp,
            "profile": {},
            "sources": {},
            "ai_gateway": {"base_url": "http://127.0.0.1:9"},
            "agent": {},
            "office": {"db_path": os.path.join(self.tmp, "office.db")},
        }
        db = Database(self.cfg["db_path"])
        self.item_id, _ = db.upsert_item({
            "desk": "agency", "source": "ema", "external_id": "v1",
            "url": "https://e.org/v1", "title": "Vocal Fellowship for young singers",
            "rule_priority": "high",
        })
        db.close()

    def tearDown(self) -> None:
        if self.old_env is None:
            os.environ.pop("HOMEOFFICE_OFFICE_DB", None)
        else:
            os.environ["HOMEOFFICE_OFFICE_DB"] = self.old_env

    def _run(self, **kwargs: object) -> int:
        base: dict[str, object] = {"project_cmd": "pending", "json": False}
        base.update(kwargs)
        return cmd_project(self.cfg, SimpleNamespace(**base))

    def _pending_uid(self) -> str:
        db = Database(self.cfg["db_path"])
        conn = db.conn
        try:
            import sqlite3

            oc = sqlite3.connect(self.cfg["office"]["db_path"])
            try:
                row = oc.execute(
                    "SELECT uid FROM proposals WHERE kind='classify' AND verdict='pending'"
                    " ORDER BY id DESC LIMIT 1"
                ).fetchone()
            finally:
                oc.close()
        finally:
            db.close()
        return str(row[0])

    def test_pending_lists_the_row(self) -> None:
        self.assertEqual(self._run(project_cmd="pending"), 0)

    def test_propose_approve_writes_the_mark(self) -> None:
        self.assertEqual(
            self._run(project_cmd="propose", item_id=self.item_id, project="aperto",
                      reason="roster vocal", by="pi"),
            0,
        )
        db = Database(self.cfg["db_path"])
        self.assertEqual(db.get_item(self.item_id)["item_project"], "")   # no aplicado
        db.close()
        uid = self._pending_uid()
        self.assertEqual(self._run(project_cmd="approve", ref=uid, reason="ok", reviewer="test"), 0)
        db = Database(self.cfg["db_path"])
        self.assertEqual(db.get_item(self.item_id)["item_project"], "aperto")
        db.close()

    def test_reject_keeps_it_unclassified(self) -> None:
        self._run(project_cmd="propose", item_id=self.item_id, project="bteb", reason="?", by="pi")
        uid = self._pending_uid()
        self.assertEqual(self._run(project_cmd="reject", ref=uid, reason="no"), 0)
        db = Database(self.cfg["db_path"])
        self.assertEqual(db.get_item(self.item_id)["item_project"], "")
        db.close()

    def test_set_and_auto(self) -> None:
        self.assertEqual(self._run(project_cmd="set", item_id=self.item_id, project="none"), 0)
        db = Database(self.cfg["db_path"])
        self.assertEqual(P.classify(self.cfg, db.get_item(self.item_id)), P.NONE_OF)
        db.close()
        self.assertEqual(self._run(project_cmd="set", item_id=self.item_id, project="auto"), 0)

    def test_invalid_project_refused(self) -> None:
        self.assertEqual(self._run(project_cmd="set", item_id=self.item_id, project="afam"), 2)


if __name__ == "__main__":
    unittest.main()
