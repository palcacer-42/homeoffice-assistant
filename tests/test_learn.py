"""Tests for the learning loop (ledger, rules, calibration, source guard).

Offline by design: `check_source` is exercised through a monkeypatched transport
except for one `.invalid` domain (guaranteed DNS failure, no network needed).
"""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path

from homeoffice import learn
from homeoffice import office_db as odb


class LearnTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.conn = odb.connect(str(self.root / "office.db"))
        odb.upsert_project(self.conn, "bteb", "BTEB", "agency")
        self.conn.commit()

    def tearDown(self) -> None:
        self.conn.close()
        self.tmp.cleanup()

    def propose(self, text="Propuesta: Festival X en Leipzig, Kleines Ensemble, 4.000 €.", **kw):
        kw.setdefault("kind", "lead")
        kw.setdefault("subject", "Festival X")
        kw.setdefault("project", "bteb")
        return learn.propose(self.conn, original=text, **kw)


class TestTextDiff(LearnTestBase):
    def test_identical(self) -> None:
        d = learn.text_diff("hola mundo", "hola mundo")
        self.assertTrue(d["identical"])
        self.assertEqual(d["added_lines"], 0)

    def test_edit_is_captured_with_phrases(self) -> None:
        d = learn.text_diff(
            "Wir sind ein Blechbläserensemble mit Trompeten und Pauken.",
            "Wir sind ein Spezial-Ensemble für Alte Musik mit Trompeten und Pauken.",
        )
        self.assertFalse(d["identical"])
        self.assertIn("blechbläserensemble", " ".join(d["removed_phrases"]))
        self.assertIn("spezial-ensemble für alte musik", " ".join(d["added_phrases"]))
        self.assertIn("---", d["unified"])


class TestLedger(LearnTestBase):
    def test_propose_then_approve_is_identical(self) -> None:
        p = self.propose()
        res = learn.review(self.conn, ref=p["uid"], verdict="approved", reviewer="alex")
        self.assertEqual(res["verdict"], "approved")
        self.assertTrue(res["identical"])
        row = learn.get_proposal(self.conn, p["uid"])
        self.assertEqual(row["confidence"], "hypothesis")
        self.assertEqual(row["reviewed_by"], "alex")
        # the spine entity mirrors the verdict; nothing invented
        ent = self.conn.execute("SELECT * FROM entities WHERE uid = ?", (p["uid"],)).fetchone()
        self.assertEqual(ent["kind"], "decision")
        self.assertEqual(ent["status"], "approved")
        self.assertEqual(ent["approval"], "required")

    def test_edited_needs_final_text(self) -> None:
        p = self.propose()
        with self.assertRaises(ValueError):
            learn.review(self.conn, ref=p["uid"], verdict="edited")

    def test_edited_stores_diff_and_cannot_be_reviewed_twice(self) -> None:
        p = self.propose()
        learn.review(
            self.conn,
            ref=p["uid"],
            verdict="edited",
            final="Propuesta: Festival X, Mittel, 6.000 €.",
            reason="Besetzung zu klein",
        )
        row = learn.get_proposal(self.conn, p["uid"])
        diff = json.loads(row["diff_json"])
        self.assertFalse(diff["identical"])
        self.assertIn("6000", " ".join(diff["added_phrases"] + diff["removed_phrases"]).replace(".", ""))
        self.assertEqual(row["reasons"], "Besetzung zu klein")
        with self.assertRaises(ValueError):
            learn.review(self.conn, ref=p["uid"], verdict="approved")

    def test_outcome_and_unknown_ref(self) -> None:
        p = self.propose()
        learn.review(self.conn, ref=p["uid"], verdict="approved")
        learn.record_outcome(self.conn, ref=p["uid"], outcome="replied", note="interesado")
        row = learn.get_proposal(self.conn, p["uid"])
        self.assertEqual(row["outcome"], "replied")
        self.assertIsNone(learn.get_proposal(self.conn, "nope-000000"))

    def test_stale_hypotheses_uses_ttl(self) -> None:
        p = self.propose()
        self.conn.execute(
            "UPDATE proposals SET created_at = '2020-01-01T00:00:00Z' WHERE uid = ?", (p["uid"],)
        )
        self.conn.commit()
        stale = learn.stale_hypotheses(self.conn)
        self.assertEqual([r["uid"] for r in stale], [p["uid"]])


class TestRules(LearnTestBase):
    def test_one_mention_is_a_candidate_three_make_it_active(self) -> None:
        r = learn.add_rule(self.conn, text="Nunca reduzieren auf „Blechbläser“.")
        self.assertEqual(r["status"], "candidate")
        learn.adjust_rule(self.conn, uid=r["uid"])
        learn.adjust_rule(self.conn, uid=r["uid"])
        row = self.conn.execute("SELECT * FROM rules WHERE uid = ?", (r["uid"],)).fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["support"], 3)

    def test_contradictions_retire_a_rule(self) -> None:
        r = learn.add_rule(self.conn, text="Immer anrufen statt mailen.")
        learn.adjust_rule(self.conn, uid=r["uid"])
        learn.adjust_rule(self.conn, uid=r["uid"])
        learn.adjust_rule(self.conn, uid=r["uid"], delta=-1)
        learn.adjust_rule(self.conn, uid=r["uid"], delta=-1)
        row = self.conn.execute("SELECT * FROM rules WHERE uid = ?", (r["uid"],)).fetchone()
        # doctrine: a defeat only retires a rule when it matches the confirmations
        self.assertEqual(row["status"], "active")
        learn.adjust_rule(self.conn, uid=r["uid"], delta=-1)
        row = self.conn.execute("SELECT * FROM rules WHERE uid = ?", (r["uid"],)).fetchone()
        self.assertEqual(row["status"], "retired")

    def test_prompt_block_is_empty_until_something_is_active(self) -> None:
        self.assertEqual(learn.rules_prompt(self.conn), "")
        r = learn.add_rule(self.conn, text="Spezial-Ensemble für Alte Musik.")
        self.assertEqual(learn.rules_prompt(self.conn), "")
        learn.adjust_rule(self.conn, uid=r["uid"])
        learn.adjust_rule(self.conn, uid=r["uid"])
        block = learn.rules_prompt(self.conn)
        self.assertIn("LEARNED RULES", block)
        self.assertIn("Spezial-Ensemble", block)
        self.assertIn("✓3", block)

    def test_retired_rules_are_not_injected(self) -> None:
        r = learn.add_rule(self.conn, text="Regel die keiner mehr will.")
        learn.adjust_rule(self.conn, uid=r["uid"], delta=-1)
        learn.adjust_rule(self.conn, uid=r["uid"], delta=-1)
        self.assertEqual(learn.rules_prompt(self.conn), "")


class TestDistill(LearnTestBase):
    def test_repeated_edit_becomes_a_candidate_rule(self) -> None:
        original = "Das Ensemble spielt Werke von Bach und Händel für Trompete."
        final = "Das Ensemble ist ein Spezial-Ensemble für Alte Musik mit Trompete."
        for i in range(2):
            p = self.propose(text=original, subject=f"Lead {i}")
            learn.review(self.conn, ref=p["uid"], verdict="edited", final=final)
        created = learn.distill(self.conn, min_support=2)
        self.assertTrue(created)
        self.assertTrue(any("Spezial" in r["text"] or "Evita" in r["text"] for r in created))
        # idempotent: a second run must not duplicate
        again = learn.distill(self.conn, min_support=2)
        self.assertEqual(again, [])

    def test_single_edit_is_not_enough(self) -> None:
        p = self.propose()
        learn.review(self.conn, ref=p["uid"], verdict="edited", final="Algo completamente distinto aquí ahora.")
        self.assertEqual(learn.distill(self.conn, min_support=2), [])


class TestCalibration(LearnTestBase):
    def test_rates_reflect_reviews(self) -> None:
        a = self.propose(subject="A")
        learn.review(self.conn, ref=a["uid"], verdict="approved")
        b = self.propose(subject="B")
        learn.review(self.conn, ref=b["uid"], verdict="edited", final="Texto final distinto del propuesto.")
        c = self.propose(subject="C")
        learn.review(self.conn, ref=c["uid"], verdict="rejected", reason="no encaja")
        d = self.propose(subject="D")
        learn.record_outcome(self.conn, ref=a["uid"], outcome="replied")

        cal = learn.calibrate(self.conn)
        p = cal["proposals"]
        self.assertEqual(p["total"], 4)
        self.assertEqual(p["pending"], 1)
        self.assertEqual(p["reviewed"], 3)
        self.assertAlmostEqual(p["clean_rate"], 1 / 3, places=3)
        self.assertAlmostEqual(p["correction_rate"], 1 / 3, places=3)
        self.assertIn("replied", cal["outcomes"]["counts"])
        self.assertEqual(cal["by_project"]["bteb"]["total"], 4)

    def test_item_signals_rank_sources_by_yield(self) -> None:
        ho_db = self.root / "homeoffice.db"
        conn = sqlite3.connect(ho_db)
        conn.executescript(
            """
            CREATE TABLE items (id INTEGER PRIMARY KEY, uid TEXT, desk TEXT, source TEXT,
              title TEXT, url TEXT, ai_summary TEXT, ai_score INTEGER, user_state TEXT,
              created_at TEXT);
            """
        )
        rows = [
            ("a1", "agency", "good_feed", "approved"),
            ("a2", "agency", "good_feed", "applied"),
            ("a3", "agency", "good_feed", "dismissed"),
            ("b1", "agency", "noise_feed", "dismissed"),
            ("b2", "agency", "noise_feed", "dismissed"),
        ]
        for i, (uid, desk, src, state) in enumerate(rows):
            conn.execute(
                "INSERT INTO items VALUES (?,?,?,?,?,?,?,?,?,?)",
                (i + 1, uid, desk, src, f"t{i}", f"https://x/{i}", "s", 50, state, "2026-12-01"),
            )
        conn.commit()
        conn.close()

        sig = learn.item_signals(str(ho_db))
        by_source = {r["source"]: r for r in sig["by_source"]}
        self.assertEqual(by_source["good_feed"]["reviewed"], 3)
        self.assertEqual(by_source["good_feed"]["useful"], 2)
        self.assertAlmostEqual(by_source["good_feed"]["yield"], 0.667, places=3)
        self.assertEqual(by_source["noise_feed"]["yield"], 0.0)

    def test_import_signals_backfills_the_ledger(self) -> None:
        ho_db = self.root / "homeoffice.db"
        conn = sqlite3.connect(ho_db)
        conn.executescript(
            """
            CREATE TABLE items (id INTEGER PRIMARY KEY, uid TEXT, desk TEXT, source TEXT,
              title TEXT, url TEXT, ai_summary TEXT, ai_score INTEGER, user_state TEXT,
              created_at TEXT);
            """
        )
        conn.execute(
            "INSERT INTO items VALUES (1,'u1','agency','s','Festival Y','https://x/1','resumen',80,'approved','2026-12-01')"
        )
        conn.execute(
            "INSERT INTO items VALUES (2,'u2','academic','s','Bando Z','https://x/2','resumen',70,'dismissed','2026-12-01')"
        )
        conn.commit()
        conn.close()

        res = learn.import_signals(self.conn, str(ho_db))
        self.assertEqual(res["imported"], 2)
        again = learn.import_signals(self.conn, str(ho_db))
        self.assertEqual(again["imported"], 0)
        self.assertEqual(again["skipped"], 2)
        rows = learn.list_proposals(self.conn)
        self.assertEqual({r["verdict"] for r in rows}, {"approved", "rejected"})


class TestSourceGuard(LearnTestBase):
    def test_nonexistent_domain_never_passes(self) -> None:
        chk = learn.check_source("https://this-domain-does-not-exist.invalid/bandi", timeout=3)
        self.assertIn(chk["verdict"], ("dns_fail", "http_error"))
        self.assertNotEqual(chk["verdict"], "ok")
        learn.record_source_check(self.conn, chk)
        cal = learn.calibrate(self.conn)
        self.assertEqual(cal["sources"]["total"], 1)
        self.assertGreaterEqual(cal["sources"]["dns_fail"], 1)

    def test_audit_moves_hallucinated_candidates_to_rejected(self) -> None:
        md = self.root / "SOURCES.md"
        md.write_text(
            "## Active (in config)\n\n| a | b |\n\n"
            "## Candidates (verified, awaiting approval)\n\n"
            "- https://good.example/festivals · desk: agency · why: list\n"
            "- https://fantasy-domain.example/bandi · desk: academic · why: invented\n\n"
            "## Rejected (with reason)\n\n- https://old.example · gone\n",
            encoding="utf-8",
        )

        def fake_check(url: str, timeout: int = 12):  # no network in tests
            ok = "good.example" in url
            return {
                "url": url,
                "host": url.split("/")[2],
                "verdict": "ok" if ok else "dns_fail",
                "detail": "" if ok else "name does not resolve",
                "content_len": 1200 if ok else 0,
                "checked_at": learn.now(),
            }

        original = learn.check_source
        learn.check_source = fake_check  # type: ignore[assignment]
        try:
            rep = learn.audit_sources(self.conn, md, fix=True)
        finally:
            learn.check_source = original  # type: ignore[assignment]

        self.assertEqual(rep["checked"], 2)
        self.assertEqual(len(rep["failed"]), 1)
        text = md.read_text(encoding="utf-8")
        self.assertIn("good.example", text)
        self.assertTrue(md.with_suffix(".md.bak").exists())
        # the failing URL is gone from Candidates and recorded as rejected
        cands = text.split("## Candidates")[1].split("## Rejected")[0]
        self.assertNotIn("fantasy-domain", cands)
        rejected = text.split("## Rejected")[1]
        self.assertIn("fantasy-domain.example", rejected)
        self.assertIn("dns_fail", rejected)


class TestMirrors(LearnTestBase):
    def test_digest_writes_all_views_from_the_db(self) -> None:
        cfg = {"brain_shared_dir": str(self.root / "SHARED"), "output_dir": str(self.root / "out")}
        p = self.propose()
        learn.review(self.conn, ref=p["uid"], verdict="edited", final="Texto corregido por el humano.")
        learn.add_rule(self.conn, text="Regla con evidencia.", evidence=["a", "b", "c"])

        ledger = learn.write_ledger(cfg, self.conn)
        lessons = learn.write_lessons(cfg, self.conn)
        calib = learn.write_calibration(cfg, self.conn)
        questions = learn.write_questions(cfg, self.conn)

        for path in (ledger, lessons, calib, questions):
            self.assertTrue(path.exists(), path)
            self.assertGreater(path.stat().st_size, 100)
        self.assertIn("Decision Ledger", ledger.read_text(encoding="utf-8"))
        self.assertIn("Regla con evidencia.", lessons.read_text(encoding="utf-8"))
        self.assertIn("clean_rate", calib.read_text(encoding="utf-8"))
        # untouched brain paths stay under SHARED/HOMEOFFICE/learning/
        self.assertIn("HOMEOFFICE/learning", str(ledger))


if __name__ == "__main__":
    unittest.main()
