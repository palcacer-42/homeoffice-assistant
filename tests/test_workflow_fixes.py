"""Regression and workflow tests for 2026-12-14 TUI, backend, and agent fixes."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from homeoffice import ai, doctor, mail, office_db as odb, panes, today, view
from homeoffice.db import Database
from homeoffice.tui import build_work_prompt


class TestConfigAndAiRegressions(unittest.TestCase):
    def test_config_example_afam023_profile(self) -> None:
        cfg_path = Path(__file__).resolve().parent.parent / "config.example.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        urgent = cfg["profile"]["academic_urgent_keywords"]
        self.assertIn("coma/02", urgent)
        self.assertNotIn("codi/01", urgent)
        inpa_q = cfg["sources"]["inpa"]["queries"]
        self.assertIn("coma/02", inpa_q)
        self.assertNotIn("conservatorio", inpa_q)

    def test_cap_score_clamps_by_priority(self) -> None:
        self.assertEqual(ai.cap_score(95, "urgent"), 95)
        self.assertEqual(ai.cap_score(92, "high"), 75)
        self.assertEqual(ai.cap_score(80, "low"), 40)
        self.assertEqual(ai.cap_score(120, "normal"), 100)
        self.assertEqual(ai.cap_score(-5, "normal"), 0)

    def test_triage_preserves_none_project(self) -> None:
        fake_resp = {
            "choices": [{
                "message": {
                    "content": json.dumps({
                        "relevant": False,
                        "score": 88,
                        "category": "agency_news",
                        "deadline": None,
                        "matched_projects": [],
                        "project": "none",
                        "summary_short": "Noticia de sector.",
                        "next_action": "Ignorar",
                    })
                }
            }]
        }

        class _FakeResp:
            def __enter__(self) -> "_FakeResp":
                return self

            def __exit__(self, *args: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps(fake_resp).encode("utf-8")

        cfg = {
            "ai_gateway": {"base_url": "http://127.0.0.1:9", "model": "m"},
            "profile": {"agency_roster": []},
        }
        item = {"desk": "agency", "source": "miz", "title": "News", "url": "https://e.org", "rule_priority": "low"}
        with mock.patch("urllib.request.urlopen", return_value=_FakeResp()):
            res = ai.triage_item(cfg, item)
        self.assertEqual(res["project"], "none")
        self.assertEqual(res["score"], 40)


class TestOfficeDbAndMail(unittest.TestCase):
    def test_office_db_path_uses_sibling_of_cfg_db_path(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HOMEOFFICE_OFFICE_DB", None)
            cfg = {"db_path": "/tmp/custom-ho/homeoffice.db"}
            self.assertEqual(odb.db_path(cfg), "/tmp/custom-ho/office.db")

    def test_mail_project_rules_separate_bteb_and_aperto(self) -> None:
        def tag_for(subject: str, sender: str = "") -> str:
            text = f"{subject} {sender}"
            for name, pat in mail.PROJECT_RULES:
                if pat.search(text):
                    return name
            return ""

        self.assertEqual(tag_for("Re: Contratto da firmare", "Amministrazione Bologna Festival"), "Aperto")
        self.assertEqual(tag_for("Testo descrittivo", "Museo della Musica"), "Aperto")
        self.assertEqual(tag_for("REMA call 2027", "REMA"), "Aperto")
        self.assertEqual(tag_for("Re: Konzertprojekt Schütz Programm", "Anna Beispiel"), "BTEB")
        self.assertEqual(tag_for("Barocktrompeten Fest", "info@example.org"), "BTEB")


class TestTuiWorkflowAndViewer(unittest.TestCase):
    def test_build_work_prompt_handles_today_and_brain(self) -> None:
        cfg = {"brain_shared_dir": "/brain/SHARED"}
        today_item = {
            "id": 0,
            "title": "Enviar dossier",
            "project": "Aperto",
            "due": "2026-12-20",
            "must": True,
            "approval": True,
            "done": False,
            "who_waits": "~20 min",
        }
        p1 = build_work_prompt(cfg, "today", today_item, [("file", "/brain/SHARED/INBOX/x.md")])
        self.assertIn("Today item [Aperto]", p1)
        self.assertIn("2026-12-20", p1)

        brain_item = {
            "line": 42,
            "section": "2026-12-01 — pi",
            "section_age": 13,
            "project": "HomeCloud",
            "plain": "Revisar timer",
            "annotations": ["pendiente de prueba"],
        }
        p2 = build_work_prompt(cfg, "brain", brain_item, [("file", "/brain/SHARED/TASKS.md")])
        self.assertIn("line 42", p2)
        self.assertIn("Revisar timer", p2)

    def test_today_add_note_appends_under_registro(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "TODO-2026-12-14.md"
            p.write_text("# TODO 2026-12-14\n\n- [ ] Tarea 1\n\n## Registro\n- 09:00 viejo\n", encoding="utf-8")
            res = today.add_note(p, "decisión rápida", author="alex@mac")
            self.assertTrue(res["ok"])
            text = p.read_text(encoding="utf-8")
            self.assertIn("decisión rápida (alex@mac)", text)
            self.assertIn("- 09:00 viejo", text)

    def test_view_pager_cmd_supports_line_jump(self) -> None:
        with mock.patch("homeoffice.view.shutil.which", side_effect=lambda name: "/usr/bin/bat" if name == "bat" else None):
            cmd = view._pager_cmd(Path("/tmp/TASKS.md"), line=42)
            assert cmd is not None
            self.assertIn("--highlight-line", cmd)
            self.assertIn("42", cmd)
        with mock.patch("homeoffice.view.shutil.which", side_effect=lambda name: "/usr/bin/less" if name == "less" else None):
            cmd = view._pager_cmd(Path("/tmp/TASKS.md"), line=42)
            assert cmd is not None
            self.assertIn("+42g", cmd)

    def test_panes_slot_closes_previous_block(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], timeout: float = 10.0) -> mock.Mock:
            calls.append(cmd)
            if cmd[1:3] == ["block", "inspect"]:
                return mock.Mock(
                    returncode=0,
                    stdout=json.dumps({"session_id": "s1", "block": {"window_id": "w1"}}),
                    stderr="",
                )
            if cmd[1:4] == ["api", "call", "session.new_layer"]:
                n = sum(1 for c in calls if len(c) > 3 and c[3] == "session.new_layer")
                return mock.Mock(returncode=0, stdout=json.dumps({"block_id": f"blk:{n}"}), stderr="")
            return mock.Mock(returncode=0, stdout="{}", stderr="")

        body = panes.payload(["ho", "view", "/tmp/a.md"], label="a.md", mode="float", slot="viewer")
        with mock.patch.dict(panes._slot_blocks, {}, clear=True):
            with mock.patch.object(panes, "REX", "/usr/bin/rex"):
                with mock.patch.object(panes, "rex_block", return_value="block:cockpit"):
                    with mock.patch.object(panes, "_run", side_effect=fake_run):
                        self.assertTrue(panes.open_pane(body))
                        self.assertTrue(panes.open_pane(body))
        close_calls = [c for c in calls if c[1:3] == ["block", "close"]]
        self.assertEqual(close_calls, [["/usr/bin/rex", "block", "close", "blk:1"]])

    def test_doctor_warns_on_silent_no_summary_shifts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "out"
            office = out_dir / "office"
            office.mkdir(parents=True)
            lines = [f"2026-12-14T{10 + i:02d}:00:00+01:00 | shift | ok | (no SUMMARY block)" for i in range(5)]
            (office / "SHIFT-LOG.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            db = Database(Path(tmp) / "ho.db")
            try:
                cfg = {
                    "db_path": str(db.path),
                    "output_dir": str(out_dir),
                    "brain_shared_dir": tmp,
                    "sources": {},
                }
                with mock.patch("homeoffice.doctor.shutil.which", return_value=None):
                    rep = doctor.run_doctor(cfg, db)
                shift_chk = next(c for c in rep["checks"] if c["name"] == "office_shifts")
                self.assertEqual(shift_chk["status"], "warn")
                self.assertIn("5 no-summary", shift_chk["summary"])
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
