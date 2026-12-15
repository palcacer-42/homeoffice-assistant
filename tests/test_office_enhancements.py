"""Unit tests for Spanish localization, contacts summary, newsletter categories, spine ops, dev health, and web cockpit."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from unittest import mock

from homeoffice import contacts, dev, mail, newsletter, office, office_db as odb, today, web
from homeoffice.config import load_config
from homeoffice.db import Database


class TestSpanishLocalizationAndNewsletter(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.shared = self.root / "SHARED"
        self.out = self.shared / "HOMEOFFICE"
        (self.out / "office").mkdir(parents=True)
        (self.out / "mail").mkdir(parents=True)
        (self.shared / "INBOX").mkdir(parents=True)
        (self.shared / "PROJECTS").mkdir(parents=True)
        (self.shared / "NOTES" / "01-fleet").mkdir(parents=True)
        self.cfg = load_config()
        self.cfg["profile"] = dict(self.cfg.get("profile") or {}, owner="Alex")
        self.cfg["brain_shared_dir"] = str(self.shared)
        self.cfg["output_dir"] = str(self.out)
        self.db = Database(self.root / "ho.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_today_spanish_parse_and_toggle(self) -> None:
        p = self.out / "office" / "TODO-2026-12-13.md"
        p.write_text(
            "# TODO 2026-12-13\n\n"
            "- [ ] **[MUST] [Aperto] Calendario Bologna** — 13.12. · ~15 min · APROBACIÓN: sí · `INBOX/bologna.md`\n"
            "\n## En espera\n\n- ⏳ **[BTEB] Fotos Anna** — esperando a Anna · Seguimiento 2026-12-14\n"
            "\n## Decisiones para Alex\n\n- ¿Aprobar calendario?\n"
            "\n## Registro\n",
            encoding="utf-8",
        )
        page = today.load(self.shared, "2026-12-13")
        self.assertEqual(page["open"], 1)
        self.assertTrue(page["items"][0]["must"])
        self.assertTrue(page["items"][0]["approval"])
        self.assertEqual(page["items"][0]["minutes"], 15)
        self.assertEqual(len(page["waiting"]), 1)
        self.assertEqual(len(page["decisions"]), 1)

        # Spanish "APROBACIÓN: no" must not look like an approval gate, and
        # "dd.mm" without a trailing dot still has to yield a due date.
        q = self.out / "office" / "TODO-2026-12-14.md"
        q.write_text(
            "# TODO 2026-12-14\n\n"
            "- [ ] **[Aperto] Enviar Anschreiben** — 16.12 · ~20 min · APROBACIÓN: no · `INBOX/x.md`\n"
            "- [ ] **[AFAM] Latina** — 20.12.2026 13:00 · APROBACIÓN: sí · `INBOX/y.md`\n",
            encoding="utf-8",
        )
        pg = today.load(self.shared, "2026-12-14")
        self.assertEqual(len(pg["items"]), 2)
        self.assertFalse(pg["items"][0]["approval"])
        self.assertEqual(pg["items"][0]["due"], "2026-12-16")
        self.assertTrue(pg["items"][1]["approval"])
        self.assertEqual(pg["items"][1]["due"], "2026-12-20")

        res = today.toggle(p, 0)
        self.assertTrue(res["ok"])
        self.assertTrue(res["done"])
        txt = p.read_text(encoding="utf-8")
        self.assertIn("- [x] **[MUST] [Aperto]", txt)
        self.assertIn("## Registro\n- ", txt)

    def test_mail_digest_spanish(self) -> None:
        rows = [
            mail.classify(
                {
                    "from": "Festival <curador@fest.example>",
                    "to": "owner@example.com",
                    "subject": "Invitación concierto",
                    "snippet": "Nos gustaría invitarle",
                    "labels": ["INBOX", "UNREAD"],
                    "list_unsub": False,
                    "bulk": False,
                    "date": datetime(2026, 12, 12, 9, 0, tzinfo=timezone.utc),
                    "thread_id": "t100",
                },
                date(2026, 12, 13),
            )
        ]
        md = mail.render_digest(rows, date(2026, 12, 13), 14, {"messages": 10, "threads": 5})
        self.assertIn("Resumen de Correo", md)
        self.assertIn("## Requiere respuesta (1)", md)
        self.assertIn("RESPONDER · Invitación concierto", md)
        self.assertIn("no leído", md)

    def test_newsletter_categories_yesterday_and_contacts(self) -> None:
        day = date(2026, 12, 13)
        prev = date(2026, 12, 12)
        (self.shared / "PROJECTS" / "HomeOfficeAssistant.md").write_text(
            f"# Log\n\n## {prev.isoformat()} — Alextron (Antigravity) — Cockpit unificado\n- ok\n",
            encoding="utf-8",
        )
        (self.shared / "NOTES" / "01-fleet" / f"afam-{prev.isoformat()}.md").write_text(
            f"# AFAM análisis {prev.isoformat()}\n\n**Date:** {prev.isoformat()}\n",
            encoding="utf-8",
        )
        (self.shared / "INBOX" / "2026-12-13-HomeOffice-bologna.md").write_text(
            "---\nstatus: blocked\napproval: required\ndue: 2026-12-13\n---\n# Calendario Bologna\n",
            encoding="utf-8",
        )
        (self.out / "mail" / "CONTACTS-15Y-SUMMARY.json").write_text(
            json.dumps({
                "version": 1,
                "total_messages_indexed": 29439,
                "total_profiled": 3620,
                "buckets": {"propose": 915, "newsletter": 718, "bteb_isolated": 12, "skip": 1975, "crm_warm_overlaps": 26},
                "propose_by_relationship": {"Past Host / Booked Alex": 165},
                "propose_by_lang": {"IT": 380, "DE": 308},
                "propose_top_locations": [["Bologna, IT", 103]],
                "newsletter_by_lang": {"IT": 275},
                "year_span": {"min_year": 2007, "max_year": 2026},
            }),
            encoding="utf-8",
        )
        res = newsletter.build_newsletter(self.cfg, self.db, day=day, write=True)
        md = res["markdown"]
        self.assertIn("# Boletín Matutino HomeOffice", md)
        self.assertIn("## 0. En un vistazo", md)
        self.assertIn("### Decisiones para Alex", md)
        self.assertIn("BLOQUEADO", md)
        self.assertIn("## 1. Tareas abiertas", md)
        self.assertIn("## 2. Correo", md)
        self.assertIn("## 3. El periódico", md)
        self.assertIn("## 4. Panorama completo", md)
        self.assertIn("### Lo que se hizo ayer", md)
        self.assertIn("#### HomeOffice / Dev", md)
        self.assertIn("Cockpit unificado", md)
        self.assertIn("#### AFAM y Academia", md)
        self.assertIn("29,439 mensajes", md)
        self.assertNotIn("@", md)

    def test_newsletter_shows_task_annotations(self) -> None:
        """Las anotaciones que escribe Alex aparecen en el boletín: el contexto ya decidido."""
        day = date(2026, 12, 14)
        tid = self.db.add_task("REMArkable 2027: decidir plaza", "Aperto", day.isoformat(), "high")
        self.db.add_task_note(tid, "plaza sí, pago el viernes", author="homeoffice@workstation")
        old = self.db.add_task("Tarea antigua", "BTEB", "", "normal")
        self.db.add_task_note(old, "nota de hace un mes", author="homeoffice@workstation")
        self.db.conn.execute(
            "UPDATE task_notes SET created_at = '2026-12-14T08:00:00Z' WHERE task_id = ?", (tid,)
        )
        self.db.conn.execute(
            "UPDATE task_notes SET created_at = '2026-11-10T08:00:00Z' WHERE task_id = ?", (old,)
        )
        self.db.conn.commit()
        md = newsletter.build_newsletter(self.cfg, self.db, day=day, write=False)["markdown"]
        self.assertIn("### Anotaciones tuyas — ayer y hoy", md)
        section = md.split("### Anotaciones tuyas")[1].split("\n###")[0]
        self.assertIn("plaza sí, pago el viernes", section)
        self.assertIn("(homeoffice, hoy)", section)
        self.assertNotIn("hace un mes", section)   # fuera de la ventana ayer/hoy
        # y la nota viaja también junto a la tarea abierta
        self.assertIn("📝 plaza sí, pago el viernes", md)

    def test_newsletter_shows_cooling_annotations_2_to_7_days(self) -> None:
        """Lo anotado hace una semana no puede desaparecer entre «ayer» y «el mes pasado»."""
        day = date(2026, 12, 14)
        fresh = self.db.add_task("De ayer", "BTEB", "", "normal")
        self.db.add_task_note(fresh, "ayer pensé esto", author="homeoffice@workstation")
        cooling = self.db.add_task("Cerrar dossier", "AFAM", "", "high")
        self.db.add_task_note(cooling, "falta el título del tribunal", author="homeoffice@workstation")
        stale = self.db.add_task("Vieja", "Aperto", "", "low")
        self.db.add_task_note(stale, "esto ya se decidió", author="homeoffice@workstation")
        self.db.conn.executemany(
            "UPDATE task_notes SET created_at = ? WHERE task_id = ?",
            [("2026-12-13T09:00:00Z", fresh),
             ("2026-12-09T09:00:00Z", cooling),
             ("2026-11-20T09:00:00Z", stale)],
        )
        self.db.conn.commit()
        md = newsletter.build_newsletter(self.cfg, self.db, day=day, write=False)["markdown"]
        self.assertIn("### Notas que se enfrían — 2 a 7 días", md)
        cooling_block = md.split("### Notas que se enfrían")[1].split("\n## ")[0]
        self.assertIn("falta el título del tribunal", cooling_block)
        self.assertIn("hace 5 d", cooling_block)
        self.assertIn("_(sigue abierta)_", cooling_block)
        self.assertNotIn("ayer pensé esto", cooling_block)   # ayer es «fresca»
        self.assertNotIn("esto ya se decidió", cooling_block)  # hace 24 días: fuera
        fresh_block = md.split("### Anotaciones tuyas")[1].split("\n###")[0]
        self.assertIn("ayer pensé esto", fresh_block)

    def test_monday_newsletter_proposes_closing_stale_tasks(self) -> None:
        """Lunes: «Propuesta semanal — cerrar lo que lleva >30 días sin mirada»."""
        monday = date(2026, 12, 14)          # lunes
        sunday = date(2026, 12, 15)          # martes (no toca)
        old = self.db.add_task("Vieja abierta", "BTEB", "", "normal")
        self.db.add_task_note(old, "medias decisiones", author="homeoffice@workstation")
        self.db.conn.execute(
            "UPDATE task_notes SET created_at = '2026-10-01T09:00:00Z' WHERE task_id = ?", (old,)
        )
        self.db.conn.commit()
        md = newsletter.build_newsletter(self.cfg, self.db, day=monday, write=False)["markdown"]
        self.assertIn("### Propuesta semanal — cerrar lo que lleva >30 días sin mirada", md)
        block = md.split("### Propuesta semanal")[1].split("\n## ")[0]
        self.assertIn("Vieja abierta", block)
        self.assertIn("última nota 2026-10-01", block)
        # y el martes no aparece
        md2 = newsletter.build_newsletter(self.cfg, self.db, day=sunday, write=False)["markdown"]
        self.assertNotIn("Propuesta semanal", md2)

    def test_monday_without_stale_tasks_says_so(self) -> None:
        md = newsletter.build_newsletter(self.cfg, self.db, day=date(2026, 12, 14), write=False)["markdown"]
        self.assertIn("nada que cerrar esta semana", md)

    def test_newsletter_without_annotations_has_no_section(self) -> None:
        md = newsletter.build_newsletter(self.cfg, self.db, day=date(2026, 12, 14), write=False)["markdown"]
        self.assertNotIn("### Anotaciones tuyas", md)
        self.assertNotIn("### Notas que se enfrían", md)


class TestContactsVaultAndDevHealth(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.dbp = self.root / "vault.sqlite"
        conn = sqlite3.connect(str(self.dbp))
        conn.execute("CREATE TABLE messages (msg_id TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO messages VALUES ('m1'), ('m2')")
        conn.execute(
            "CREATE TABLE homeoffice_contacts ("
            "uid TEXT PRIMARY KEY, email TEXT, name TEXT, role_title TEXT, organization TEXT,"
            "city_country TEXT, project_scope TEXT, bucket TEXT, relationship TEXT,"
            "acoustic_tier TEXT, roster_fit TEXT, language TEXT, warmth_tier TEXT,"
            "sent_count INTEGER, recv_count INTEGER, first_year INTEGER, last_year INTEGER,"
            "works_and_places TEXT, sample_subjects TEXT, confidence TEXT, updated_at TEXT)"
        )
        conn.execute(
            "INSERT INTO homeoffice_contacts VALUES "
            "('u1','a@fest.example','Ana Promotora','Director','Fest','Bologna, IT','aperto','PROPOSE',"
            "'Past Host / Booked Alex','Chamber','Alex Solo','IT','A+ — Past Host / Collaborator',5,6,2020,2025,'','', 'High','2026-12-12')"
        )
        conn.execute(
            "INSERT INTO homeoffice_contacts VALUES "
            "('u2','j@bteb.example','Anna Contact','','','Berlin, DE','bteb','BTEB_ISOLATED',"
            "'BTEB Thread Contact','','','DE','A — Strong Warm (2-way)',3,4,2021,2026,'','', 'High','2026-12-12')"
        )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_contacts_summary_zero_pii(self) -> None:
        cfg = load_config()
        cfg["output_dir"] = str(self.root / "out")
        res = contacts.export_summary(cfg, db_path=self.dbp, report_out=self.root / "INFORME.md")
        raw_json = Path(res["summary_path"]).read_text(encoding="utf-8")
        self.assertNotIn("@", raw_json)
        self.assertEqual(res["summary"]["buckets"]["propose"], 1)
        self.assertEqual(res["summary"]["buckets"]["bteb_isolated"], 1)
        self.assertTrue((self.root / "INFORME.md").is_file())
        with self.assertRaises(ValueError):
            contacts.assert_no_pii({"leak": "someone@example.org"})

    def test_dev_syncthing_noauth_health_ok(self) -> None:
        cfg = load_config()
        cfg["brain_shared_dir"] = str(self.root)
        db = Database(self.root / "ho.db")
        try:
            resp = mock.MagicMock()
            resp.status = 200
            resp.__enter__ = mock.MagicMock(return_value=resp)
            resp.__exit__ = mock.MagicMock(return_value=False)
            with mock.patch("homeoffice.dev.urllib.request.urlopen", return_value=resp):
                entries = dev._collect_server_entries(cfg, db, {"muscle_online": True, "preferred_chat": ["mac-omlx"]})
            mesh = [e for e in entries if e["key"] == "office-ai-mesh"][0]
            self.assertEqual(mesh["summary"], "Syncthing :8384 activo · SQLite & Spine checked")
        finally:
            db.close()


class TestSpineOpsAndWebRender(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.cfg = load_config()
        self.cfg["profile"] = dict(self.cfg.get("profile") or {}, owner="Alex")
        self.cfg["brain_shared_dir"] = str(self.root / "SHARED")
        self.cfg["output_dir"] = str(self.root / "SHARED" / "HOMEOFFICE")
        (self.root / "SHARED" / "HOMEOFFICE" / "office").mkdir(parents=True)
        (self.root / "SHARED" / "HOMEOFFICE" / "mail").mkdir(parents=True)
        self.db = Database(self.root / "ho.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_spine_ops_firewall_and_afam_docs(self) -> None:
        conn = odb.connect(str(self.root / "office.db"))
        try:
            office.migrate_projects(conn)
            odb.upsert_entity(conn, uid="lead:bteb1", project="bteb", kind="lead", title="BTEB Lead", status="new")
            odb.upsert_entity(conn, uid="lead:ap1", project="aperto", kind="lead", title="Aperto Lead", status="new")

            # Cross-project op violates isolated_from and must be rejected
            op_bad = odb.enqueue_op(conn, project="aperto", action="set_status", target_uid="lead:bteb1", args={"status": "approved"})
            op_ok = odb.enqueue_op(conn, project="bteb", action="set_status", target_uid="lead:bteb1", args={"status": "starred"})
            res = odb.apply_pending_ops(conn)
            self.assertEqual(res["rejected"], 1)
            self.assertEqual(res["applied"], 1)
            bad_row = conn.execute("SELECT status, result FROM ops WHERE id = ?", (op_bad,)).fetchone()
            self.assertEqual(bad_row["status"], "rejected")
            self.assertIn("firewall", bad_row["result"])
            ok_row = conn.execute("SELECT status FROM ops WHERE id = ?", (op_ok,)).fetchone()
            self.assertEqual(ok_row["status"], "applied")

            # migrate_afam creates kind='document' entities and attaches orphan doc flags
            fake_data = {
                "titles": [],
                "scores": {},
                "source_class": {},
                "evidence": [],
                "docs": [{"sha256": "abc123", "path": "/tmp/diplom.pdf", "doc_type": "diploma"}],
                "flags": [{"title_id": None, "sha256": "abc123", "code": "DOC_INCOMPLETE", "severity": "warning", "message": "missing page"}],
            }
            with mock.patch("homeoffice.afam_tui._load", return_value=fake_data):
                st = office.migrate_afam(conn, self.cfg)
            self.assertEqual(st["documents"], 1)
            self.assertEqual(st["orphan_doc_flags"], 1)
            doc_row = conn.execute("SELECT kind, title FROM entities WHERE uid = 'doc:abc123'").fetchone()
            self.assertEqual(doc_row["kind"], "document")
            self.assertEqual(doc_row["title"], "diplom.pdf")
        finally:
            conn.close()

    def test_web_render_html_clean_with_real_rows(self) -> None:
        self.db.upsert_item({"desk": "mail", "source": "gmail", "external_id": "m1", "url": "https://mail.google.com/1", "title": "RESPONDER · Contrato", "rule_priority": "high"})
        self.db.upsert_item({"desk": "academic", "source": "inpa", "external_id": "a1", "url": "https://inpa.example/1", "title": "AFAM002 Latina", "rule_priority": "urgent"})
        self.db.upsert_item({"desk": "agency", "source": "rema", "external_id": "g1", "url": "https://rema.example/1", "title": "Insula Camerata", "rule_priority": "high"})
        self.db.add_task("Revisar dossier", project="AFAM", due_date="2026-12-20")
        with mock.patch("homeoffice.web.check_muscle", return_value={"muscle_online": True, "preferred_chat": ["mac-omlx"]}):
            html_out = web._render_html(self.cfg, self.db)
        self.assertIn("HomeOffice Cockpit", html_out)
        self.assertIn("1. Hoy", html_out)
        self.assertIn("2. Boletín", html_out)
        self.assertIn("3. Correo y Contactos", html_out)
        self.assertIn("RESPONDER · Contrato", html_out)
        self.assertIn("AFAM002 Latina", html_out)
        self.assertIn("Insula Camerata", html_out)


if __name__ == "__main__":
    unittest.main()
