"""Unit tests for HomeOffice Assistant core (pure stdlib, offline)."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from homeoffice.ai import _extract_json_object
from homeoffice.config import load_config
from homeoffice.db import Database
from homeoffice.doctor import run_doctor
from homeoffice import mail, today
from homeoffice import office_db as odb
from homeoffice.desks.academic import classify_academic
from homeoffice.desks.agency import classify_agency
from homeoffice.desks.common import extract_links_from_html, normalize_date, parse_rss_or_atom
from homeoffice.tui import (
    TABS,
    HomeOfficeTUI,
    _deadline_key,
    _is_top_item,
    _matches_query,
    _resolve_path,
    _score_str,
    _sort_items,
    _sort_tasks,
    _task_targets,
    build_work_prompt,
)


class TestHomeOfficeCore(unittest.TestCase):
    def setUp(self) -> None:
        os.environ["HOMEOFFICE_TUI_NO_STATE"] = "1"  # never touch the real per-machine UI state
        self.cfg = load_config()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Database(Path(self.tmp.name) / "test.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()
        os.environ.pop("HOMEOFFICE_TUI_NO_STATE", None)

    def test_academic_classification(self) -> None:
        p1, hits1 = classify_academic(self.cfg, "Bando AFAM023 Liuto Conservatorio di Bologna")
        self.assertEqual(p1, "urgent")
        self.assertIn("afam023", [h.lower() for h in hits1])

        # CODI/02 (guitarra clásica) salió del perfil el 2026-12-13 a petición de Alex:
        # una cátedra de guitarra no es su plaza. Debe quedarse en "low", no en "high".
        p2, _ = classify_academic(self.cfg, "Bando Chitarra CODI/02 Conservatorio di Rovigo")
        self.assertEqual(p2, "low")

        p3, _ = classify_academic(self.cfg, "Bando AFAM006 Violino Conservatorio Cherubini")
        self.assertEqual(p3, "low")

    def test_agency_classification(self) -> None:
        p1, _ = classify_agency(self.cfg, "Open Call for Baroque Ensembles — Utrecht Early Music Festival 2027")
        self.assertEqual(p1, "urgent")

        p2, _ = classify_agency(self.cfg, "General press release about office hours")
        self.assertEqual(p2, "low")

    def test_dedup_and_ai_queue_ordering(self) -> None:
        id1, new1 = self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "abc",
                "url": "https://example.org/1",
                "title": "Bando Liuto",
                "rule_priority": "urgent",
            }
        )
        id2, new2 = self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "abc",
                "url": "https://example.org/1",
                "title": "Bando Liuto",
                "rule_priority": "urgent",
            }
        )
        self.assertTrue(new1)
        self.assertFalse(new2)
        self.assertEqual(id1, id2)

        # Low priority item should be skipped from AI queue
        self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "low1",
                "url": "https://example.org/low",
                "title": "Violino",
                "rule_priority": "low",
            }
        )
        pending = self.db.fetch_pending_ai(limit=10)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], id1)

    def test_json_extractor_handles_think_and_fences(self) -> None:
        raw = "<think>reasoning here</think>\n```json\n{\"relevant\": true, \"score\": 92}\n```"
        obj = _extract_json_object(raw)
        self.assertEqual(obj["score"], 92)

    def test_rss_and_links_parsers(self) -> None:
        rss = """<rss version="2.0"><channel><item>
        <title>Professor of Early Music</title>
        <link>https://example.edu/job/1</link>
        <pubDate>Fri, 11 Dec 2026 09:00:00 +0000</pubDate>
        <description>&lt;p&gt;Lute and Basso Continuo&lt;/p&gt;</description>
        </item></channel></rss>"""
        parsed = parse_rss_or_atom(rss)
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["published_at"], "2026-12-11")

        links = extract_links_from_html(
            "https://www.rema-eemn.net/news",
            '<a href="/news/insula-academy-2027/">Insula opens applications</a>',
            r"^/news/(?!\?)[a-z0-9-]+/?$",
        )
        self.assertEqual(len(links), 1)
        self.assertEqual(links[0]["url"], "https://www.rema-eemn.net/news/insula-academy-2027/")
        self.assertEqual(normalize_date("2026-12-20T22:59:00Z"), "2026-12-20")

    def test_tui_model_state_and_filtering(self) -> None:
        self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "a1",
                "url": "https://example.org/a1",
                "title": "Bando AFAM023 Liuto",
                "rule_priority": "urgent",
            }
        )
        self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "a2",
                "url": "https://example.org/a2",
                "title": "Bando Violino",
                "rule_priority": "low",
            }
        )
        app = HomeOfficeTUI(self.cfg, self.db)
        # Default 'top' filter shows only urgent/high or score>=60
        self.assertEqual(len(app.items_by_desk["academic"]), 1)
        self.assertTrue(_is_top_item(app.items_by_desk["academic"][0]))
        self.assertEqual(_score_str(app.items_by_desk["academic"][0]), "URG")
        # Switch to 'all' filter
        app.filter_idx = 1
        app.refresh_data()
        self.assertEqual(len(app.items_by_desk["academic"]), 2)

    def test_tui_search_sort_and_dismissed(self) -> None:
        soon = (date.today() + timedelta(days=1)).isoformat()
        later = (date.today() + timedelta(days=7)).isoformat()
        self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "s1",
                "url": "https://example.org/s1",
                "title": "Bando AFAM023 Liuto",
                "rule_priority": "urgent",
                "deadline_at": later,
            }
        )
        self.db.upsert_item(
            {
                "desk": "academic",
                "source": "inpa",
                "external_id": "s2",
                "url": "https://example.org/s2",
                "title": "Bando Chitarra Rovigo",
                "rule_priority": "high",
                "deadline_at": soon,
            }
        )
        app = HomeOfficeTUI(self.cfg, self.db)
        app.filter_idx = 1  # All Active
        app.query = "liuto"
        app.refresh_data()
        self.assertEqual([it["title"] for it in app.items_by_desk["academic"]], ["Bando AFAM023 Liuto"])

        app.query = ""
        app.sort_idx = 1  # deadline soonest
        app.refresh_data()
        days = [_deadline_key(it)[1] for it in app.items_by_desk["academic"]]
        self.assertEqual(days, sorted(days))
        self.assertEqual(app.items_by_desk["academic"][0]["title"], "Bando Chitarra Rovigo")

        # Dismiss hides the item; show_dismissed brings it back for review
        target = app.items_by_desk["academic"][0]
        app.db.set_user_state(target["id"], "dismissed")
        app.refresh_data()
        self.assertNotIn(target["id"], [it["id"] for it in app.items_by_desk["academic"]])
        app.show_dismissed = True
        app.refresh_data()
        self.assertIn(target["id"], [it["id"] for it in app.items_by_desk["academic"]])

    def test_tui_undo_state_and_task(self) -> None:
        self.db.upsert_item(
            {
                "desk": "agency",
                "source": "rema",
                "external_id": "u1",
                "url": "https://example.org/u1",
                "title": "Open Call Early Music",
                "rule_priority": "high",
            }
        )
        app = HomeOfficeTUI(self.cfg, self.db)
        app.switch_tab(TABS.index("aperto"))  # sin clasificar: sale en BTEB y Aperto
        item = app.current_item()
        self.assertIsNotNone(item)
        assert item is not None
        app.db.set_user_state(item["id"], "starred")
        app.undo_stack.append(("item", item["id"], "new"))
        app.refresh_data()
        app.undo_last()
        self.assertEqual(self.db.get_item(item["id"])["user_state"], "new")

        tid = self.db.add_task("Apply to Rovigo", project="AFAM", due_date="2026-12-20")
        self.assertTrue(self.db.complete_task(tid))
        app.undo_stack.append(("task", tid, "open"))
        app.undo_last()
        self.assertEqual([t["id"] for t in self.db.list_tasks(status="open")], [tid])

    def test_tui_helpers(self) -> None:
        items = [
            {"id": 1, "title": "a", "deadline_at": "", "ai_score": 10, "rule_priority": "low", "published_at": ""},
            {"id": 2, "title": "b", "deadline_at": "2026-12-15", "ai_score": 90, "rule_priority": "high", "published_at": "2026-12-01"},
            {"id": 3, "title": "c", "deadline_at": "2026-12-01", "ai_score": None, "rule_priority": "normal", "published_at": "2026-12-10"},
        ]
        # 'smart' preserves DB order, the other modes reorder deterministically
        self.assertEqual([it["id"] for it in _sort_items(items, "smart")], [1, 2, 3])
        # upcoming before expired (expired belongs at the bottom), undated last
        self.assertEqual([it["id"] for it in _sort_items(items, "deadline")], [2, 3, 1])
        self.assertEqual([it["id"] for it in _sort_items(items, "newest")], [3, 2, 1])
        self.assertEqual([it["id"] for it in _sort_items(items, "score")], [2, 1, 3])

        self.assertTrue(_matches_query({"title": "Bando LIUTO"}, "liuto"))
        self.assertFalse(_matches_query({"title": "Bando Violino"}, "liuto"))
        self.assertTrue(_matches_query({"title": "x"}, ""))

        tasks = [
            {"id": 1, "due_date": "", "priority": "normal"},
            {"id": 2, "due_date": "2026-12-20", "priority": "urgent"},
            {"id": 3, "due_date": "2026-12-14", "priority": "low"},
        ]
        self.assertEqual([t["id"] for t in _sort_tasks(tasks)], [3, 2, 1])


    def test_task_dedupe_key_is_idempotent(self) -> None:
        first = self.db.add_task("Presse an Anna", "BTEB", "2026-12-12", dedupe_key="bteb-pressemappe")
        again = self.db.add_task("Pressemappe senden (neu formuliert)", "BTEB", "2026-12-12", dedupe_key="BTEB-Pressemappe ")
        self.assertEqual(first, again)                      # same key → same row
        self.assertTrue(self.db.task_exists("bteb-pressemappe"))
        self.assertEqual(len(self.db.list_tasks(status="open")), 1)
        # a closed task must not block a new one with the same key
        self.db.complete_task(first)
        self.assertFalse(self.db.task_exists("bteb-pressemappe"))
        third = self.db.add_task("Presse an Anna", "BTEB", "2026-12-13", dedupe_key="bteb-pressemappe")
        self.assertNotEqual(first, third)

    def test_update_task_notes_roundtrip(self) -> None:
        tid = self.db.add_task("AFAM034 Dossier", "AFAM", "2026-12-21")
        self.assertTrue(self.db.update_task(tid, notes="SHARED/INBOX/handoff.md"))
        self.assertTrue(self.db.update_task(tid, priority="high", due_date="2026-12-19"))
        task = self.db.list_tasks()[0]
        self.assertEqual(task["notes"], "SHARED/INBOX/handoff.md")
        self.assertEqual(task["due_date"], "2026-12-19")
        self.assertFalse(self.db.update_task(tid, bogus="x"))  # unknown field, nothing to write
        self.assertTrue(self.db.update_task(tid, title="AFAM034 Dossier (final)"))

    def test_waiting_for_lifecycle_and_isolated_spine_mirror(self) -> None:
        tid = self.db.add_task(
            "Antwort von Anna zu Spandau",
            project="BTEB",
            due_date="2026-12-12",
            dedupe_key="bteb-anna-spandau",
        )
        # Sibling office.db inside self.tmp must receive write-through (never /srv/homeoffice)
        sibling_spine = Path(self.tmp.name) / "office.db"
        self.assertTrue(sibling_spine.is_file())

        # Park in Waiting-For until 2026-12-19
        self.assertTrue(self.db.wait_task(tid, waiting_on="Anna Beispiel", until_date="2026-12-19"))
        self.assertEqual(self.db.list_tasks(status="open"), [])
        waiting = self.db.list_waiting_tasks()
        self.assertEqual(len(waiting), 1)
        self.assertEqual(waiting[0]["waiting_on"], "Anna Beispiel")
        self.assertEqual(waiting[0]["due_date"], "2026-12-19")

        # Dedupe key still prevents morning shift from duplicating a parked waiting item
        self.assertTrue(self.db.task_exists("bteb-anna-spandau"))
        again = self.db.add_task("Anna Spandau nochmal", "BTEB", "2026-12-13", dedupe_key="bteb-anna-spandau")
        self.assertEqual(tid, again)

        # Follow-up filter only surfaces when follow-up date has arrived
        self.assertEqual(self.db.list_waiting_tasks(due_on_or_before="2026-12-12"), [])
        self.assertEqual(len(self.db.list_waiting_tasks(due_on_or_before="2026-12-19")), 1)

        # Spine mirrored status='waiting' and waiting_on in payload
        conn = odb.connect(str(sibling_spine))
        try:
            row = conn.execute("SELECT status, due_date, payload_json FROM entities WHERE uid = ?", (f"task:{tid}",)).fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], "waiting")
            self.assertEqual(row["due_date"], "2026-12-19")
            self.assertIn("Anna Beispiel", row["payload_json"])
        finally:
            conn.close()

        # Reopen moves it back to open and clears waiting_on
        self.assertTrue(self.db.reopen_task(tid))
        reopened = self.db.list_tasks(status="open")
        self.assertEqual(len(reopened), 1)
        self.assertEqual(reopened[0]["waiting_on"], "")

    def test_doctor_checks_integrity_parity_waiting_and_shifts(self) -> None:
        shared = Path(self.tmp.name) / "SHARED"
        (shared / "INBOX").mkdir(parents=True)
        out_dir = shared / "HOMEOFFICE"
        (out_dir / "office").mkdir(parents=True)
        cfg = dict(self.cfg)
        cfg["brain_shared_dir"] = str(shared)
        cfg["output_dir"] = str(out_dir)

        tid = self.db.add_task("Follow up festival", "Aperto", due_date="2020-01-01")
        self.db.wait_task(tid, waiting_on="Utrecht", until_date="2020-01-01")
        self.db.log_run("collect", "2026-12-12T12:00:00Z", "none", {"academic": {"added": 0}, "agency": {"added": 0}})

        # Overdue open handoff + fallback-heavy shift log
        (shared / "INBOX" / "2020-01-01-HomeOffice-stale.md").write_text(
            "---\nstatus: open\ndue: 2020-01-01\n---\n# Test\n", encoding="utf-8"
        )
        (out_dir / "office" / "SHIFT-LOG.md").write_text(
            "2026-12-12T07:40Z\tmorning\tok(fallback)\n"
            "2026-12-12T09:05Z\tshift\tok(fallback)\n"
            "2026-12-12T11:05Z\tshift\tok(fallback)\n",
            encoding="utf-8",
        )

        rep = run_doctor(cfg, self.db)
        self.assertTrue(rep["ok"])
        by_name = {c["name"]: c for c in rep["checks"]}
        self.assertEqual(by_name["sqlite_integrity"]["status"], "ok")
        self.assertEqual(by_name["spine_parity"]["status"], "ok")
        self.assertEqual(by_name["waiting_and_inbox"]["status"], "warn")
        self.assertEqual(by_name["office_shifts"]["status"], "warn")


class TestWorkTargets(unittest.TestCase):
    """The cockpit must turn a row into something you can act on (path/URL)."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.brain = Path(self.tmp.name) / "Antigravity_Brain"
        self.shared = self.brain / "SHARED"
        (self.shared / "INBOX").mkdir(parents=True)
        (self.shared / "HOMEOFFICE" / "office").mkdir(parents=True)
        self.cfg = {"brain_shared_dir": str(self.shared)}

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_resolve_path_never_doubles_shared(self) -> None:
        handoff = self.shared / "INBOX" / "2026-12-12-HomeOffice-anna.md"
        handoff.write_text("# Nachricht an Anna\n", encoding="utf-8")
        expected = handoff.resolve()
        # the classic bug: `SHARED/INBOX/x` from a cwd that already ends in SHARED
        self.assertEqual(_resolve_path(self.cfg, "SHARED/INBOX/" + handoff.name), expected)
        self.assertEqual(_resolve_path(self.cfg, "INBOX/" + handoff.name), expected)
        self.assertEqual(_resolve_path(self.cfg, "'" + str(handoff) + "'."), expected)
        self.assertIsNone(_resolve_path(self.cfg, "INBOX/does-not-exist.md"))

    def test_notes_targets_win_over_guessing(self) -> None:
        doc = self.shared / "INBOX" / "handoff.md"
        doc.write_text("x", encoding="utf-8")
        task = {
            "id": 1,
            "title": "Irgendein Task",
            "notes": f"SHARED/INBOX/handoff.md\nhttps://example.org/bando",
        }
        targets = _task_targets(self.cfg, task)
        self.assertEqual(targets[0], ("url", "https://example.org/bando"))
        self.assertIn(("file", str(doc.resolve())), targets)

    def test_task_resolves_inbox_handoff_by_keywords(self) -> None:
        handoff = self.shared / "INBOX" / "2026-12-12-HomeOffice-bteb-nachricht-anna.md"
        handoff.write_text(
            "# Nachricht an Anna Beispiel\n\nBetreff: Danke für Fotos.\n", encoding="utf-8"
        )
        task = {"id": 2, "title": "[HO] Nachricht an Anna Beispiel prüfen und versenden", "notes": ""}
        self.assertEqual(_task_targets(self.cfg, task), [("file", str(handoff.resolve()))])

    def test_task_resolves_briefing_url_by_band_code(self) -> None:
        briefing = self.shared / "HOMEOFFICE" / "BRIEFING.md"
        briefing.write_text(
            "# Briefing\n"
            "- **2026-12-21** — [BANDO AFAM034 MUSICA DA CAMERA VENEZIA](https://inpa.example/venezia) (`academic`)\n"
            "  - Roster: Corde, Pelli e Passioni\n"
            "- **2026-12-20** — [BANDO AFAM002 CHITARRA ROVIGO](https://inpa.example/rovigo) (`academic`)\n",
            encoding="utf-8",
        )
        task = {"id": 3, "title": "Dossier für AFAM034 Venedig vorbereiten", "notes": ""}
        self.assertEqual(_task_targets(self.cfg, task), [("url", "https://inpa.example/venezia")])
        rovig = {"id": 4, "title": "Dossier für AFAM002 (Gitarre) – Rovigo", "notes": ""}
        self.assertEqual(_task_targets(self.cfg, rovig), [("url", "https://inpa.example/rovigo")])

    def test_no_target_is_empty_not_a_crash(self) -> None:
        self.assertEqual(_task_targets(self.cfg, {"id": 5, "title": "Kaffee", "notes": ""}), [])
        self.assertEqual(_task_targets({"brain_shared_dir": ""}, {"id": 6, "title": "Kaffee", "notes": ""}), [])

    def test_work_prompt_carries_task_target_and_guardrails(self) -> None:
        task = {
            "id": 14,
            "title": "[HO] Nachricht an Anna Beispiel prüfen und versenden",
            "project": "BTEB",
            "due_date": "2026-12-12",
            "notes": "Freigabe fehlt",
        }
        targets = [("file", "/brain/SHARED/INBOX/handoff.md")]
        prompt = build_work_prompt(self.cfg, "tasks", task, targets)
        self.assertIn("T#14", prompt)
        self.assertIn("BTEB", prompt)
        self.assertIn("2026-12-12", prompt)
        self.assertIn("Freigabe fehlt", prompt)
        self.assertIn("/brain/SHARED/INBOX/handoff.md", prompt)
        self.assertIn("Never send, publish, pay", prompt)
        self.assertIn(str(self.shared), prompt)
        # no target → explicit, never a silent empty section
        self.assertIn("no target attached", build_work_prompt(self.cfg, "tasks", task, []))

class TestTodayPage(unittest.TestCase):
    """The cockpit's TODAY tab is a parser + one-character writer, never a reformatter."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / "SHARED" / "HOMEOFFICE" / "office"
        self.dir.mkdir(parents=True)
        self.path = self.dir / "TODO-2026-12-12.md"
        self.path.write_text(
            "# TODO 2026-12-12\n\n"
            "- [ ] **[BTEB] Pressefotos festlegen** (90/100) — 15.12. (3d) · APPROVAL · `INBOX/handoff.md`\n"
            "- [ ] **[AFAM] AFAM002 Rovigo prüfen** — 20.12. (8d) · APPROVAL · `concorso_id=abc…`\n"
            "- [x] **[Aperto] Insula Camerata Antrag** — 31.12. (19d) · APPROVAL\n"
            "- [ ] **[HomeCloud] [QUICK WIN] HDD-Temps prüfen** — heute · ~10 min · APPROVAL NEEDED: no\n"
            "\n## Wartend\n\n- ⏳ **[BTEB] Museo Termine** — wartet auf Museo · Follow-up 2026-12-20\n"
            "\n## Entscheidungen für Alex\n\n1. Anna-Nachricht heute raus — ja/nein?\n"
            "\n## Verlauf\n- 09:35 — Morning-Shift erzeugt.\n",
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse(self) -> None:
        page = today.load(self.dir.parents[1])
        self.assertEqual(page["day"], "2026-12-12")
        self.assertEqual(len(page["items"]), 4)
        self.assertEqual(page["open"], 3)
        first = page["items"][0]
        self.assertEqual(first["project"], "BTEB")
        self.assertEqual(first["due"], "2026-12-15")
        self.assertEqual(first["score"], 90)
        self.assertTrue(first["approval"])
        self.assertEqual(first["source"], "INBOX/handoff.md")
        self.assertTrue(page["items"][2]["done"])
        quick = page["items"][3]
        self.assertTrue(quick["quick"])
        self.assertEqual(quick["minutes"], 10)
        self.assertFalse(quick["approval"])
        self.assertEqual(len(page["decisions"]), 1)
        self.assertEqual(len(page["waiting"]), 1)

    def test_ordering_puts_must_and_due_first(self) -> None:
        page = today.load(self.dir.parents[1])
        ordered = today.ordered(page["items"])
        self.assertTrue(ordered[-1]["done"], "done rows sink to the bottom")
        dues = [it["due"] for it in ordered if not it["done"] and it["due"]]
        self.assertEqual(dues, sorted(dues))

    def test_toggle_is_minimal_and_logs(self) -> None:
        before = self.path.read_text(encoding="utf-8")
        res = today.toggle(self.path, 1)
        self.assertTrue(res["ok"])
        self.assertTrue(res["done"])
        after = self.path.read_text(encoding="utf-8")
        # exactly one checkbox char flipped, one line appended to Verlauf
        self.assertEqual(len(after.splitlines()), len(before.splitlines()) + 1)
        added = [l for l in after.splitlines() if l not in before.splitlines()]
        self.assertEqual(len(added), 2, added)
        self.assertEqual(added[0], "- [x] **[AFAM] AFAM002 Rovigo prüfen** — 20.12. (8d) · APPROVAL · `concorso_id=abc…`")
        self.assertRegex(added[1], r"^- \d\d:\d\d ✓ \[AFAM\] AFAM002 Rovigo prüfen .*\(ho tui\)$")
        # nothing else moved: only the checkbox line changed and one line was inserted
        old_line = "- [ ] **[AFAM] AFAM002 Rovigo prüfen** — 20.12. (8d) · APPROVAL · `concorso_id=abc…`"
        self.assertEqual([l for l in after.splitlines() if l not in added],
                         [l for l in before.splitlines() if l != old_line])

        # toggle back
        res2 = today.toggle(self.path, 1)
        self.assertFalse(res2["done"])
        self.assertIn("- [ ] **[AFAM] AFAM002 Rovigo prüfen**", self.path.read_text(encoding="utf-8"))

    def test_toggle_missing_row_fails_loudly(self) -> None:
        res = today.toggle(self.path, 99)
        self.assertFalse(res["ok"])
        self.assertIn("not found", res["error"])


class TestMailTriage(unittest.TestCase):
    """Classification decides what may enter the cockpit; noise must never become a row."""

    @staticmethod
    def _thread(**kw):
        base = {
            "from": "Promoter <booking@festival.example>",
            "to": "owner@example.com",
            "subject": "Konzertanfrage",
            "snippet": "Wir würden Sie gerne einladen",
            "labels": ["INBOX", "UNREAD"],
            "list_unsub": False,
            "bulk": False,
            "date": datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc),
            "thread_id": "t1",
        }
        base.update(kw)
        return base

    def test_personal_request_needs_an_answer(self) -> None:
        c = mail.classify(self._thread(), date(2026, 12, 12))
        self.assertEqual(c["bucket"], "answer")
        self.assertTrue(c["unread"])
        item = mail.to_item(c)
        self.assertEqual(item["desk"], "mail")
        self.assertEqual(item["ai_status"], "pending")
        self.assertIn("mail.google.com", item["url"])

    def test_deadline_wins(self) -> None:
        c = mail.classify(self._thread(subject="Bewerbungsschluss 20.12.2026 für Orgelzyklus"), date(2026, 12, 12))
        self.assertEqual(c["bucket"], "deadline")
        self.assertEqual(c["deadline"], "2026-12-20")
        self.assertEqual(mail.to_item(c)["rule_priority"], "urgent")

    def test_newsletter_is_noise_but_counted(self) -> None:
        c = mail.classify(self._thread(list_unsub=True), date(2026, 12, 12))
        self.assertEqual(c["bucket"], "noise")

    def test_receipt_never_asks_for_an_answer(self) -> None:
        c = mail.classify(self._thread(**{"from": "Shop <info@shop.example>",
                                          "subject": "Ricevuta Autoricarica"}), date(2026, 12, 12))
        self.assertEqual(c["bucket"], "noise")

    def test_outbound_waits_only_after_a_few_days(self) -> None:
        fresh = mail.classify(self._thread(**{"from": "Alex <owner@example.com>",
                                              "to": "mirjam@example.org",
                                              "date": datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)}),
                              date(2026, 12, 12))
        self.assertEqual(fresh["bucket"], "info")  # 1 day old: answered, not noise
        self.assertEqual(fresh["why"], "sent_by_us")
        self.assertEqual(fresh["last_direction"], "out")
        old = mail.classify(self._thread(**{"from": "Alex <owner@example.com>",
                                            "to": "mirjam@example.org",
                                            "date": datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)}),
                            date(2026, 12, 12))
        self.assertEqual(old["bucket"], "waiting")
        self.assertEqual(mail.to_item(old)["ai_status"], "skipped")

    def test_bteb_isolation_is_tagged_not_merged(self) -> None:
        c = mail.classify(self._thread(**{"from": "Anna Beispiel <anna.beispiel@example.com>"}),
                          date(2026, 12, 12))
        self.assertEqual(c["project"], "BTEB")


if __name__ == "__main__":
    unittest.main()


class TestAcademicProfileExclusions(unittest.TestCase):
    """Cátedras de guitarra clásica y de música coral no son su perfil."""

    CFG = {"profile": {
        "academic_urgent_keywords": ["afam023", "liuto", "tiorba", "chitarra barocca",
                                     "lute", "theorbo", "basso continuo", "musica antica"],
        "academic_watch_keywords": ["musica da camera", "conservatorio", "musicologia"],
        "academic_exclude_keywords": ["chitarra", "guitar", "codi/02", "coro", "corale",
                                      "choir", "choral", "comi/01"],
        "academic_puntual_keywords": ["tablatura", "intavolatura", "tablature",
                                      "strumento secondario", "corso di", "seminario",
                                      "masterclass", "workshop", "prassi esecutiva"],
    }}

    def test_classical_guitar_chair_is_low(self) -> None:
        from homeoffice.desks.academic import classify_academic, excluded_reason

        text = "Concorso CODI/02 Chitarra classica — Conservatorio di Bologna"
        self.assertIsNotNone(excluded_reason(self.CFG, text))
        self.assertEqual(classify_academic(self.CFG, text), ("low", []))

    def test_choral_chair_is_low(self) -> None:
        from homeoffice.desks.academic import classify_academic, excluded_reason

        text = "Cattedra di Musica corale e direzione di coro — COMI/01"
        self.assertIsNotNone(excluded_reason(self.CFG, text))
        self.assertEqual(classify_academic(self.CFG, text), ("low", []))

    def test_one_off_teaching_is_in_profile(self) -> None:
        """Laúd como secundario y tablatura sí: son proyectos puntuales, no cátedras."""
        from homeoffice.desks.academic import classify_academic

        for text in (
            "Corso di tablatura e prassi esecutiva per chitarristi — Milano",
            "Seminario: il liuto come strumento secondario per chitarristi",
            "Masterclass di intavolatura antica — Bologna",
        ):
            priority, hits = classify_academic(self.CFG, text)
            self.assertEqual(priority, "high", text)
            self.assertTrue(any(h.startswith("puntual:") for h in hits), text)

    def test_plain_guitar_course_is_not_his(self) -> None:
        from homeoffice.desks.academic import classify_academic

        self.assertEqual(
            classify_academic(self.CFG, "Corso di chitarra moderna per principianti"),
            ("low", []),
        )

    def test_core_profile_terms_beat_the_exclusion(self) -> None:
        from homeoffice.desks.academic import classify_academic, excluded_reason

        # bando de laúd que menciona el coro de la escuela: sigue siendo su perfil
        text = "Bando AFAM023 Liuto — Conservatorio di Bologna, coro di scuola incluso"
        self.assertIsNone(excluded_reason(self.CFG, text))
        self.assertEqual(classify_academic(self.CFG, text)[0], "urgent")
        # y una cátedra de guitarra con apartado de música antigua sigue fuera
        text = "Bando CODI/02 chitarra con indirizzo musica antica e liuto"
        self.assertIsNone(excluded_reason(self.CFG, text))
