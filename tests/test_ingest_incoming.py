"""Unit and end-to-end synthetic-media tests for optional staging tables and ingest_incoming.py."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from mutagen.flac import FLAC

import audio_io
import build_proposed_enrichment as bpe
import ingest_incoming
import review_ui

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_tagged_flac(path: Path, tags: dict[str, list[str]], duration: float = 0.2) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            str(duration),
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    fl = FLAC(str(path))
    for k, vals in tags.items():
        fl[k] = vals
    fl.save()


class TestOptionalTablesAndHeuristicMode(unittest.TestCase):
    def test_build_proposed_and_review_ui_without_gemini_acoustid_or_roon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "incoming"
            alb_dir = incoming / "Pires - Nocturnes"
            _make_tagged_flac(
                alb_dir / "01 - Nocturne.flac",
                {
                    "ALBUM": ["Chopin: Nocturnes"],
                    "ALBUMARTIST": ["Maria-João Pires"],
                    "ARTIST": ["Maria-João Pires; Wolf-Dieter Karwatky (engineer)"],
                    "COMPOSER": ["Frédéric Chopin"],
                    "TITLE": ["Nocturne in B-flat minor, Op. 9 No. 1"],
                    "TRACKNUMBER": ["01"],
                    "DATE": ["2021-15-03"],
                    "GENRE": ["Classique"],
                    "CATALOGNUMBER": ["[none]"],
                },
            )
            cat_db = root / "cat.db"
            cache_db = root / "empty_cache.db"
            prop_db = root / "prop.db"
            # Create an empty cache DB file (no http_cache table) to verify graceful handling
            sqlite3.connect(str(cache_db)).close()

            subprocess.run(
                [sys.executable, str(REPO_ROOT / "catalog_music.py"), "--music-dir", str(incoming), "--db", str(cat_db)],
                check=True,
                capture_output=True,
                text=True,
            )
            subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "reconcile_catalogs.py"),
                    "--db", str(cat_db),
                    "--cache", str(cache_db),
                    "--sources", "none",
                ],
                check=True,
                capture_output=True,
                text=True,
            )

            # Confirm optional tables truly do not exist
            c = sqlite3.connect(str(cat_db))
            for tbl in ("gemini_adjudications", "acoustid_fingerprints", "roon_track_reconciliation"):
                self.assertFalse(bpe._has_table(c, tbl))

            # Insert one credible MusicBrainz match + one low-confidence iTunes match to test heuristic gating
            aid = c.execute("SELECT id FROM albums LIMIT 1").fetchone()[0]
            c.execute(
                """
                INSERT INTO catalog_matches (
                    album_id, source, match_method, confidence_score, confidence_tier,
                    remote_id, remote_title, remote_artist, remote_date, remote_label,
                    remote_catno, remote_barcode, remote_track_count, remote_disc_count,
                    matched_at
                ) VALUES (?, 'musicbrainz', 'existing_discid', 0.99, 'exact_id',
                          '11111111-2222-3333-4444-555555555555', 'Chopin: Nocturnes',
                          'Maria João Pires', '1996-10-14', 'Deutsche Grammophon',
                          '447 096-2', '0028944709629', 1, 1, '2026-01-01T00:00:00Z')
                """,
                (aid,),
            )
            c.execute(
                """
                INSERT INTO catalog_matches (
                    album_id, source, match_method, confidence_score, confidence_tier,
                    remote_id, remote_title, remote_artist, remote_genre,
                    matched_at
                ) VALUES (?, 'itunes', 'search', 0.45, 'low',
                          '999999', 'Wrong Compilation', 'Various Artists', 'Pop',
                          '2026-01-01T00:00:00Z')
                """,
                (aid,),
            )
            c.commit()
            c.close()

            bpe.build_staging_database(cat_db, cache_db, prop_db)

            p = sqlite3.connect(str(prop_db))
            p.row_factory = sqlite3.Row
            alb = dict(p.execute("SELECT * FROM proposed_albums WHERE source_album_id = ?", (aid,)).fetchone())
            # Must NEVER auto-approve without Gemini; credible heuristic match goes to needs_review
            self.assertEqual(alb["enrichment_gate"], "needs_review")
            self.assertIsNone(alb["adjudicated_source"])
            self.assertIn("unadjudicated_heuristic_mode", json.loads(alb["issues_json"]))
            self.assertEqual(alb["proposed_mb_albumid"], "11111111-2222-3333-4444-555555555555")
            self.assertEqual(alb["proposed_genre"], "Classical")
            self.assertEqual(alb["proposed_label"], "Deutsche Grammophon")
            self.assertEqual(alb["proposed_barcode"], "0028944709629")

            tags = {
                r["tag_key"]: (r["action"], r["proposed_value"])
                for r in p.execute("SELECT tag_key, action, proposed_value FROM proposed_file_tags WHERE source_album_id = ?", (aid,))
            }
            self.assertEqual(tags.get("GENRE"), ("update", "Classical"))
            self.assertEqual(tags.get("ALBUMARTIST"), ("update", "Maria João Pires"))
            self.assertEqual(tags.get("ARTIST"), ("update", "Maria João Pires"))
            self.assertEqual(tags.get("ENGINEER"), ("add", "Wolf-Dieter Karwatky"))
            self.assertEqual(tags.get("MUSICBRAINZ_ALBUMID"), ("add", "11111111-2222-3333-4444-555555555555"))
            p.close()

            # ReviewStore must work end-to-end with missing optional tables
            store = review_ui.ReviewStore(cat_db, prop_db)
            stats = store.get_stats()
            self.assertEqual(stats["counts"]["total_albums"], 1)
            listing = store.list_albums({})
            self.assertEqual(listing["total"], 1)
            detail = store.get_album_detail(aid)
            self.assertIsNotNone(detail)
            self.assertEqual(detail["adjudication"], {})
            self.assertEqual(len(detail["all_tracks"]), 1)
            self.assertIsNone(detail["all_tracks"][0]["roon_work"])
            self.assertIsNone(store.get_album_cover(aid))


class TestIngestIncomingWorkflow(unittest.TestCase):
    def test_cli_help(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "ingest_incoming.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        for sub in ("stage", "review", "apply", "promote", "backfill-roon", "rollback", "run"):
            self.assertIn(sub, res.stdout)

    def test_safety_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music = root / "Music"
            music.mkdir()
            sub = music / "Incoming"
            sub.mkdir()
            with self.assertRaises(SystemExit):
                ingest_incoming.validate_staging_dirs(sub, music)
            with self.assertRaises(SystemExit):
                ingest_incoming.validate_staging_dirs(music, music)

            inc = root / "Incoming"
            inc.mkdir()
            _make_tagged_flac(inc / "01 - Loose.flac", {"TITLE": ["Loose"]})
            with self.assertRaises(SystemExit):
                ingest_incoming.discover_promotion_units(inc)

    def test_full_offline_stage_apply_rollback_and_promote(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "Music_Incoming"
            music = root / "Music"
            batches = root / "batches"
            batch_dir = batches / "incoming_test"
            cache_db = root / "cache.db"
            music.mkdir()

            # Existing artist folder in ~/Music to test two-level abcde merge without collision
            (music / "Maria João Pires" / "Earlier Album").mkdir(parents=True)

            # 1) Two-level abcde-style rip: <Artist>/<Album>/01 - Track.flac
            rip_album = incoming / "Maria João Pires" / "New Recital"
            rip_track = rip_album / "01 - Prelude.flac"
            _make_tagged_flac(
                rip_track,
                {
                    "ALBUM": ["New Recital"],
                    "ALBUMARTIST": ["Maria-João Pires"],
                    "ARTIST": ["Maria-João Pires; Wolf-Dieter Karwatky (engineer)"],
                    "TITLE": ["Prelude"],
                    "TRACKNUMBER": ["01"],
                    "DATE": ["2024-20-05"],
                    "GENRE": ["Classique"],
                },
            )
            (rip_album / ".DS_Store").write_bytes(b"junk")
            (rip_album / "._01 - Prelude.flac").write_bytes(b"appledouble")

            # 2) Boxset directory with CD01 subfolder
            box_dir = incoming / "4860000 - Complete Box"
            box_track = box_dir / "CD01 - Disc 1" / "01 - Opening.flac"
            _make_tagged_flac(
                box_track,
                {
                    "ALBUM": ["Complete Box"],
                    "ALBUMARTIST": ["Test Ensemble"],
                    "ARTIST": ["Test Ensemble"],
                    "TITLE": ["Opening"],
                    "TRACKNUMBER": ["01"],
                    "DISCNUMBER": ["1"],
                    "DATE": ["2025"],
                    "GENRE": ["Jazz"],
                },
            )

            # Stage offline (zero network, zero API keys)
            rc = ingest_incoming.main([
                "stage",
                "--offline",
                "--incoming-dir", str(incoming),
                "--music-dir", str(music),
                "--batch-dir", str(batch_dir),
                "--cache-db", str(cache_db),
            ])
            self.assertEqual(rc, 0)
            self.assertTrue((batch_dir / "batch_manifest.json").is_file())
            self.assertTrue((batch_dir / "proposed_enrichment.db").is_file())

            # Approve all changes for album(s) via ReviewStore
            store = review_ui.ReviewStore(batch_dir / "incoming_catalog.db", batch_dir / "proposed_enrichment.db")
            items = store.list_albums({})["items"]
            self.assertEqual(len(items), 2)
            for item in items:
                store.update_album_review(
                    item["source_album_id"],
                    {"review_status": "approved", "cascade_tags": "all"},
                )

            # Promote must refuse while approved edits remain unapplied
            with self.assertRaises(SystemExit):
                ingest_incoming.main(["promote", "--batch-dir", str(batch_dir)])

            # Apply dry-run leaves files untouched
            rc = ingest_incoming.main(["apply", "--batch-dir", str(batch_dir)])
            self.assertEqual(rc, 0)
            self.assertEqual(FLAC(str(rip_track)).get("genre"), ["Classique"])

            # Apply --execute updates FLAC cleanly with backup & ledger
            rc = ingest_incoming.main(["apply", "--batch-dir", str(batch_dir), "--execute"])
            self.assertEqual(rc, 0)
            fl_after = FLAC(str(rip_track))
            self.assertEqual(fl_after.get("genre"), ["Classical"])
            self.assertEqual(fl_after.get("albumartist"), ["Maria João Pires"])
            self.assertEqual(fl_after.get("artist"), ["Maria João Pires"])
            self.assertEqual(fl_after.get("engineer"), ["Wolf-Dieter Karwatky"])
            self.assertEqual(fl_after.get("date"), ["2024-05-20"])
            self.assertTrue(audio_io.verify_flac_stream(rip_track))

            # Promote dry-run previews without moving
            rc = ingest_incoming.main(["promote", "--batch-dir", str(batch_dir)])
            self.assertEqual(rc, 0)
            self.assertTrue(rip_album.is_dir())

            # Promote --execute --cleanup-appledouble moves both units cleanly
            rc = ingest_incoming.main([
                "promote",
                "--batch-dir", str(batch_dir),
                "--execute",
                "--cleanup-appledouble",
            ])
            self.assertEqual(rc, 0)

            dst_rip = music / "Maria João Pires" / "New Recital"
            dst_box = music / "4860000 - Complete Box"
            self.assertTrue((dst_rip / "01 - Prelude.flac").is_file())
            self.assertTrue((music / "Maria João Pires" / "Earlier Album").is_dir())
            self.assertFalse((dst_rip / ".DS_Store").exists())
            self.assertFalse((dst_rip / "._01 - Prelude.flac").exists())
            self.assertTrue((dst_box / "CD01 - Disc 1" / "01 - Opening.flac").is_file())
            # Empty artist parent in incoming should be pruned
            self.assertFalse((incoming / "Maria João Pires").exists())

    def test_rollback_restores_staged_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "Music_Incoming"
            music = root / "Music"
            batch_dir = root / "batches" / "incoming_rb"
            cache_db = root / "cache.db"
            music.mkdir()

            track = incoming / "Album One" / "01 - Song.flac"
            _make_tagged_flac(
                track,
                {
                    "ALBUM": ["Album One"],
                    "ALBUMARTIST": ["Maria-João Pires"],
                    "ARTIST": ["Maria-João Pires"],
                    "TITLE": ["Song"],
                    "TRACKNUMBER": ["01"],
                    "GENRE": ["Classique"],
                },
            )
            ingest_incoming.main([
                "stage", "--offline",
                "--incoming-dir", str(incoming),
                "--music-dir", str(music),
                "--batch-dir", str(batch_dir),
                "--cache-db", str(cache_db),
            ])
            store = review_ui.ReviewStore(batch_dir / "incoming_catalog.db", batch_dir / "proposed_enrichment.db")
            aid = store.list_albums({})["items"][0]["source_album_id"]
            store.update_album_review(aid, {"review_status": "approved", "cascade_tags": "all"})

            ingest_incoming.main(["apply", "--batch-dir", str(batch_dir), "--execute"])
            self.assertEqual(FLAC(str(track)).get("genre"), ["Classical"])

            ingest_incoming.main(["rollback", "--batch-dir", str(batch_dir)])
            self.assertEqual(FLAC(str(track)).get("genre"), ["Classique"])
            self.assertEqual(FLAC(str(track)).get("albumartist"), ["Maria-João Pires"])


class _MockRoonServer:
    """Minimal in-process mock of local roon-remote `/api/browse` & `/api/browse/load`."""

    def __init__(self, albums: list[dict[str, object]]) -> None:
        self.albums = albums
        self.level = "root"
        self.current_album_idx: int | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if self.path == "/api/browse":
                    if body.get("pop_all"):
                        parent.level = "root"
                        parent.current_album_idx = None
                        resp: dict[str, object] = {"list": {"title": "Explore", "count": 1}}
                    elif body.get("pop_levels"):
                        parent.level = "albums"
                        parent.current_album_idx = None
                        resp = {"list": {"title": "Albums", "count": len(parent.albums)}}
                    elif body.get("item_key") == "lib":
                        parent.level = "library"
                        resp = {"list": {"title": "Library", "count": 1}}
                    elif body.get("item_key") == "albums":
                        parent.level = "albums"
                        resp = {"list": {"title": "Albums", "count": len(parent.albums)}}
                    elif str(body.get("item_key", "")).startswith("alb:"):
                        idx = int(str(body["item_key"]).split(":", 1)[1])
                        parent.level = "tracks"
                        parent.current_album_idx = idx
                        tracks = list(parent.albums[idx]["tracks"])
                        resp = {"list": {"title": parent.albums[idx]["title"], "count": len(tracks) + 1}}
                    else:
                        resp = {"list": {"title": "", "count": 0}}
                elif self.path == "/api/browse/load":
                    offset = int(body.get("offset") or 0)
                    count = int(body.get("count") or 50)
                    if parent.level == "root":
                        items = [{"title": "Library", "item_key": "lib"}]
                    elif parent.level == "library":
                        items = [{"title": "Albums", "item_key": "albums"}]
                    elif parent.level == "albums":
                        items = [
                            {
                                "title": a["title"],
                                "subtitle": a.get("subtitle"),
                                "image_key": a.get("image_key"),
                                "item_key": f"alb:{i}",
                            }
                            for i, a in enumerate(parent.albums)
                        ]
                    elif parent.level == "tracks" and parent.current_album_idx is not None:
                        alb = parent.albums[parent.current_album_idx]
                        items = [{"title": "Play Album", "item_key": "play"}] + list(alb["tracks"])
                    else:
                        items = []
                    resp = {"items": items[offset : offset + count]}
                else:
                    resp = {}

                raw = json.dumps(resp).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> "_MockRoonServer":
        self._thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()


class TestRoonIntegrationAndScopedBackfill(unittest.TestCase):
    def test_catalog_music_only_dir_preserves_relative_paths_and_isolates_scope(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            music = root / "Music"
            target_dir = music / "Martha Argerich" / "Beethoven Concertos"
            other_dir = music / "Unrelated Artist" / "Other Album"
            _make_tagged_flac(target_dir / "01 - Allegro.flac", {"TITLE": ["Allegro"]})
            _make_tagged_flac(other_dir / "01 - Noise.flac", {"TITLE": ["Noise"]})
            db_path = root / "scoped.db"

            res = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "catalog_music.py"),
                    "--music-dir", str(music),
                    "--db", str(db_path),
                    "--only-dir", str(target_dir),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, msg=res.stderr)

            c = sqlite3.connect(str(db_path))
            root_dir = c.execute("SELECT root_dir FROM scan_runs").fetchone()[0]
            rows = c.execute("SELECT dir_path, rel_path FROM files WHERE is_audio = 1").fetchall()
            c.close()
            self.assertEqual(Path(root_dir), music.resolve())
            self.assertEqual(
                rows,
                [("Martha Argerich/Beethoven Concertos", "Martha Argerich/Beethoven Concertos/01 - Allegro.flac")],
            )

            # Out-of-root --only-dir must be rejected
            outside = root / "Outside"
            outside.mkdir()
            bad = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "catalog_music.py"),
                    "--music-dir", str(music),
                    "--db", str(root / "bad.db"),
                    "--only-dir", str(outside),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(bad.returncode, 0)

    def test_stage_with_roon_and_backfill_roon_end_to_end(self) -> None:
        mock_albums = [
            {
                "title": "Beethoven: Piano Sonata No. 14",
                "subtitle": "Maria João Pires",
                "image_key": "mock_img_1",
                "tracks": [
                    {
                        "title": "1. Piano Sonata No. 14 in C-sharp minor, Op. 27/2 'Moonlight': I. Adagio sostenuto",
                        "subtitle": "Ludwig van Beethoven, Maria João Pires",
                    },
                    {
                        "title": "2. Piano Sonata No. 14 in C-sharp minor, Op. 27/2 'Moonlight': II. Allegretto",
                        "subtitle": "Ludwig van Beethoven, Maria João Pires",
                    },
                ],
            }
        ]
        with _MockRoonServer(mock_albums) as roon_srv, tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "Music_Incoming"
            music = root / "Music"
            batches = root / "batches"
            cache_db = root / "cache.db"
            music.mkdir()

            # Existing unrelated album in ~/Music that backfill-roon must NOT scan
            _make_tagged_flac(
                music / "Other Artist" / "Untouched Album" / "01 - Track.flac",
                {"ALBUM": ["Untouched Album"], "ARTIST": ["Other Artist"], "TITLE": ["Track"]},
            )

            # New classical album with bare movement titles ("I. Adagio sostenuto" / "II. Allegretto")
            alb_inc = incoming / "Maria João Pires" / "Beethoven Piano Sonata No. 14"
            _make_tagged_flac(
                alb_inc / "01 - Adagio sostenuto.flac",
                {
                    "ALBUM": ["Beethoven: Piano Sonata No. 14"],
                    "ALBUMARTIST": ["Maria João Pires"],
                    "ARTIST": ["Maria João Pires"],
                    "TITLE": ["I. Adagio sostenuto"],
                    "TRACKNUMBER": ["01"],
                    "GENRE": ["Classical"],
                },
            )
            _make_tagged_flac(
                alb_inc / "02 - Allegretto.flac",
                {
                    "ALBUM": ["Beethoven: Piano Sonata No. 14"],
                    "ALBUMARTIST": ["Maria João Pires"],
                    "ARTIST": ["Maria João Pires"],
                    "TITLE": ["II. Allegretto"],
                    "TRACKNUMBER": ["02"],
                    "GENRE": ["Classical"],
                },
            )

            # Case 2: stage --with-roon against mock local Roon Core
            stage_batch = batches / "incoming_20261227_210000"
            rc = ingest_incoming.main([
                "stage",
                "--offline",
                "--with-roon",
                "--roon-url", roon_srv.url,
                "--incoming-dir", str(incoming),
                "--music-dir", str(music),
                "--batch-dir", str(stage_batch),
                "--batches-root", str(batches),
                "--cache-db", str(cache_db),
            ])
            self.assertEqual(rc, 0)
            stage_manifest = ingest_incoming.load_manifest(stage_batch)
            self.assertTrue(stage_manifest["with_roon"])
            self.assertIn("reconcile_roon", stage_manifest["steps_run"])
            self.assertFalse(stage_manifest["is_live_library"])

            # Verify Roon WORK / PART / COMPOSER / bare-TITLE expansion were staged!
            p = sqlite3.connect(str(stage_batch / "proposed_enrichment.db"))
            p.row_factory = sqlite3.Row
            staged_tags = {
                (r["rel_path"], r["tag_key"]): r["proposed_value"]
                for r in p.execute("SELECT rel_path, tag_key, proposed_value FROM proposed_file_tags")
            }
            p.close()
            t1_rel = "Maria João Pires/Beethoven Piano Sonata No. 14/01 - Adagio sostenuto.flac"
            self.assertEqual(
                staged_tags.get((t1_rel, "WORK")),
                "Piano Sonata No. 14 in C-sharp minor, Op. 27/2 'Moonlight'",
            )
            self.assertEqual(staged_tags.get((t1_rel, "PART")), "1. Adagio sostenuto")
            self.assertEqual(staged_tags.get((t1_rel, "COMPOSER")), "Ludwig van Beethoven")
            self.assertIn("Moonlight", staged_tags.get((t1_rel, "TITLE"), ""))

            # Promote into ~/Music (records promoted_units in stage_batch/batch_manifest.json)
            rc = ingest_incoming.main([
                "promote",
                "--batch-dir", str(stage_batch),
                "--execute",
            ])
            self.assertEqual(rc, 0)
            stage_manifest_after = ingest_incoming.load_manifest(stage_batch)
            expected_dst = str((music / "Maria João Pires" / "Beethoven Piano Sonata No. 14").resolve())
            self.assertEqual(stage_manifest_after.get("promoted_units"), [expected_dst])

            # Case 3: backfill-roon auto-discovers promoted_units from latest promoted batch
            backfill_batch = batches / "backfill_roon_20261227_211000"
            rc = ingest_incoming.main([
                "backfill-roon",
                "--offline",
                "--roon-url", roon_srv.url,
                "--batches-root", str(batches),
                "--batch-dir", str(backfill_batch),
                "--cache-db", str(cache_db),
            ])
            self.assertEqual(rc, 0)

            bf_manifest = ingest_incoming.load_manifest(backfill_batch)
            self.assertTrue(bf_manifest["is_live_library"])
            self.assertEqual(bf_manifest["batch_type"], "backfill_roon")
            self.assertEqual(bf_manifest["target_dirs"], [expected_dst])

            # Confirm scoped catalog scanned ONLY the promoted album, NOT Untouched Album
            cat = sqlite3.connect(str(backfill_batch / "backfill_catalog.db"))
            scanned_dirs = [r[0] for r in cat.execute("SELECT DISTINCT dir_path FROM files WHERE is_audio = 1")]
            cat.close()
            self.assertEqual(scanned_dirs, ["Maria João Pires/Beethoven Piano Sonata No. 14"])

            # Confirm promote refuses on a live-library backfill batch
            with self.assertRaises(SystemExit):
                ingest_incoming.main(["promote", "--batch-dir", str(backfill_batch)])

            # Approve tags in backfill batch and confirm `apply --execute` does NOT auto-pass --allow-roon-running
            store = review_ui.ReviewStore(backfill_batch / "backfill_catalog.db", backfill_batch / "proposed_enrichment.db")
            aid = store.list_albums({})["items"][0]["source_album_id"]
            store.update_album_review(aid, {"review_status": "approved", "cascade_tags": "all"})

            captured_cmds: list[list[str]] = []

            def fake_run_step(label: str, cmd: list[str], **kwargs: object) -> int:
                captured_cmds.append(list(cmd))
                return 0

            with mock.patch.object(ingest_incoming, "_run_step", side_effect=fake_run_step):
                ingest_incoming.main(["apply", "--batch-dir", str(backfill_batch), "--execute"])

            self.assertEqual(len(captured_cmds), 2)
            self.assertIn("--dry-run", captured_cmds[0])
            self.assertIn("--apply-live", captured_cmds[1])
            self.assertNotIn("--allow-roon-running", captured_cmds[1])

    def test_partial_batch_promote_approved_only_and_albums_waves(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            incoming = root / "Music_Incoming"
            music = root / "Music"
            batch_dir = root / "batches" / "incoming_wave"
            cache_db = root / "cache.db"
            music.mkdir()

            # Album A: single-disc (will be approved + applied in Wave 1)
            alb_a = incoming / "Artist A" / "Album Ready"
            _make_tagged_flac(
                alb_a / "01 - Track.flac",
                {"ALBUM": ["Album Ready"], "ALBUMARTIST": ["Artist A"], "ARTIST": ["Artist A"], "TITLE": ["Track"], "TRACKNUMBER": ["01"], "GENRE": ["Classique"]},
            )
            # Album B: 2-CD box set (CD01 approved, CD02 still pending in Wave 1 -> MUST be held back by --approved-only!)
            box_b = incoming / "Box B"
            _make_tagged_flac(
                box_b / "CD01" / "01 - One.flac",
                {"ALBUM": ["Box B"], "ALBUMARTIST": ["Artist B"], "ARTIST": ["Artist B"], "TITLE": ["One"], "DISCNUMBER": ["1"], "TRACKNUMBER": ["01"], "GENRE": ["Classique"]},
            )
            _make_tagged_flac(
                box_b / "CD02" / "01 - Two.flac",
                {"ALBUM": ["Box B"], "ALBUMARTIST": ["Artist B"], "ARTIST": ["Artist B"], "TITLE": ["Two"], "DISCNUMBER": ["2"], "TRACKNUMBER": ["01"], "GENRE": ["Classique"]},
            )
            # Album C: pending album with unapplied approved tag (must NOT block Wave 1 promotion of Album A!)
            alb_c = incoming / "Album Held"
            _make_tagged_flac(
                alb_c / "01 - Hold.flac",
                {"ALBUM": ["Album Held"], "ALBUMARTIST": ["Artist C"], "ARTIST": ["Artist C"], "TITLE": ["Hold"], "TRACKNUMBER": ["01"], "GENRE": ["Classique"]},
            )

            ingest_incoming.main([
                "stage", "--offline",
                "--incoming-dir", str(incoming),
                "--music-dir", str(music),
                "--batch-dir", str(batch_dir),
                "--cache-db", str(cache_db),
            ])

            store = review_ui.ReviewStore(batch_dir / "incoming_catalog.db", batch_dir / "proposed_enrichment.db")
            by_dir = {it["dir_path"]: it["source_album_id"] for it in store.list_albums({})["items"]}
            id_a = by_dir["Artist A/Album Ready"]
            id_b1 = by_dir["Box B/CD01"]
            id_b2 = by_dir["Box B/CD02"]
            id_c = by_dir["Album Held"]

            # Approve & apply Album A + Box B CD01 only; approve tag on Album C without applying it
            store.update_album_review(id_a, {"review_status": "approved", "cascade_tags": "all"})
            store.update_album_review(id_b1, {"review_status": "approved", "cascade_tags": "all"})
            store.update_album_review(id_c, {"review_status": "pending_review", "cascade_tags": "all"})
            ingest_incoming.main(["apply", "--batch-dir", str(batch_dir), "--albums", f"{id_a},{id_b1}", "--execute"])

            # Unknown album ID must fail cleanly
            with self.assertRaises(SystemExit):
                ingest_incoming.main(["promote", "--batch-dir", str(batch_dir), "--albums", "999"])

            # Promoting Album C directly must abort because its approved tags are unapplied
            with self.assertRaises(SystemExit):
                ingest_incoming.main(["promote", "--batch-dir", str(batch_dir), "--albums", str(id_c)])

            # Wave 1: --approved-only promotes ONLY Album A, holding back Box B (CD02 pending) and Album C!
            rc = ingest_incoming.main(["promote", "--batch-dir", str(batch_dir), "--approved-only", "--execute"])
            self.assertEqual(rc, 0)
            self.assertTrue((music / "Artist A" / "Album Ready" / "01 - Track.flac").is_file())
            self.assertFalse(alb_a.exists())
            self.assertTrue(box_b.is_dir())
            self.assertTrue(alb_c.is_dir())

            # Wave 2: approve & apply Box B CD02, then promote Box B with --approved-only
            store.update_album_review(id_b2, {"review_status": "approved", "cascade_tags": "all"})
            ingest_incoming.main(["apply", "--batch-dir", str(batch_dir), "--albums", str(id_b2), "--execute"])
            rc = ingest_incoming.main(["promote", "--batch-dir", str(batch_dir), "--approved-only", "--execute"])
            self.assertEqual(rc, 0)
            self.assertTrue((music / "Box B" / "CD01" / "01 - One.flac").is_file())
            self.assertTrue((music / "Box B" / "CD02" / "01 - Two.flac").is_file())
            self.assertTrue(alb_c.is_dir())

            # Manifest should have recorded both waves in promoted_units
            manifest = ingest_incoming.load_manifest(batch_dir)
            self.assertEqual(
                set(manifest["promoted_units"]),
                {
                    str((music / "Artist A" / "Album Ready").resolve()),
                    str((music / "Box B").resolve()),
                },
            )


if __name__ == "__main__":
    unittest.main()
