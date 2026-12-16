"""Offline unit tests for homeoffice.gcontacts (strictly synthetic, zero PII)."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from homeoffice.gcontacts import (
    BTEB_LABELS,
    CREATE_BATCH_SIZE,
    HO_SYNC_END,
    HO_SYNC_START,
    KIND_CHOIR,
    KIND_MUSICIAN,
    KIND_PAST_HOST,
    KIND_PROMOTER,
    LABEL_BTEB,
    MAIN_SRC_LABELS,
    MASTER_GROUP,
    REQUIRED_CONTACTS_SCOPE,
    SRC_APERTO_CHOERE,
    SRC_APERTO_VENUES,
    SRC_BTEB_CRM,
    SRC_BTEB_MAIL,
    SRC_GMAIL_NETWORK,
    ContactObservation,
    assert_firewall,
    build_person_payload,
    build_staged_contacts,
    extract_emails,
    merge_ho_notes,
    merge_user_defined,
    rollback_created,
    save_staged_contacts,
    stage_all_sources,
    sync_to_google,
)


class TestGContactsHelpers(unittest.TestCase):
    def test_extract_emails_normalizes_and_skips_verify(self):
        raw = "Primary@Example.ORG, [VERIFY direct contact]; Second.Person@Example.DE"
        self.assertEqual(
            extract_emails(raw),
            ["primary@example.org", "second.person@example.de"],
        )
        self.assertEqual(extract_emails("[VERIFY] via parish office"), [])

    def test_merge_ho_notes_preserves_manual_text_and_is_idempotent(self):
        block1 = f"{HO_SYNC_START}\nDomain: MAIN\nKind: Kind/Promoter-Curator\n{HO_SYNC_END}"
        block2 = f"{HO_SYNC_START}\nDomain: MAIN\nKind: Kind/Past-Host\n{HO_SYNC_END}"

        self.assertEqual(merge_ho_notes("", block1), block1)

        existing = "Met after festival concert in May.\nPrefers phone calls."
        merged = merge_ho_notes(existing, block1)
        self.assertTrue(merged.startswith(existing))
        self.assertIn(block1, merged)

        # Updating again replaces only the delimited block and keeps trailing manual notes
        with_trailing = f"{merged}\n\nFollow up in January."
        updated = merge_ho_notes(with_trailing, block2)
        self.assertIn("Met after festival concert in May.", updated)
        self.assertIn("Follow up in January.", updated)
        self.assertIn(block2, updated)
        self.assertNotIn("Kind/Promoter-Curator", updated)
        self.assertEqual(updated.count(HO_SYNC_START), 1)

    def test_merge_user_defined_preserves_custom_and_updates_ho(self):
        existing = [
            {"key": "PersonalNote", "value": "Friend from conservatory"},
            {"key": "HO:Warmth", "value": "Old"},
        ]
        merged = merge_user_defined(existing, {"HO:Warmth": "Warm", "HO:Language": "DE"})
        by_key = {x["key"]: x["value"] for x in merged}
        self.assertEqual(by_key["PersonalNote"], "Friend from conservatory")
        self.assertEqual(by_key["HO:Warmth"], "Warm")
        self.assertEqual(by_key["HO:Language"], "DE")


class TestStagingAndFirewall(unittest.TestCase):
    def test_dedup_within_main_merges_aperto_and_gmail(self):
        obs = [
            ContactObservation(
                domain="main",
                primary_email="curator@venue-example.org",
                display_name="Example Festival",
                organization="Example Festival",
                city_region="Bologna, Emilia-Romagna",
                country="IT",
                website="https://venue-example.org",
                source_label=SRC_APERTO_VENUES,
                kind_labels=[KIND_PROMOTER],
                warmth="Verified",
                language="IT",
                roster_fit="Soloist A",
                status="Verified",
                details="Public festival listing",
            ),
            ContactObservation(
                domain="main",
                primary_email="curator@venue-example.org",
                display_name="Alex Example Curator",
                organization="Example Festival",
                source_label=SRC_GMAIL_NETWORK,
                kind_labels=[KIND_PAST_HOST],
                warmth="A+ — Past Host",
                language="IT",
                sent_count=4,
                recv_count=3,
                first_year=2021,
                last_year=2025,
                last_interaction_date="2025-11-10",
                last_subject="Autumn recital dates",
                details="Rel: Past Host",
            ),
        ]
        staged, stats = build_staged_contacts(obs)
        self.assertEqual(len(staged), 1)
        self.assertEqual(stats["multi_source_merges"], 1)
        c = staged[0]
        self.assertEqual(c.display_name, "Example Festival")
        self.assertIn(MASTER_GROUP, c.labels)
        self.assertIn(SRC_APERTO_VENUES, c.labels)
        self.assertIn(SRC_GMAIL_NETWORK, c.labels)
        self.assertIn(KIND_PROMOTER, c.labels)
        self.assertIn(KIND_PAST_HOST, c.labels)
        self.assertEqual(c.sent_count, 4)
        self.assertEqual(c.last_interaction_date, "2025-11-10")

    def test_hard_firewall_separates_shared_email_between_aperto_and_bteb(self):
        shared_email = "info@shared-festival-example.org"
        obs = [
            ContactObservation(
                domain="main",
                primary_email=shared_email,
                display_name="Shared Festival",
                organization="Shared Festival",
                source_label=SRC_APERTO_VENUES,
                kind_labels=[KIND_PROMOTER],
                language="IT",
            ),
            ContactObservation(
                domain="bteb",
                primary_email=shared_email,
                display_name="Shared Festival",
                organization="Shared Festival",
                source_label=SRC_BTEB_CRM,
                extra_labels=[LABEL_BTEB],
                kind_labels=[KIND_PROMOTER],
                language="IT",
            ),
        ]
        staged, stats = build_staged_contacts(obs)
        assert_firewall(staged)
        self.assertEqual(len(staged), 2)
        self.assertEqual(stats["firewall_overlap_count"], 1)
        self.assertEqual(stats["firewall_overlaps"], [shared_email])

        by_domain = {c.domain: c for c in staged}
        self.assertFalse(set(by_domain["main"].labels) & BTEB_LABELS)
        self.assertFalse(set(by_domain["bteb"].labels) & MAIN_SRC_LABELS)
        self.assertIn(LABEL_BTEB, by_domain["bteb"].labels)
        self.assertTrue(by_domain["bteb"].display_name.endswith("[BTEB]"))

    def test_stage_all_sources_synthetic_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ap = root / "aperto"
            bt = root / "bteb"
            ap.mkdir()
            bt.mkdir()

            (ap / "choere_deutschland.py").write_text(
                "CHOERE_ROWS = [\n"
                "  ('Example Choir', 'Bonn', 'NRW', 'Kammerchor', 'choir@example.de', 'Director One', '', '0123', 'Church', 'Solo', 'Continuo', 'Verified', 'Note', 'https://choir.example.de'),\n"
                "]\n",
                encoding="utf-8",
            )
            (ap / "build_agency_crm.py").write_text(
                "from openpyxl import Workbook\n"
                "ST_VERIFIED = 'Verified'\n"
                "EXTRA_VENUES = {'02_BERLIN': [['Hall Example', 'Berlin / DE', 'Hall', 'Chamber', 'Curator', 'hall@example.de', '6m', 'Solo', 'Prog', ST_VERIFIED, 'DE', 'Note', 'https://hall.example.de', '2026-12-12']]}\n",
                encoding="utf-8",
            )
            (ap / "italy_venues.py").write_text(
                "ITALY_ROWS = [\n"
                "  ('Italy Fest', 'Modena', 'Emilia-Romagna', 'IT', '40 km', 'Church', 'Organ', 'Dir', '[VERIFY]', 'Fall', 'Solo', 'Prog', 'Needs Verification', 'IT', 'Notes', 'https://it.example.org', 'note'),\n"
                "]\n"
                "CONTACT_UPDATES = {}\n",
                encoding="utf-8",
            )
            (bt / "build_crm.py").write_text(
                "from openpyxl import Workbook\n"
                "STATUS_WARM = 'Bestandskontakt / Warm'\n"
                "DATA = {'01_BERLIN': [['BTEB Church', 'Berlin / DE', 'Church', 'Kantor', 'kantor@example.de', 'Q1', 'In Dulci Jubilo', 'Klein', STATUS_WARM, 'Sprache: DE.', 'https://church.example.de', '2026-12-11']]}\n",
                encoding="utf-8",
            )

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
                INSERT INTO messages VALUES ('m1', 'p1', 1735689600, 'Friend <friend@example.org>', 'owner@example.com', '', '', 'Concert invite');
                INSERT INTO homeoffice_contacts VALUES ('u1', 'friend@example.org', 'Friend Example', '', '', 'Berlin, DE', 'aperto', 'NEWSLETTER', 'Audience / Cultural Supporter', '', '', 'DE', 'A — Strong Warm', 2, 2, 2022, 2025, '', 'Concert invite');
                """
            )
            con.commit()
            con.close()

            bm_db = root / "bm.sqlite"
            con2 = sqlite3.connect(str(bm_db))
            con2.executescript(
                """
                CREATE TABLE messages (id INTEGER PRIMARY KEY, folder TEXT, date TEXT, from_addr TEXT, to_addr TEXT, subject TEXT);
                INSERT INTO messages VALUES (1, 'INBOX', '2026-11-05T10:00:00+01:00', 'Festival Office <office@bteb-fest.example.de>', 'management@bteb.de', 'Anfrage 2027');
                INSERT INTO messages VALUES (2, 'Sent', '2026-11-06T11:00:00+01:00', 'management@bteb.de', 'Festival Office <office@bteb-fest.example.de>', 'Re: Anfrage 2027');
                INSERT INTO messages VALUES (3, 'INBOX', '2026-11-07T11:00:00+01:00', 'noreply@automated.example.com', 'management@bteb.de', 'Automated');
                """
            )
            con2.commit()
            con2.close()

            ag_db = root / "agenda.sqlite"
            rep = root / "report.md"
            res = stage_all_sources(
                {"mail": {"self_emails": ["owner@example.com"]}},
                aperto_dir=ap,
                bteb_dir=bt,
                gmail_15y_db=gm_db,
                bteb_mail_db=bm_db,
                agenda_db=ag_db,
                report_path=rep,
            )
            st = res["stats"]
            self.assertEqual(st["staged_total"], 6)
            self.assertEqual(st["by_domain"], {"main": 4, "bteb": 2})
            self.assertEqual(st["without_email"], 1)  # Italy Fest without email
            self.assertEqual(st["by_label"][KIND_CHOIR], 1)
            self.assertTrue(rep.is_file())


class TestMockedGoogleSync(unittest.TestCase):
    def _make_staged(self, idx: int, domain: str = "main", email: str | None = None) -> ContactObservation:
        em = email or f"person{idx}@example.org"
        return ContactObservation(
            domain=domain,
            primary_email=em,
            display_name=f"Person {idx}",
            organization=f"Org {idx}",
            source_label=SRC_GMAIL_NETWORK if domain == "main" else SRC_BTEB_CRM,
            extra_labels=[] if domain == "main" else [LABEL_BTEB],
            kind_labels=[KIND_MUSICIAN],
            language="EN",
        )

    def test_sequential_batch_sync_idempotent_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            ag_db = Path(tmp) / "agenda.sqlite"
            obs = [self._make_staged(i) for i in range(CREATE_BATCH_SIZE + 5)]  # 55 contacts -> 2 create batches
            # Add one contact matching an existing Google Contact (non-destructive merge test)
            existing_email = "existing@example.org"
            obs.append(self._make_staged(999, email=existing_email))
            staged, stats = build_staged_contacts(obs)
            save_staged_contacts(ag_db, staged, stats)

            fake_google_groups: dict[str, dict] = {}
            fake_google_people: dict[str, dict] = {
                "people/existing_1": {
                    "resourceName": "people/existing_1",
                    "etag": "etag-orig-1",
                    "names": [{"givenName": "Manual Existing Name"}],
                    "emailAddresses": [{"value": existing_email, "type": "home"}],
                    "phoneNumbers": [{"value": "+49 30 999999", "type": "mobile"}],
                    "biographies": [{"value": "Personal phone note"}],
                    "userDefined": [{"key": "PersonalTag", "value": "KeepMe"}],
                    "memberships": [],
                }
            }
            calls: list[tuple[str, ...]] = []
            seq_id = {"n": 0, "g": 0}

            def fake_runner(args, _gws_bin=None):
                calls.append(tuple(args[:4]))
                if args[:2] == ["auth", "status"]:
                    return {"scopes": [REQUIRED_CONTACTS_SCOPE]}
                if args[:3] == ["people", "contactGroups", "list"]:
                    return {"contactGroups": list(fake_google_groups.values())}
                if args[:3] == ["people", "contactGroups", "create"]:
                    body = json.loads(args[args.index("--json") + 1])
                    seq_id["g"] += 1
                    rn = f"contactGroups/g{seq_id['g']}"
                    grp = {"resourceName": rn, "name": body["contactGroup"]["name"]}
                    fake_google_groups[rn] = grp
                    return grp
                if args[:4] == ["people", "people", "connections", "list"]:
                    return {"connections": list(fake_google_people.values())}
                if args[:3] == ["people", "people", "batchCreateContacts"]:
                    body = json.loads(args[args.index("--json") + 1])
                    self.assertLessEqual(len(body["contacts"]), CREATE_BATCH_SIZE)
                    created = []
                    for item in body["contacts"]:
                        seq_id["n"] += 1
                        rn = f"people/new_{seq_id['n']}"
                        p = dict(item["contactPerson"])
                        p["resourceName"] = rn
                        p["etag"] = f"etag-new-{seq_id['n']}"
                        p["memberships"] = []
                        fake_google_people[rn] = p
                        created.append({"person": p})
                    return {"createdPeople": created}
                if args[:3] == ["people", "people", "batchUpdateContacts"]:
                    body = json.loads(args[args.index("--json") + 1])
                    upd_res = {}
                    for rn, p in body["contacts"].items():
                        self.assertEqual(p["etag"], "etag-orig-1")
                        # Non-destructive checks:
                        self.assertEqual(p["names"][0]["givenName"], "Manual Existing Name")
                        self.assertEqual(p["phoneNumbers"][0]["value"], "+49 30 999999")
                        bio = p["biographies"][0]["value"]
                        self.assertIn("Personal phone note", bio)
                        self.assertIn(HO_SYNC_START, bio)
                        ud_keys = {x["key"]: x["value"] for x in p["userDefined"]}
                        self.assertEqual(ud_keys["PersonalTag"], "KeepMe")
                        self.assertIn("HO:Provenance", ud_keys)
                        p["resourceName"] = rn
                        p["etag"] = "etag-updated-1"
                        fake_google_people[rn] = p
                        upd_res[rn] = {"person": p}
                    return {"updateResult": upd_res}
                if args[:4] == ["people", "contactGroups", "members", "modify"]:
                    params = json.loads(args[args.index("--params") + 1])
                    body = json.loads(args[args.index("--json") + 1])
                    grp_rn = params["resourceName"]
                    for rn in body.get("resourceNamesToAdd") or []:
                        fake_google_people[rn].setdefault("memberships", []).append(
                            {"contactGroupMembership": {"contactGroupResourceName": grp_rn}}
                        )
                    return {}
                if args[:3] == ["people", "people", "batchDeleteContacts"]:
                    body = json.loads(args[args.index("--json") + 1])
                    for rn in body["resourceNames"]:
                        fake_google_people.pop(rn, None)
                    return {}
                raise AssertionError(f"Unexpected gws call: {args}")

            # 1. Dry-run makes zero mutations
            dry = sync_to_google(ag_db, dry_run=True, runner=fake_runner, pace_seconds=0)
            self.assertEqual(dry["contacts_to_create"], 55)
            self.assertEqual(dry["contacts_to_update"], 1)
            self.assertEqual(len(fake_google_people), 1)

            # 2. Live sync creates 55 in 2 batches and updates 1
            res = sync_to_google(ag_db, dry_run=False, runner=fake_runner, pace_seconds=0)
            self.assertEqual(res["contacts_created"], 55)
            self.assertEqual(res["contacts_updated"], 1)
            self.assertEqual(len(fake_google_people), 56)
            create_calls = [c for c in calls if c[:3] == ("people", "people", "batchCreateContacts")]
            self.assertEqual(len(create_calls), 2)

            # 3. Second run is 100% idempotent (0 creates, 0 updates)
            res2 = sync_to_google(ag_db, dry_run=False, runner=fake_runner, pace_seconds=0)
            self.assertEqual(res2["contacts_created"], 0)
            self.assertEqual(res2["contacts_updated"], 0)
            self.assertEqual(res2["unchanged_skipped"], 56)

            # 4. Rollback deletes ONLY the 55 created contacts, preserving people/existing_1
            rb = rollback_created(ag_db, dry_run=False, runner=fake_runner, pace_seconds=0)
            self.assertEqual(rb["deleted"], 55)
            self.assertEqual(list(fake_google_people.keys()), ["people/existing_1"])

    def test_sync_fails_fast_without_contacts_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            ag_db = Path(tmp) / "agenda.sqlite"
            staged, stats = build_staged_contacts([self._make_staged(1)])
            save_staged_contacts(ag_db, staged, stats)

            def no_scope_runner(args, _gws_bin=None):
                return {"scopes": ["https://www.googleapis.com/auth/drive"]}

            with self.assertRaises(PermissionError) as ctx:
                sync_to_google(ag_db, dry_run=True, runner=no_scope_runner)
            self.assertIn("gws auth login", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
