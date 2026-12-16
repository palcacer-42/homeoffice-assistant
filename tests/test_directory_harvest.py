"""Offline unit tests for homeoffice.directory_harvest (synthetic HTML, zero PII)."""

from __future__ import annotations

import csv
import sqlite3
import tempfile
import unittest
from pathlib import Path

from homeoffice.directory_harvest import (
    harvest_directory_url,
    load_approved_harvests,
    probe_directory_url,
)
from homeoffice.gcontacts import stage_all_sources


class TestDirectoryProbe(unittest.TestCase):
    def test_probe_high_yield_table_filters_noise_emails(self):
        html_doc = """
        <html><head><title>Landesverband Beispiel - Mitgliedschöre</title></head>
        <body>
          <h1>Mitgliedschöre im Landesverband</h1>
          <p>Kontakt Datenschutz: <a href="mailto:datenschutz@verband.example.de">Datenschutz</a>
          und <a href="mailto:impressum@verband.example.de">Impressum</a>.</p>
          <table>
            <tr><td><a href="https://choir1.example.de">Kammerchor Eins</a></td><td><a href="mailto:info@choir1.example.de">Mail</a></td></tr>
            <tr><td><a href="https://choir2.example.de">Kantorei Zwei</a></td><td><a href="mailto:kantor@choir2.example.de">Mail</a></td></tr>
            <tr><td>Vokalensemble Drei</td><td>leitung@choir3.example.de</td></tr>
            <tr><td>Bach-Chor Vier</td><td>vorstand@choir4.example.de</td></tr>
            <tr><td>Oratorienchor Fünf</td><td>post@choir5.example.de</td></tr>
            <tr><td>Madrigalchor Sechs</td><td>chor@choir6.example.de</td></tr>
          </table>
          <img src="logo@2x.png" alt="logo">
        </body></html>
        """

        def fake_fetch(url, _timeout):
            return 200, url, "text/html; charset=utf-8", html_doc

        res = probe_directory_url("https://verband.example.de/mitglieder", fetcher=fake_fetch)
        self.assertEqual(res["http_status"], 200)
        self.assertEqual(res["verdict"], "HIGH_YIELD_EMAILS")
        self.assertEqual(res["emails_found"], 6)
        self.assertEqual(res["table_rows"], 6)
        self.assertNotIn("verband.example.de", res["sample_domains"])

    def test_probe_umbrella_directory(self):
        links = "\n".join(
            f'<li><a href="/landesverband-{i}/chorkarte">Landesverband {i}</a></li>'
            for i in range(1, 9)
        )
        html_doc = (
            "<html><head><title>Bundesverband Chöre</title></head><body>"
            "<p>Bundesweiter Dachverband mit sieben regionalen Landesverbänden und Chorkarte.</p>"
            f"<ul>{links}</ul>"
            "<p>Geschäftsstelle: office@bundesverband.example.de</p>"
            "</body></html>"
        )

        def fake_fetch(url, _timeout):
            return 200, url, "text/html", html_doc

        res = probe_directory_url("https://bundesverband.example.de/", fetcher=fake_fetch)
        self.assertEqual(res["verdict"], "UMBRELLA_DIRECTORY")
        self.assertEqual(res["emails_found"], 1)
        self.assertEqual(res["directory_links_count"], 8)

    def test_probe_detects_cloudflare_and_http_errors(self):
        def cf_fetch(url, _timeout):
            return 403, url, "text/html", "<html><title>Just a moment...</title><body>cf-chl-bypass</body></html>"

        res_cf = probe_directory_url("https://blocked.example.org/", fetcher=cf_fetch)
        self.assertEqual(res_cf["verdict"], "BLOCKED_OR_JS")

        def err_fetch(url, _timeout):
            return 404, url, "text/html", "Not Found"

        res_err = probe_directory_url("https://missing.example.org/", fetcher=err_fetch)
        self.assertEqual(res_err["verdict"], "ERROR")


class TestDirectoryHarvestAndIntegration(unittest.TestCase):
    def test_harvest_extracts_rows_and_follows_subpages(self):
        root_html = """
        <html><body>
          <p>Übersicht regionaler Chöre und Kantoreien mit Verzeichnis.</p>
          <ul>
            <li><a href="/region-a/choere">Chöre Region A</a> · info@alpha-choir.example.de · Tel +49 30 111222</li>
            <li><a href="/region-b/choere">Chöre Region B</a></li>
          </ul>
          <p>Datenschutz: datenschutz@portal.example.de</p>
        </body></html>
        """
        sub_a = """
        <html><body>
          <ul>
            <li><a href="https://beta.example.de">Beta Kantorei</a> — leitung@beta.example.de</li>
          </ul>
        </body></html>
        """
        sub_b = """
        <html><body>
          <table>
            <tr><td>Gamma Chor</td><td>post@gamma.example.de</td><td>+49 89 333444</td></tr>
          </table>
        </body></html>
        """
        pages = {
            "https://portal.example.de/verzeichnis": root_html,
            "https://portal.example.de/region-a/choere": sub_a,
            "https://portal.example.de/region-b/choere": sub_b,
        }

        def fake_fetch(url, _timeout):
            return 200, url, "text/html", pages[url]

        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "harvests"
            res = harvest_directory_url(
                "https://portal.example.de/verzeichnis",
                region="Bayern",
                country="DE",
                kind="Kind/Choir-Kantorei",
                provenance="Src/Harvest-VDKC-Bayern",
                domain="main",
                language="DE",
                follow_links=2,
                pace_seconds=0,
                out_dir=out_dir,
                fetcher=fake_fetch,
            )
            self.assertEqual(res["pages_fetched"], 3)
            self.assertEqual(res["rows_extracted"], 3)

            csv_p = Path(res["csv_path"])
            self.assertTrue(csv_p.is_file())
            with csv_p.open("r", encoding="utf-8") as fh:
                rows = list(csv.DictReader(fh))
            emails = {r["email"] for r in rows}
            self.assertEqual(
                emails,
                {"info@alpha-choir.example.de", "leitung@beta.example.de", "post@gamma.example.de"},
            )
            self.assertNotIn("datenschutz@portal.example.de", emails)

    def test_harvest_firewall_rejects_cross_domain_provenance(self):
        with self.assertRaises(ValueError):
            harvest_directory_url(
                "https://portal.example.de/",
                region="Bayern",
                country="DE",
                kind="Kind/Promoter-Curator",
                provenance="Src/Aperto-Venues",
                domain="bteb",
                fetcher=lambda u, _t: (200, u, "text/html", "<html></html>"),
            )

    def test_stage_all_sources_loads_only_approved_harvests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            empty_dir = root / "empty"
            empty_dir.mkdir()
            gm_db = root / "gm.sqlite"
            con = sqlite3.connect(str(gm_db))
            con.executescript(
                """
                CREATE TABLE messages (msg_id TEXT PRIMARY KEY, source_pass TEXT, internal_ts INTEGER, from_raw TEXT, to_raw TEXT, cc_raw TEXT, reply_to_raw TEXT, subject TEXT);
                CREATE TABLE homeoffice_contacts (
                    uid TEXT PRIMARY KEY, email TEXT UNIQUE, name TEXT, role_title TEXT, organization TEXT,
                    city_country TEXT, project_scope TEXT, bucket TEXT, relationship TEXT, acoustic_tier TEXT,
                    roster_fit TEXT, language TEXT, warmth_tier TEXT, sent_count INTEGER, recv_count INTEGER,
                    first_year INTEGER, last_year INTEGER, works_and_places TEXT, sample_subjects TEXT
                );
                """
            )
            con.commit()
            con.close()

            harvests_dir = root / "harvests"
            approved_dir = harvests_dir / "approved"
            approved_dir.mkdir(parents=True)

            # Unapproved CSV in harvests/ root MUST be ignored
            (harvests_dir / "unapproved.csv").write_text(
                "domain,provenance,kind,name,organization,email,extra_emails,phone,city_region,country,language,website,source_url,harvested_at\n"
                "main,Src/Harvest-Test,Kind/Choir-Kantorei,Ignored Choir,Ignored Choir,ignored@example.de,,,,DE,DE,https://ignored.example.de,https://ignored.example.de,2026-12-15\n",
                encoding="utf-8",
            )
            # Approved CSV in harvests/approved/ MUST be staged
            (approved_dir / "approved.csv").write_text(
                "domain,provenance,kind,name,organization,email,extra_emails,phone,city_region,country,language,website,source_url,harvested_at\n"
                "main,Src/Harvest-Test,Kind/Choir-Kantorei,Approved Choir,Approved Choir,approved@example.de,,,,DE,DE,https://approved.example.de,https://approved.example.de,2026-12-15\n",
                encoding="utf-8",
            )

            obs = load_approved_harvests(harvests_dir)
            self.assertEqual(len(obs), 1)
            self.assertEqual(obs[0].primary_email, "approved@example.de")

            res = stage_all_sources(
                aperto_dir=empty_dir,
                bteb_dir=empty_dir,
                gmail_15y_db=gm_db,
                bteb_mail_db=root / "none.sqlite",
                harvests_dir=harvests_dir,
                agenda_db=root / "agenda.sqlite",
                report_path=root / "report.md",
            )
            self.assertEqual(res["stats"]["staged_total"], 1)
            self.assertIn("Src/Harvest-Test", res["stats"]["by_label"])


if __name__ == "__main__":
    unittest.main()
