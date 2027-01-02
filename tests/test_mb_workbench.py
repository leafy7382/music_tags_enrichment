"""Comprehensive offline unit & integration tests for the MusicBrainz Workbench."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
import tempfile
import threading
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

from mb_style import format_classical_csg, format_english_title_case, format_title, lint_title

HAS_REQUESTS = importlib.util.find_spec("requests") is not None
if HAS_REQUESTS:
    import requests

    from mb_client import (
        MB_NO_LABEL_MBID,
        MBClient,
        extract_mbid,
        normalize_barcode,
        normalize_isrc,
    )
    from mb_local import extract_work_part_drafts, guess_work_type
    from mb_seeding import (
        build_discid_attach_url,
        build_label_create_url,
        build_release_add_fields,
        build_work_create_url,
        render_release_add_html,
        validate_release_draft_preflight,
    )
    from mb_workbench import WorkbenchApp, is_allowed_origin, make_handler
    from mb_workbench_store import WorkbenchStore


class TestMBStyleEngine(unittest.TestCase):
    def test_classical_csg_fixes_guess_case_mangling(self) -> None:
        raw = "Symphony No. 5 In C Minor, Op. 67: I. Allegro Con Brio"
        res = format_title(raw, mode="classical_csg")
        self.assertEqual(res.formatted, "Symphony no. 5 in C minor, op. 67: I. Allegro con brio")
        codes = {i.code for i in res.issues}
        self.assertIn("OPUS_CASING", codes)
        self.assertIn("NO_CASING", codes)
        self.assertIn("KEY_CASING", codes)
        self.assertIn("TEMPO_TITLE_CASED", codes)

    def test_classical_csg_all_caps_repair_and_tempo_sentence_case(self) -> None:
        raw = "SONATA NO. 14 IN C-SHARP MINOR, OP. 27 NO. 2: III. PRESTO AGITATO"
        res = format_title(raw, mode="classical_csg")
        self.assertEqual(res.formatted, "Sonata no. 14 in C-sharp minor, op. 27 no. 2: III. Presto agitato")
        self.assertTrue(any(i.code == "ALL_CAPS" and i.severity == "blocker" for i in res.issues))

    def test_classical_csg_preserves_catalog_prefixes_and_multi_tempo_dashes(self) -> None:
        self.assertEqual(
            format_classical_csg("cello suite no. 1 in g major, bwv 1007: i. prélude"),
            "Cello Suite no. 1 in G major, BWV 1007: I. Prélude",
        )
        self.assertEqual(
            format_classical_csg("II. Adagio Molto E Cantabile – Allegro Ma Non Troppo"),
            "II. Adagio molto e cantabile – Allegro ma non troppo",
        )
        self.assertEqual(
            format_classical_csg("String Quartet In E-Flat Major, Hob. III:38"),
            "String Quartet in E-flat major, Hob. III:38",
        )

    def test_classical_csg_composer_prefix_dash_movement_and_space_flat(self) -> None:
        raw = "Piotr Ilyich Tchaikovsky: Piano Concerto No. 1 in B flat minor, Op. 23 - 1. Allegro non troppo e molto maestoso - Allegro con spirito"
        self.assertEqual(
            format_classical_csg(raw),
            "Piotr Ilyich Tchaikovsky: Piano Concerto no. 1 in B-flat minor, op. 23 - 1. Allegro non troppo e molto maestoso - Allegro con spirito",
        )
        raw2 = "Sergey Vassilievich Rachmaninoff: Piano Concerto No. 3 in D minor, Op. 30 - 3. Finale (Alla breve)"
        self.assertEqual(
            format_classical_csg(raw2),
            "Sergey Vassilievich Rachmaninoff: Piano Concerto no. 3 in D minor, op. 30 - 3. Finale (Alla breve)",
        )

    def test_english_title_case_minor_words_and_breaks(self) -> None:
        self.assertEqual(
            format_english_title_case("a night at the opera: the march of the black queen"),
            "A Night at the Opera: The March of the Black Queen",
        )
        self.assertEqual(
            format_english_title_case("LIVE AT THE VILLAGE VANGUARD"),
            "Live at the Village Vanguard",
        )

    def test_lint_unbalanced_brackets_and_double_parens(self) -> None:
        issues = lint_title("Concerto ((Remastered)", mode="classical_csg")
        codes = {i.code for i in issues}
        self.assertIn("DOUBLE_PARENS", codes)
        self.assertIn("UNBALANCED_BRACKETS", codes)

    def test_preserve_mode_leaves_text_untouched(self) -> None:
        raw = "e.e. cummings (LIVE)"
        res = format_title(raw, mode="preserve")
        self.assertEqual(res.formatted, raw)
        self.assertFalse(res.changed)


@unittest.skipUnless(HAS_REQUESTS, "requests not installed (optional for mb_workbench.py)")
class TestMBSeedingAndPreflight(unittest.TestCase):
    def test_release_add_binds_label_mbid_and_avoids_stuck_label(self) -> None:
        draft = {
            "title": "Beethoven: Symphonies Nos. 5 & 7",
            "date": "1975-03-01",
            "country": "DE",
            "status": "Official",
            "primary_type": "Album",
            "barcode": "0028944740028",
            "labels": [
                {
                    "mbid": "5a584032-dcef-41bb-9f8b-19540116fb1c",
                    "name": "Deutsche Grammophon",
                    "catalog_number": "447 400-2",
                }
            ],
            "artist_credits": [
                {
                    "mbid": "1f9df192-a621-4f54-8850-2c5373b0eac9",
                    "name": "Ludwig van Beethoven",
                    "join_phrase": "; ",
                },
                {
                    "mbid": "d207764f-6642-4847-b5b3-7552647e0f90",
                    "name": "Carlos Kleiber",
                    "join_phrase": "",
                },
            ],
            "media": [
                {
                    "format": "CD",
                    "title": "",
                    "tracks": [
                        {
                            "number": "1",
                            "title": "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
                            "length_ms": 442000,
                            "recording_mbid": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                        }
                    ],
                }
            ],
            "edit_note": "Test seed",
        }
        warnings = validate_release_draft_preflight(draft)
        self.assertEqual(warnings, [])

        fields = dict(build_release_add_fields(draft))
        self.assertEqual(fields["labels.0.mbid"], "5a584032-dcef-41bb-9f8b-19540116fb1c")
        self.assertNotIn("labels.0.name", fields)
        self.assertEqual(fields["labels.0.catalog_number"], "447 400-2")
        self.assertEqual(fields["artist_credit.names.0.mbid"], "1f9df192-a621-4f54-8850-2c5373b0eac9")
        self.assertEqual(fields["artist_credit.names.0.join_phrase"], "; ")
        self.assertEqual(fields["mediums.0.track.0.recording"], "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
        self.assertEqual(fields["events.0.date.year"], "1975")
        self.assertEqual(fields["events.0.date.month"], "03")

        html_doc = render_release_add_html(draft, auto_submit=True)
        self.assertIn('action="https://musicbrainz.org/release/add"', html_doc)
        self.assertIn('name="labels.0.mbid"', html_doc)

    def test_preflight_flags_unbound_label_as_blocker(self) -> None:
        draft = {
            "title": "Unbound Label Test",
            "labels": [{"mbid": None, "name": "Decca", "catalog_number": "414 274-2"}],
            "artist_credits": [{"mbid": None, "name": "Georg Solti"}],
            "media": [{"format": "CD", "tracks": [{"position": 1, "title": "Track 1"}]}],
        }
        warnings = validate_release_draft_preflight(draft)
        blockers = [w for w in warnings if w["severity"] == "blocker"]
        self.assertTrue(any(b["field"] == "labels.0" for b in blockers))

    def test_work_create_seeding_includes_composer_and_backward_part_of(self) -> None:
        url = build_work_create_url({
            "title": "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
            "composer_mbid": "1f9df192-a621-4f54-8850-2c5373b0eac9",
            "parent_mbid": "11111111-2222-3333-4444-555555555555",
            "edit_note": "Part 1",
        })
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/work/create")
        self.assertEqual(qs["rels.0.target"], ["1f9df192-a621-4f54-8850-2c5373b0eac9"])
        self.assertEqual(qs["rels.0.type"], ["168"])
        self.assertEqual(qs["rels.1.target"], ["11111111-2222-3333-4444-555555555555"])
        self.assertEqual(qs["rels.1.type"], ["281"])
        self.assertEqual(qs["rels.1.backward"], ["1"])

    def test_label_create_and_discid_urls(self) -> None:
        lu = build_label_create_url("New Label", label_code="LC-00173", disambiguation="Classical")
        self.assertIn("edit-label.label_code=173", lu)
        du = build_discid_attach_url("Xk35_g896", tracks=8)
        self.assertIn("/cdtoc/attach?", du)
        self.assertIn("id=Xk35_g896", du)


@unittest.skipUnless(HAS_REQUESTS, "requests not installed (optional for mb_workbench.py)")
class TestMBClientOfflineAndXML(unittest.TestCase):
    def test_xml_isrc_and_barcode_builders(self) -> None:
        isrc_xml = MBClient.build_isrc_submission_xml({
            "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee": ["DE-F05-75-00101"],
        })
        self.assertIn('id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"', isrc_xml)
        self.assertIn('id="DEF057500101"', isrc_xml)

        bc_xml = MBClient.build_barcode_submission_xml({
            "11111111-2222-3333-4444-555555555555": "00289 486740 50",
        })
        self.assertIn("<barcode>0028948674050</barcode>", bc_xml)

        self.assertEqual(normalize_isrc("de-f05-75-00101"), "DEF057500101")
        self.assertEqual(normalize_barcode("00289-486740-50"), "0028948674050")
        self.assertEqual(
            extract_mbid("https://musicbrainz.org/work/11111111-2222-3333-4444-555555555555/edit"),
            "11111111-2222-3333-4444-555555555555",
        )

    def test_recording_safety_and_work_tree_matching(self) -> None:
        mock_sess = MagicMock()

        def fake_get(url: str, headers=None, timeout=None):
            resp = MagicMock()
            resp.status_code = 200
            if "/recording/aaaaaaaa-" in url:
                payload = {
                    "id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                    "title": "Track A",
                    "releases": [
                        {"id": "11111111-2222-3333-4444-555555555555", "title": "This Release"},
                        {"id": "99999999-2222-3333-4444-555555555555", "title": "Compilation"},
                    ],
                }
            elif "/work/?" in url:
                payload = {
                    "works": [
                        {
                            "id": "22222222-2222-3333-4444-555555555555",
                            "title": "Symphony no. 5 in C minor, op. 67",
                            "type": "Symphony",
                            "score": 100,
                        }
                    ]
                }
            elif "/work/22222222-" in url:
                payload = {
                    "id": "22222222-2222-3333-4444-555555555555",
                    "title": "Symphony no. 5 in C minor, op. 67",
                    "type": "Symphony",
                    "relations": [
                        {
                            "target-type": "artist",
                            "type": "composer",
                            "artist": {"id": "1f9df192-a621-4f54-8850-2c5373b0eac9", "name": "Ludwig van Beethoven"},
                        },
                        {
                            "target-type": "work",
                            "type": "parts",
                            "direction": "forward",
                            "ordering-key": 1,
                            "attributes": ["movement"],
                            "work": {
                                "id": "33333333-2222-3333-4444-555555555555",
                                "title": "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
                            },
                        },
                        {
                            "target-type": "work",
                            "type": "parts",
                            "direction": "forward",
                            "ordering-key": 2,
                            "attributes": ["movement"],
                            "work": {
                                "id": "44444444-2222-3333-4444-555555555555",
                                "title": "Symphony no. 5 in C minor, op. 67: II. Andante con moto",
                            },
                        },
                    ],
                }
            else:
                payload = {}
            resp.text = json.dumps(payload)
            return resp

        mock_sess.get.side_effect = fake_get
        with tempfile.TemporaryDirectory() as tmp:
            client = MBClient(cache_db=Path(tmp) / "cache.db", min_interval_sec=0.0, session=mock_sess)
            safety = client.check_recording_safety(
                "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
                current_release_mbid="11111111-2222-3333-4444-555555555555",
            )
            self.assertFalse(safety["safe_to_sync_recording_title"])
            self.assertEqual(safety["other_release_count"], 1)

            matches = client.match_work_tree_candidates(
                "Symphony no. 5 in C minor, op. 67",
                composer_name="Beethoven",
                part_titles=["I. Allegro con brio", "II. Andante con moto"],
            )
            self.assertEqual(len(matches), 1)
            self.assertEqual(len(matches[0]["parts"]), 2)
            aligned = matches[0]["suggested_part_matches"]
            self.assertEqual(aligned[0]["matched_mbid"], "33333333-2222-3333-4444-555555555555")
            self.assertEqual(aligned[1]["matched_mbid"], "44444444-2222-3333-4444-555555555555")


@unittest.skipUnless(HAS_REQUESTS, "requests not installed (optional for mb_workbench.py)")
class TestWorkPartExtractionAndBridgeQueue(unittest.TestCase):
    def test_extract_work_part_tree_and_propagate_parent_mbid_capture(self) -> None:
        album_draft = {
            "title": "Beethoven: Symphony No. 5",
            "composers": ["Ludwig van Beethoven"],
            "conductors": ["Carlos Kleiber"],
            "media": [
                {
                    "position": 1,
                    "tracks": [
                        {
                            "disc": 1,
                            "position": 1,
                            "title": "Symphony No. 5 In C Minor, Op. 67: I. Allegro Con Brio",
                            "work": "Symphony No. 5 In C Minor, Op. 67",
                            "section": "",
                            "part": "I. Allegro Con Brio",
                            "recording_mbid": "aaaaaaaa-0000-0000-0000-000000000001",
                            "recording_date": "1974-03-01",
                            "recording_location": "Bürgerbräukeller, Munich",
                            "live": False,
                            "composers": ["Ludwig van Beethoven"],
                            "conductors": ["Carlos Kleiber"],
                            "artists": ["Wiener Philharmoniker"],
                        },
                        {
                            "disc": 1,
                            "position": 2,
                            "title": "Symphony No. 5 In C Minor, Op. 67: II. Andante Con Moto",
                            "work": "Symphony No. 5 In C Minor, Op. 67",
                            "section": "",
                            "part": "II. Andante Con Moto",
                            "recording_mbid": "aaaaaaaa-0000-0000-0000-000000000002",
                            "recording_date": "1974-03-01",
                            "recording_location": "Bürgerbräukeller, Munich",
                            "live": False,
                            "composers": ["Ludwig van Beethoven"],
                            "conductors": ["Carlos Kleiber"],
                            "artists": ["Wiener Philharmoniker"],
                        },
                    ],
                }
            ],
        }
        trees = extract_work_part_drafts(album_draft)
        self.assertEqual(len(trees), 1)
        wt = trees[0]
        self.assertEqual(wt["title"], "Symphony no. 5 in C minor, op. 67")
        self.assertEqual(wt["work_type"], "Symphony")
        self.assertEqual(len(wt["parts"]), 2)
        self.assertEqual(wt["parts"][0]["title"], "Symphony no. 5 in C minor, op. 67: I. Allegro con brio")
        self.assertEqual(guess_work_type("Piano Concerto No. 2"), "Concerto")

        # Enqueue in store and simulate userscript capturing newly created Parent Work MBID!
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkbenchStore(Path(tmp) / "wb.db")
            wt["composer_mbid"] = "1f9df192-a621-4f54-8850-2c5373b0eac9"
            album_draft["work_trees"] = trees
            saved = store.save_draft(album_draft)
            job = store.enqueue_work_part_tree(wt, draft_id=saved["draft_id"])
            self.assertEqual(len(job["payload"]["steps"]), 3)
            self.assertEqual(job["payload"]["steps"][0]["role"], "parent")

            # Capture Parent Work MBID
            parent_mbid = "11111111-aaaa-bbbb-cccc-000000000000"
            cap1 = store.record_capture(entity_type="work", mbid=parent_mbid, title=wt["title"], job_id=job["job_id"])
            self.assertEqual(cap1["job"]["status"], "in_progress")
            # Next step should be part_1 AND its seed_url MUST now contain composer + parent_mbid + backward=1!
            next_st = cap1["next_step"]
            self.assertIsNotNone(next_st)
            self.assertEqual(next_st["step_id"], "part_1")
            self.assertEqual(next_st["parent_mbid"], parent_mbid)
            self.assertIn(parent_mbid, next_st["seed_url"])
            self.assertIn("rels.0.type=168", next_st["seed_url"])
            self.assertIn("rels.1.type=281", next_st["seed_url"])
            self.assertIn("rels.1.backward=1", next_st["seed_url"])

            # Capture both children -> job becomes completed and draft is updated!
            p1_mbid = "11111111-aaaa-bbbb-cccc-000000000001"
            p2_mbid = "11111111-aaaa-bbbb-cccc-000000000002"
            store.record_capture(entity_type="work", mbid=p1_mbid, title="Part 1", job_id=job["job_id"])
            cap3 = store.record_capture(entity_type="work", mbid=p2_mbid, title="Part 2", job_id=job["job_id"])
            self.assertEqual(cap3["job"]["status"], "completed")
            self.assertIsNone(cap3["next_step"])

            reloaded = store.get_draft(saved["draft_id"])
            self.assertEqual(reloaded["work_trees"][0]["mbid"], parent_mbid)
            self.assertEqual(reloaded["work_trees"][0]["parts"][0]["mbid"], p1_mbid)
            self.assertEqual(reloaded["work_trees"][0]["parts"][1]["mbid"], p2_mbid)

    def test_label_create_capture_updates_draft_and_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = WorkbenchStore(Path(tmp) / "wb.db")
            saved = store.save_draft({
                "title": "Indie Classical Album",
                "labels": [{"mbid": None, "name": "Bespoke Classical Records", "catalog_number": "BCR-001"}],
            })
            ljob = store.enqueue_label_create("Bespoke Classical Records", draft_id=saved["draft_id"], label_index=0)
            new_lmbid = "99999999-aaaa-bbbb-cccc-1234567890ab"
            cap = store.record_capture(
                entity_type="label",
                mbid=new_lmbid,
                title="Bespoke Classical Records",
                job_id=ljob["job_id"],
            )
            self.assertEqual(cap["job"]["status"], "completed")
            cached = store.lookup_cached_entity("label", "Bespoke Classical Records")
            self.assertEqual(cached["mbid"], new_lmbid)
            reloaded = store.get_draft(saved["draft_id"])
            self.assertEqual(reloaded["labels"][0]["mbid"], new_lmbid)


@unittest.skipUnless(HAS_REQUESTS, "requests not installed (optional for mb_workbench.py)")
class TestAllowedOrigins(unittest.TestCase):
    def test_only_local_and_musicbrainz_origins_are_allowed(self) -> None:
        for origin in (
            "http://127.0.0.1:8781",
            "http://localhost",
            "http://localhost:8781",
            "https://musicbrainz.org",
            "https://beta.musicbrainz.org",
        ):
            self.assertTrue(is_allowed_origin(origin), origin)
        for origin in (
            "http://localhost.attacker.example",
            "http://127.0.0.1.attacker.example",
            "http://localhost:80@attacker.example",
            "https://musicbrainz.org.attacker.example",
            "http://[broken",
            "null",
        ):
            self.assertFalse(is_allowed_origin(origin), origin)


@unittest.skipUnless(HAS_REQUESTS, "requests not installed (optional for mb_workbench.py)")
class TestWorkbenchHTTPServer(unittest.TestCase):
    def test_http_endpoints_and_userscript_serving(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            # Minimal read-only test catalog DB
            cat_db = tdir / "music_catalog.db"
            conn = sqlite3.connect(cat_db)
            conn.executescript(
                """
                CREATE TABLE albums (
                    id INTEGER PRIMARY KEY, dir_path TEXT, release_group_key TEXT, is_podcast INTEGER DEFAULT 0,
                    track_count INTEGER, group_track_count INTEGER, local_album TEXT, local_albumartist TEXT,
                    local_artist TEXT, local_composer TEXT, local_date TEXT, local_genre TEXT,
                    local_label TEXT, local_catno TEXT, local_barcode TEXT,
                    embedded_mb_albumid TEXT, mb_release_id TEXT, mb_release_group_id TEXT, embedded_mb_discid TEXT
                );
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY, dir_path TEXT, rel_path TEXT, filename TEXT,
                    audio_format TEXT, duration_sec REAL, is_audio INTEGER DEFAULT 1
                );
                CREATE TABLE file_tags (
                    file_id INTEGER, normalized_key TEXT, value_text TEXT, is_foreign INTEGER DEFAULT 0, value_index INTEGER DEFAULT 0
                );
                INSERT INTO albums (id, dir_path, release_group_key, track_count, group_track_count,
                    local_album, local_albumartist, local_composer, local_date, local_genre, local_label, local_catno)
                VALUES (1, 'Beethoven/Sym5', 'beethoven_sym5', 1, 1,
                    'Symphony No. 5', 'Carlos Kleiber', 'Ludwig van Beethoven', '1975', 'Classical', 'Deutsche Grammophon', '447 400-2');
                INSERT INTO files (id, dir_path, rel_path, filename, audio_format, duration_sec)
                VALUES (10, 'Beethoven/Sym5', 'Beethoven/Sym5/01.flac', '01.flac', 'flac', 442.0);
                INSERT INTO file_tags (file_id, normalized_key, value_text) VALUES
                    (10, 'TITLE', 'SYMPHONY NO. 5 IN C MINOR, OP. 67: I. ALLEGRO CON BRIO'),
                    (10, 'WORK', 'Symphony No. 5 In C Minor, Op. 67'),
                    (10, 'PART', 'I. Allegro Con Brio'),
                    (10, 'TRACKNUMBER', '1'),
                    (10, 'LABEL', 'Deutsche Grammophon');
                """
            )
            conn.commit()
            conn.close()

            app = WorkbenchApp(
                catalog_db=cat_db,
                cache_db=tdir / "cache.db",
                workbench_db=tdir / "wb.db",
                token_file=tdir / "tokens.json",
            )
            server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(app))
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base = f"http://127.0.0.1:{port}"
            try:
                # 1. Status + Userscript + UI
                st = requests.get(f"{base}/api/status", timeout=5).json()
                self.assertTrue(st["ok"])
                self.assertGreaterEqual(st["cached_labels"], 2)

                us = requests.get(f"{base}/mb_workbench.user.js", timeout=5)
                self.assertEqual(us.status_code, 200)
                self.assertIn(f"http://127.0.0.1:{port}", us.text)
                self.assertIn("MB Workbench Companion", us.text)

                ui = requests.get(f"{base}/", timeout=5)
                self.assertEqual(ui.status_code, 200)
                self.assertIn("MB Workbench", ui.text)

                # 2. Load catalog album -> built-in Deutsche Grammophon MBID is auto-bound!
                alb_resp = requests.get(f"{base}/api/catalog/album/1", timeout=5).json()
                draft = alb_resp["draft"]
                self.assertEqual(draft["labels"][0]["mbid"], "5a584032-dcef-41bb-9f8b-19540116fb1c")

                # 3. Format titles via API
                fmt_resp = requests.post(
                    f"{base}/api/style/format",
                    json={"titles": [draft["media"][0]["tracks"][0]["title"]], "mode": "classical_csg"},
                    timeout=5,
                ).json()
                self.assertEqual(
                    fmt_resp["results"][0]["formatted"],
                    "Symphony no. 5 in C minor, op. 67: I. Allegro con brio",
                )

                # 4. Seed release + launch form HTML
                seed_resp = requests.post(f"{base}/api/seed/release", json={"draft": draft}, timeout=5).json()
                self.assertIn("launch_url", seed_resp)
                launch_html = requests.get(f"{base}{seed_resp['launch_url']}", timeout=5).text
                self.assertIn("5a584032-dcef-41bb-9f8b-19540116fb1c", launch_html)

                # 5. Built-in [no label] cache check
                labels_resp = requests.get(f"{base}/api/entities/label", timeout=5).json()
                self.assertTrue(any(l["mbid"] == MB_NO_LABEL_MBID for l in labels_resp["items"]))
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
