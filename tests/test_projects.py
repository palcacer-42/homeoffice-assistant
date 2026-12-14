"""BTEB / Aperto separation: deterministic routing, manual override, DB columns."""

from __future__ import annotations

import os
import tempfile
import unittest

from homeoffice import projects as P
from homeoffice.db import Database
from homeoffice.tui import AGENCY_TABS, DESK_TABS, TABS


class TestProjectsModule(unittest.TestCase):
    def test_keyword_routing(self) -> None:
        self.assertEqual(P.classify({}, {"title": "International trumpet competition"}), "bteb")
        self.assertEqual(P.classify({}, {"title": "Cours de théorbe et Theorbo audition"}), "aperto")
        self.assertEqual(P.classify({}, {"title": "Lute & trumpet gala"}), P.BOTH)
        self.assertEqual(P.classify({}, {"title": "Bando di concorso generico"}), P.UNCLASSIFIED)

    def test_word_boundaries_do_not_overfire(self) -> None:
        # "organ" must not fire inside "organización"; "clave" not inside "clavel"
        self.assertEqual(P.keyword_scores({}, "organización clavel")["bteb"], 0)
        self.assertEqual(P.keyword_scores({}, "organización clavel")["aperto"], 0)

    def test_ai_project_and_manual_override(self) -> None:
        item = {"title": "Open call", "ai_project": "aperto"}
        self.assertEqual(P.classify({}, item), "aperto")
        # manual wins over AI and over keywords
        item = {"title": "trumpet festival", "ai_project": "aperto", "item_project": "bteb"}
        self.assertEqual(P.classify({}, item), "bteb")
        # roster names in the legacy matched_projects list still route
        legacy = {"title": "Open call", "ai_matched_projects": '["Barocktrompeten Ensemble Berlin (BTEB)"]'}
        self.assertEqual(P.classify({}, legacy), "bteb")

    def test_normalize_name(self) -> None:
        self.assertEqual(P.normalize_name("BTEB"), "bteb")
        self.assertEqual(P.normalize_name("Aperto Artists"), "aperto")
        self.assertEqual(P.normalize_name("Ensemble Voz Latina"), "aperto")
        self.assertEqual(P.normalize_name("AFAM"), "")
        self.assertEqual(P.normalize_name(""), "")

    def test_config_keywords_extend_defaults(self) -> None:
        cfg = {"profile": {"project_keywords": {"bteb": ["sackpfeife"]}}}
        self.assertEqual(P.classify(cfg, {"title": "Sackpfeife meeting"}), "bteb")
        # defaults are not replaced
        self.assertEqual(P.classify(cfg, {"title": "trumpet meeting"}), "bteb")

    def test_scope(self) -> None:
        self.assertTrue(P.in_scope("aperto", None))
        self.assertTrue(P.in_scope(P.BOTH, "bteb"))
        self.assertTrue(P.in_scope(P.UNCLASSIFIED, "aperto"))
        self.assertFalse(P.in_scope("aperto", "bteb"))

    def test_sector_press_is_not_part_of_the_split(self) -> None:
        cfg = {"sources": {"rss_feeds": [{"name": "miz", "project": "none"}]}}
        item = {"source": "miz", "title": "Deutscher Musikrat zur Kirchenmusik"}
        self.assertEqual(P.classify(cfg, item), P.NONE_OF)
        # "none" sobrevive como marca manual y como valor normalizado
        self.assertEqual(P.classify({}, {"title": "x", "item_project": "none"}), P.NONE_OF)
        self.assertEqual(P.normalize_name("Sector"), P.NONE_OF)
        self.assertEqual(P.badge(P.NONE_OF), "Sector")
        # el foco de proyecto nunca esconde prensa de sector (no es de nadie)
        self.assertTrue(P.in_scope(P.NONE_OF, "bteb"))

    def test_source_declaration_beats_keywords(self) -> None:
        cfg = {"sources": {"html_watchers": [{"name": "fest", "project": "bteb"}]}}
        item = {"source": "fest", "title": "Cours de théorbe — theorbo audition"}
        self.assertEqual(P.classify(cfg, item), "bteb")

    def test_tab_layout(self) -> None:
        self.assertEqual(AGENCY_TABS, ("bteb", "aperto"))
        self.assertNotIn("agency", TABS)
        # 8 vistas de trabajo + la lista del brain (TASKS.md), añadida 2026-12-13
        self.assertEqual(len(TABS), 9)
        self.assertEqual(TABS[-1], "brain")
        for desk in AGENCY_TABS:
            self.assertIn(desk, DESK_TABS)


class TestDatabaseProjectColumns(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = Database(os.path.join(self.tmp, "t.db"))
        self.item_id, _ = self.db.upsert_item(
            {
                "desk": "agency",
                "source": "rema",
                "external_id": "x1",
                "url": "https://example.org/x1",
                "title": "Open call for lute ensembles",
                "rule_priority": "high",
            }
        )

    def tearDown(self) -> None:
        self.db.close()

    def test_columns_exist_and_default_empty(self) -> None:
        row = self.db.get_item(self.item_id)
        assert row is not None
        self.assertEqual(row["item_project"], "")
        self.assertEqual(row["ai_project"], "")

    def test_manual_override_wins_and_ai_never_overwrites_it(self) -> None:
        self.assertTrue(self.db.set_ai_project(self.item_id, "aperto"))
        self.assertEqual(self.db.get_item(self.item_id)["ai_project"], "aperto")
        self.assertTrue(self.db.set_item_project(self.item_id, "bteb"))
        self.assertFalse(self.db.set_ai_project(self.item_id, "aperto"))
        row = self.db.get_item(self.item_id)
        self.assertEqual(row["item_project"], "bteb")
        self.assertEqual(P.classify({}, row), "bteb")

    def test_invalid_project_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.db.set_item_project(self.item_id, "afam")

    def test_sector_mark_persists(self) -> None:
        self.assertTrue(self.db.set_item_project(self.item_id, "none"))
        row = self.db.get_item(self.item_id)
        self.assertEqual(row["item_project"], "none")
        self.assertEqual(P.classify({}, row), P.NONE_OF)


if __name__ == "__main__":
    unittest.main()


class TestWebCockpit(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.cfg = {
            "db_path": os.path.join(self.tmp, "w.db"),
            "brain_shared_dir": self.tmp,
            "output_dir": self.tmp,
            "profile": {},
            "sources": {},
            "ai_gateway": {"base_url": "http://127.0.0.1:9"},
            "agent": {},
            "web": {"host": "127.0.0.1", "port": 0},
            "office": {},
        }
        self.db = Database(self.cfg["db_path"])
        self.bteb_id, _ = self.db.upsert_item({
            "desk": "agency", "source": "t", "external_id": "1",
            "url": "https://e.org/1", "title": "Barocktrompete Open Call", "rule_priority": "high",
        })
        self.aperto_id, _ = self.db.upsert_item({
            "desk": "agency", "source": "t", "external_id": "2",
            "url": "https://e.org/2", "title": "Cours de théorbe — Theorbo audition", "rule_priority": "high",
        })

    def tearDown(self) -> None:
        self.db.close()

    def test_two_project_tabs_and_no_agency_tab(self) -> None:
        from homeoffice import web

        page = web._render_html(self.cfg, self.db)
        self.assertIn('data-tab="bteb"', page)
        self.assertIn('data-tab="aperto"', page)
        self.assertNotIn('data-tab="agency"', page)
        self.assertIn("pane-bteb", page)
        self.assertIn("pane-aperto", page)
        self.assertIn("badge-bteb", page)
        self.assertIn("badge-aperto", page)
        self.assertIn("menuDlg", page)
        self.assertIn('id="scope"', page)

    def test_each_tab_only_lists_its_project(self) -> None:
        from homeoffice import web

        page = web._render_html(self.cfg, self.db)
        bteb_pane = page.split('id="pane-bteb"', 1)[1].split('id="pane-aperto"', 1)[0]
        aperto_pane = page.split('id="pane-aperto"', 1)[1].split('id="pane-tasks"', 1)[0]
        self.assertIn("Barocktrompete", bteb_pane)
        self.assertNotIn("théorbe", bteb_pane)
        self.assertIn("théorbe", aperto_pane)
        self.assertNotIn("Barocktrompete", aperto_pane)
