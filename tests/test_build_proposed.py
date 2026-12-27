"""Integration and unit tests for consolidated build_proposed_enrichment.py."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

import audio_io
import build_proposed_enrichment as bpe
import review_ui

REPO_ROOT = Path(__file__).resolve().parent.parent
ORIG_DB = REPO_ROOT / "music_catalog.db"
CACHE_DB = REPO_ROOT / "reconcile_cache.db"

CORE_TEXT_FIELDS = (
    "TITLE",
    "ALBUM",
    "ALBUMARTIST",
    "ARTIST",
    "COMPOSER",
    "CONDUCTOR",
    "LABEL",
    "WORK",
    "PART",
    "SECTION",
    "GROUPING",
    "MOVEMENTNAME",
)


class TestBuildProposedHelpers(unittest.TestCase):
    def test_review_ui_imports_compatible(self) -> None:
        self.assertIs(review_ui.classify_file_rollout, bpe.classify_file_rollout)
        self.assertIs(review_ui.resolve_target_field, bpe.resolve_target_field)
        for key in ("PRODUCER", "ENGINEER", "ARRANGER"):
            self.assertIn(key, bpe.TAG_FORMAT_MAPPINGS)
            self.assertEqual(bpe.resolve_target_field(key, "vorbis_utf8"), key)
            self.assertEqual(bpe.resolve_target_field(key, "id3v2.4_utf8"), f"TXXX:{key}")
            self.assertEqual(
                bpe.resolve_target_field(key, "mp4_atoms"),
                f"----:com.apple.iTunes:{key}",
            )

    def test_numeric_track_sort_key(self) -> None:
        rows = [
            ({"id": 1, "discnumber": "1", "tracknumber": "10", "filename": "10 Finale.dsf"}, {}, None),
            ({"id": 2, "discnumber": None, "tracknumber": None, "filename": "06 Intro.dsf"}, {"DISCNUMBER": "1/1", "TRACKNUMBER": "6"}, None),
            ({"id": 3, "discnumber": None, "tracknumber": None, "filename": "I. Moderato.dsf"}, {}, {"remote_disc": 1, "remote_track": 7}),
            ({"id": 4, "discnumber": "2", "tracknumber": "1", "filename": "2-01.flac"}, {}, None),
        ]
        ordered = [r[0]["id"] for r in sorted(rows, key=lambda item: bpe._numeric_track_sort_key(*item))]
        self.assertEqual(ordered, [2, 3, 1, 4])

    def test_normalize_artist_tokens_respects_never_split_and_credits(self) -> None:
        perf, creds = bpe._normalize_artist_tokens("伍佰 & China Blue; Bob (producer); Alice / Carol (engineer)")
        self.assertEqual(perf, "伍佰 & China Blue; Alice")
        self.assertEqual(creds, {"PRODUCER": ["Bob"], "ENGINEER": ["Carol"]})

        perf2, creds2 = bpe._normalize_artist_tokens("Maria-João Pires; Wolf-Dieter Karwatky (engineer)")
        self.assertEqual(perf2, "Maria João Pires")
        self.assertEqual(creds2, {"ENGINEER": ["Wolf-Dieter Karwatky"]})

    def test_enforce_classical_movement_totals_synthetic(self) -> None:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE proposed_albums (
                source_album_id INTEGER PRIMARY KEY,
                proposed_tag_change_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE proposed_file_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file_id INTEGER NOT NULL,
                source_album_id INTEGER NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                audio_format TEXT NOT NULL,
                rollout_phase TEXT NOT NULL,
                target_container TEXT NOT NULL,
                target_field TEXT NOT NULL,
                tag_key TEXT NOT NULL,
                action TEXT NOT NULL,
                current_value TEXT,
                proposed_value TEXT,
                change_reason TEXT NOT NULL,
                source_provenance TEXT NOT NULL,
                confidence REAL,
                requires_review INTEGER NOT NULL DEFAULT 1,
                review_decision TEXT NOT NULL DEFAULT 'pending',
                reviewer_override TEXT,
                UNIQUE(source_file_id, tag_key)
            );
            INSERT INTO proposed_albums (source_album_id, proposed_tag_change_count) VALUES (1, 9);
            """
        )
        # Simulate split work where tracks 1..3 got total=3 and track 4 got mn=4, mt=2
        for fid, mn, mt in ((101, "1", "3"), (102, "2", "3"), (103, "3", "3"), (104, "4", "2")):
            for tk, val in (("WORK", "Sonata No. 1"), ("MOVEMENTNUMBER", mn), ("MOVEMENTTOTAL", mt)):
                conn.execute(
                    """
                    INSERT INTO proposed_file_tags (
                        source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                        audio_format, rollout_phase, target_container, target_field,
                        tag_key, action, current_value, proposed_value, change_reason, source_provenance
                    ) VALUES (?, 1, 'a.flac', '/tmp/a.flac', 100, 1, 'FLAC', 'phase1_flac', 'vorbis_utf8', ?, ?, 'add', NULL, ?, 'test', 'test')
                    """,
                    (fid, tk, tk, val),
                )

        fixed = bpe._enforce_classical_movement_totals(conn)
        self.assertEqual(fixed, 4)
        totals = {
            r[0]: r[1]
            for r in conn.execute(
                "SELECT source_file_id, proposed_value FROM proposed_file_tags WHERE tag_key = 'MOVEMENTTOTAL'"
            )
        }
        self.assertEqual(totals, {101: "4", 102: "4", 103: "4", 104: "4"})
        conn.close()

    def test_enforce_classical_movement_totals_with_orig_db_replace(self) -> None:
        prop = sqlite3.connect(":memory:")
        orig = sqlite3.connect(":memory:")
        prop.executescript(
            """
            CREATE TABLE proposed_albums (
                source_album_id INTEGER PRIMARY KEY,
                proposed_tag_change_count INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE proposed_file_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_file_id INTEGER NOT NULL,
                source_album_id INTEGER NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                audio_format TEXT NOT NULL,
                rollout_phase TEXT NOT NULL,
                target_container TEXT NOT NULL,
                target_field TEXT NOT NULL,
                tag_key TEXT NOT NULL,
                action TEXT NOT NULL,
                current_value TEXT,
                proposed_value TEXT,
                change_reason TEXT NOT NULL,
                source_provenance TEXT NOT NULL,
                confidence REAL,
                requires_review INTEGER NOT NULL DEFAULT 1,
                review_decision TEXT NOT NULL DEFAULT 'pending',
                reviewer_override TEXT,
                UNIQUE(source_file_id, tag_key)
            );
            INSERT INTO proposed_albums (source_album_id, proposed_tag_change_count) VALUES (7, 3);
            """
        )
        orig.executescript(
            """
            CREATE TABLE albums (id INTEGER PRIMARY KEY, dir_path TEXT NOT NULL UNIQUE);
            CREATE TABLE files (
                id INTEGER PRIMARY KEY,
                dir_path TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                file_size INTEGER NOT NULL,
                mtime_ns INTEGER NOT NULL,
                is_audio INTEGER NOT NULL DEFAULT 1,
                audio_format TEXT,
                codec TEXT
            );
            CREATE TABLE file_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                is_foreign INTEGER NOT NULL DEFAULT 0,
                tag_order INTEGER NOT NULL DEFAULT 0,
                normalized_key TEXT NOT NULL,
                value_text TEXT
            );
            INSERT INTO albums (id, dir_path) VALUES (7, '/music/sonata');
            INSERT INTO files (id, dir_path, rel_path, abs_path, file_size, mtime_ns, is_audio, audio_format, codec) VALUES
                (201, '/music/sonata', 'sonata/01.flac', '/music/sonata/01.flac', 100, 1, 1, 'FLAC', 'FLAC'),
                (202, '/music/sonata', 'sonata/02.flac', '/music/sonata/02.flac', 100, 1, 1, 'FLAC', 'FLAC'),
                (203, '/music/sonata', 'sonata/03.flac', '/music/sonata/03.flac', 100, 1, 1, 'FLAC', 'FLAC'),
                (204, '/music/sonata', 'sonata/05.flac', '/music/sonata/05.flac', 100, 1, 1, 'FLAC', 'FLAC');
            INSERT INTO file_tags (file_id, is_foreign, tag_order, normalized_key, value_text) VALUES
                (201, 0, 0, 'work', 'Piano Sonata No. 1'),
                (201, 0, 1, 'movementnumber', '1'),
                (201, 0, 2, 'movementtotal', '3'),
                (202, 0, 0, 'work', 'Piano Sonata No. 1'),
                (202, 0, 1, 'movementnumber', '2'),
                (202, 0, 2, 'movementtotal', '3'),
                (203, 0, 0, 'work', 'Piano Sonata No. 1'),
                (203, 0, 1, 'movementnumber', '3'),
                (203, 0, 2, 'movementtotal', '3');
            """
        )
        # Track 204 (split after an intervening track) has staged WORK/MOVEMENTNUMBER/MOVEMENTTOTAL=1
        for tk, val in (("WORK", "Piano Sonata No. 1"), ("MOVEMENTNUMBER", "4"), ("MOVEMENTTOTAL", "1")):
            prop.execute(
                """
                INSERT INTO proposed_file_tags (
                    source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                    audio_format, rollout_phase, target_container, target_field,
                    tag_key, action, current_value, proposed_value, change_reason, source_provenance
                ) VALUES (204, 7, 'sonata/05.flac', '/music/sonata/05.flac', 100, 1, 'FLAC', 'phase1_flac', 'vorbis_utf8', ?, ?, 'add', NULL, ?, 'test', 'test')
                """,
                (tk, tk, val),
            )

        fixed = bpe._enforce_classical_movement_totals(prop, orig)
        self.assertEqual(fixed, 4)

        rows = {
            r[0]: (r[1], r[2], r[3])
            for r in prop.execute(
                "SELECT source_file_id, action, current_value, proposed_value FROM proposed_file_tags WHERE tag_key = 'MOVEMENTTOTAL'"
            )
        }
        for fid in (201, 202, 203):
            self.assertEqual(rows[fid], ("replace", "3", "4"))
        self.assertEqual(rows[204], ("add", None, "4"))

        alb_cnt = prop.execute(
            "SELECT proposed_tag_change_count FROM proposed_albums WHERE source_album_id = 7"
        ).fetchone()[0]
        self.assertEqual(alb_cnt, 6)
        prop.close()
        orig.close()

    def _build_synthetic_staging_run(
        self,
        setup_fn,
    ) -> tuple[Path, sqlite3.Connection]:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            src_path = tmp / "src.db"
            cache_path = tmp / "cache.db"
            out_path = tmp / "out.db"

            src = sqlite3.connect(src_path)
            src.executescript(
                """
                CREATE TABLE scan_runs (id INTEGER PRIMARY KEY, root_dir TEXT NOT NULL);
                INSERT INTO scan_runs (id, root_dir) VALUES (1, '/tmp/music');

                CREATE TABLE albums (
                    id INTEGER PRIMARY KEY,
                    dir_path TEXT NOT NULL UNIQUE,
                    top_dir TEXT NOT NULL DEFAULT 'Test',
                    release_group_key TEXT NOT NULL DEFAULT 'test',
                    is_podcast INTEGER NOT NULL DEFAULT 0,
                    track_count INTEGER NOT NULL DEFAULT 1,
                    group_track_count INTEGER NOT NULL DEFAULT 1,
                    total_duration_sec REAL DEFAULT 180.0,
                    formats TEXT DEFAULT 'FLAC',
                    tag_origin TEXT DEFAULT 'native',
                    local_album TEXT,
                    local_albumartist TEXT,
                    local_artist TEXT,
                    local_composer TEXT,
                    local_date TEXT,
                    local_genre TEXT,
                    local_label TEXT,
                    local_catno TEXT,
                    local_barcode TEXT,
                    folder_catno TEXT,
                    embedded_mb_albumid TEXT,
                    embedded_discogs_url TEXT,
                    discogs_url TEXT,
                    is_cjk INTEGER NOT NULL DEFAULT 0,
                    is_japanese INTEGER NOT NULL DEFAULT 0
                );

                CREATE TABLE gemini_adjudications (
                    album_id INTEGER PRIMARY KEY,
                    best_catalog_choice TEXT,
                    best_catalog_confidence REAL,
                    auto_enrich_safe_prob REAL,
                    primary_genre_category TEXT,
                    classical_epoch TEXT,
                    is_compilation_prob REAL,
                    is_live_recording_prob REAL,
                    swapped_composer_prob REAL,
                    tag_conflict_noise_prob REAL,
                    canonical_date_source TEXT,
                    local_tag_quality_score REAL,
                    mb_same_release_prob REAL,
                    discogs_same_release_prob REAL,
                    deezer_same_release_prob REAL,
                    itunes_same_release_prob REAL,
                    acoustid_same_release_prob REAL,
                    roon_same_release_prob REAL
                );

                CREATE TABLE catalog_matches (
                    id INTEGER PRIMARY KEY,
                    album_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    match_method TEXT NOT NULL DEFAULT 'manual',
                    confidence_score REAL NOT NULL DEFAULT 0.9,
                    confidence_tier TEXT NOT NULL DEFAULT 'high',
                    remote_id TEXT,
                    remote_url TEXT,
                    remote_title TEXT,
                    remote_artist TEXT,
                    remote_date TEXT,
                    remote_label TEXT,
                    remote_catno TEXT,
                    remote_barcode TEXT,
                    remote_genre TEXT,
                    remote_track_count INTEGER,
                    remote_disc_count INTEGER
                );

                CREATE TABLE track_reconciliation (
                    id INTEGER PRIMARY KEY,
                    file_id INTEGER NOT NULL UNIQUE,
                    album_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    match_method TEXT NOT NULL,
                    title_similarity REAL,
                    remote_title TEXT,
                    remote_track INTEGER,
                    remote_disc INTEGER,
                    remote_recording_id TEXT,
                    status TEXT NOT NULL DEFAULT 'matched'
                );

                CREATE TABLE acoustid_fingerprints (
                    file_id INTEGER PRIMARY KEY,
                    album_id INTEGER NOT NULL,
                    duration_int INTEGER NOT NULL DEFAULT 180,
                    acoustid_id TEXT,
                    acoustid_score REAL,
                    mb_recording_id TEXT,
                    mb_recording_title TEXT,
                    mb_recording_artist TEXT,
                    status TEXT NOT NULL DEFAULT 'matched'
                );

                CREATE TABLE files (
                    id INTEGER PRIMARY KEY,
                    abs_path TEXT NOT NULL UNIQUE,
                    rel_path TEXT NOT NULL UNIQUE,
                    dir_path TEXT NOT NULL,
                    top_dir TEXT NOT NULL DEFAULT 'Test',
                    filename TEXT NOT NULL,
                    extension TEXT NOT NULL DEFAULT '.flac',
                    file_size INTEGER NOT NULL DEFAULT 1000,
                    mtime_ns INTEGER NOT NULL DEFAULT 1,
                    is_audio INTEGER NOT NULL DEFAULT 1,
                    audio_format TEXT DEFAULT 'FLAC',
                    codec TEXT DEFAULT 'FLAC',
                    sample_rate INTEGER DEFAULT 44100,
                    bits_per_sample INTEGER DEFAULT 16,
                    native_tag_count INTEGER NOT NULL DEFAULT 0,
                    foreign_tag_count INTEGER NOT NULL DEFAULT 0,
                    tag_containers TEXT NOT NULL DEFAULT '["vorbis"]'
                );

                CREATE TABLE file_tags (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    tag_source TEXT NOT NULL,
                    is_foreign INTEGER NOT NULL DEFAULT 0,
                    tag_order INTEGER NOT NULL DEFAULT 0,
                    normalized_key TEXT NOT NULL,
                    value_text TEXT,
                    extra_json TEXT
                );

                CREATE TABLE embedded_pictures (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    source TEXT NOT NULL,
                    is_foreign INTEGER NOT NULL DEFAULT 0,
                    pic_index INTEGER NOT NULL DEFAULT 0,
                    mime_type TEXT,
                    picture_type_name TEXT,
                    width INTEGER,
                    height INTEGER,
                    byte_size INTEGER NOT NULL DEFAULT 0,
                    sha256 TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE flac_application_blocks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id INTEGER NOT NULL,
                    block_index INTEGER NOT NULL DEFAULT 0,
                    app_id TEXT NOT NULL,
                    byte_size INTEGER NOT NULL DEFAULT 0
                );

                CREATE VIEW v_audio_summary AS
                SELECT
                    f.id AS file_id,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'title' ORDER BY ft.tag_order LIMIT 1) AS title,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'artist' ORDER BY ft.tag_order LIMIT 1) AS artist,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'album' ORDER BY ft.tag_order LIMIT 1) AS album,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'albumartist' ORDER BY ft.tag_order LIMIT 1) AS albumartist,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'composer' ORDER BY ft.tag_order LIMIT 1) AS composer,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'conductor' ORDER BY ft.tag_order LIMIT 1) AS conductor,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'performer' ORDER BY ft.tag_order LIMIT 1) AS performer,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'date' ORDER BY ft.tag_order LIMIT 1) AS date,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'originaldate' ORDER BY ft.tag_order LIMIT 1) AS originaldate,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'tracknumber' ORDER BY ft.tag_order LIMIT 1) AS tracknumber,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'tracktotal' ORDER BY ft.tag_order LIMIT 1) AS tracktotal,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'discnumber' ORDER BY ft.tag_order LIMIT 1) AS discnumber,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'disctotal' ORDER BY ft.tag_order LIMIT 1) AS disctotal,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'genre' ORDER BY ft.tag_order LIMIT 1) AS genre,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'label' ORDER BY ft.tag_order LIMIT 1) AS label,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'catalognumber' ORDER BY ft.tag_order LIMIT 1) AS catalognumber,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'isrc' ORDER BY ft.tag_order LIMIT 1) AS isrc,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'barcode' ORDER BY ft.tag_order LIMIT 1) AS barcode,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'media' ORDER BY ft.tag_order LIMIT 1) AS media,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'musicbrainz_trackid' ORDER BY ft.tag_order LIMIT 1) AS musicbrainz_trackid,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'musicbrainz_albumid' ORDER BY ft.tag_order LIMIT 1) AS musicbrainz_albumid,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'discogs_release_id' ORDER BY ft.tag_order LIMIT 1) AS discogs_release_id,
                    (SELECT value_text FROM file_tags ft WHERE ft.file_id = f.id AND ft.is_foreign = 0 AND ft.normalized_key = 'comment' ORDER BY ft.tag_order LIMIT 1) AS comment
                FROM files f
                WHERE f.is_audio = 1;
                """
            )
            setup_fn(src)
            src.commit()
            src.close()

            bpe.build_staging_database(src_path, cache_path, out_path)
            prop = sqlite3.connect(out_path)
            prop.row_factory = sqlite3.Row
            rows = [dict(r) for r in prop.execute("SELECT * FROM proposed_file_tags ORDER BY source_file_id, tag_key")]
            prop.close()
            return out_path, rows

    def test_foreign_track_and_disc_not_overwritten_by_section_c(self) -> None:
        def setup(src: sqlite3.Connection) -> None:
            src.execute(
                """
                INSERT INTO albums (id, dir_path, track_count, tag_origin, local_album, local_albumartist, local_genre)
                VALUES (1, '/tmp/music/fgn', 2, 'foreign_only', 'Foreign Set', 'Performer', 'Jazz')
                """
            )
            src.execute(
                """
                INSERT INTO gemini_adjudications (album_id, best_catalog_choice, best_catalog_confidence, auto_enrich_safe_prob, primary_genre_category, mb_same_release_prob)
                VALUES (1, 'musicbrainz', 0.95, 0.95, 'jazz', 0.95)
                """
            )
            src.execute(
                """
                INSERT INTO catalog_matches (id, album_id, source, remote_title, remote_artist, remote_disc_count)
                VALUES (1, 1, 'musicbrainz', 'Foreign Set', 'Performer', 2)
                """
            )
            # File 1: foreign-only FLAC (Section A) with foreign TRACKNUMBER and DISCNUMBER
            src.execute(
                """
                INSERT INTO files (id, abs_path, rel_path, dir_path, filename, native_tag_count, foreign_tag_count, tag_containers)
                VALUES (1, '/tmp/music/fgn/01.flac', 'fgn/01.flac', '/tmp/music/fgn', '01.flac', 0, 3, '["flac_foreign_riff_id3"]')
                """
            )
            src.executemany(
                "INSERT INTO file_tags (file_id, tag_source, is_foreign, tag_order, normalized_key, value_text) VALUES (1, 'flac_foreign_riff_id3', 1, ?, ?, ?)",
                [(0, "title", "Track One"), (1, "tracknumber", "01"), (2, "discnumber", "1/2")],
            )
            # File 2: hybrid FLAC (Section B) missing native discnumber, has foreign discnumber
            src.execute(
                """
                INSERT INTO files (id, abs_path, rel_path, dir_path, filename, native_tag_count, foreign_tag_count, tag_containers)
                VALUES (2, '/tmp/music/fgn/02.flac', 'fgn/02.flac', '/tmp/music/fgn', '02.flac', 2, 1, '["vorbis","flac_foreign_riff_id3"]')
                """
            )
            src.executemany(
                "INSERT INTO file_tags (file_id, tag_source, is_foreign, tag_order, normalized_key, value_text) VALUES (2, ?, ?, ?, ?, ?)",
                [
                    ("vorbis", 0, 0, "title", "Track Two"),
                    ("vorbis", 0, 1, "tracknumber", "2"),
                    ("flac_foreign_riff_id3", 1, 0, "discnumber", "2/2"),
                ],
            )
            # Reconciled track/disc numbers differ so any Section C overwrite is obvious
            src.executemany(
                "INSERT INTO track_reconciliation (id, file_id, album_id, source, match_method, remote_title, remote_track, remote_disc) VALUES (?, ?, 1, 'musicbrainz', 'track_pos', ?, ?, ?)",
                [(1, 1, "Remote One", 99, 9), (2, 2, "Remote Two", 88, 8)],
            )

        _, rows = self._build_synthetic_staging_run(setup)
        by_ft = {(r["source_file_id"], r["tag_key"]): r for r in rows}

        self.assertEqual(by_ft[(1, "TRACKNUMBER")]["action"], "promote_from_foreign")
        self.assertEqual(by_ft[(1, "TRACKNUMBER")]["proposed_value"], "01")
        self.assertEqual(by_ft[(1, "DISCNUMBER")]["action"], "promote_from_foreign")
        self.assertEqual(by_ft[(1, "DISCNUMBER")]["proposed_value"], "1/2")
        self.assertEqual(by_ft[(2, "DISCNUMBER")]["action"], "promote_from_foreign")
        self.assertEqual(by_ft[(2, "DISCNUMBER")]["proposed_value"], "2/2")

    def test_production_credits_merge_preserves_existing_holders(self) -> None:
        def setup(src: sqlite3.Connection) -> None:
            src.execute(
                """
                INSERT INTO albums (id, dir_path, track_count, tag_origin, local_album, local_albumartist, local_genre)
                VALUES (1, '/tmp/music/jazz', 1, 'native', 'Kind of Blue', 'Miles Davis', 'Jazz')
                """
            )
            src.execute(
                """
                INSERT INTO gemini_adjudications (album_id, best_catalog_choice, best_catalog_confidence, auto_enrich_safe_prob, primary_genre_category)
                VALUES (1, 'local', 0.9, 0.9, 'jazz')
                """
            )
            src.execute(
                """
                INSERT INTO files (id, abs_path, rel_path, dir_path, filename, native_tag_count, foreign_tag_count)
                VALUES (1, '/tmp/music/jazz/01.flac', 'jazz/01.flac', '/tmp/music/jazz', '01.flac', 6, 0)
                """
            )
            src.executemany(
                "INSERT INTO file_tags (file_id, tag_source, is_foreign, tag_order, normalized_key, value_text) VALUES (1, 'vorbis', 0, ?, ?, ?)",
                [
                    (0, "title", "So What"),
                    (1, "album", "Kind of Blue"),
                    (2, "albumartist", "Miles Davis"),
                    (3, "artist", "Miles Davis; Bob (producer); Teo Macero (producer); Stan Tonkel (engineer)"),
                    (4, "producer", "George Avakian; Bob"),
                    (5, "engineer", "Stan Tonkel"),
                ],
            )

        _, rows = self._build_synthetic_staging_run(setup)
        by_key = {r["tag_key"]: r for r in rows if r["source_file_id"] == 1}

        self.assertEqual(by_key["ARTIST"]["proposed_value"], "Miles Davis")
        self.assertIn("PRODUCER", by_key)
        self.assertEqual(by_key["PRODUCER"]["action"], "update")
        self.assertEqual(by_key["PRODUCER"]["current_value"], "George Avakian; Bob")
        self.assertEqual(by_key["PRODUCER"]["proposed_value"], "George Avakian; Bob; Teo Macero")
        self.assertNotIn("ENGINEER", by_key)


class TestBuildStagingDatabaseInvariants(unittest.TestCase):
    prop_db_path: Path
    _tmpdir: tempfile.TemporaryDirectory[str]
    conn: sqlite3.Connection
    orig: sqlite3.Connection

    @classmethod
    def setUpClass(cls) -> None:
        if not ORIG_DB.is_file() or not CACHE_DB.is_file():
            raise unittest.SkipTest(
                "Local music_catalog.db / reconcile_cache.db not present (local-library integration fixture)"
            )
        cls._tmpdir = tempfile.TemporaryDirectory()
        cls.prop_db_path = Path(cls._tmpdir.name) / "test_proposed_consolidated.db"
        orig_sha_before = bpe.sha256_file(ORIG_DB)
        bpe.build_staging_database(ORIG_DB, CACHE_DB, cls.prop_db_path)
        orig_sha_after = bpe.sha256_file(ORIG_DB)
        assert orig_sha_before == orig_sha_after, "Source music_catalog.db was modified!"
        cls.conn = sqlite3.connect(f"file:{cls.prop_db_path}?mode=ro", uri=True)
        cls.conn.row_factory = sqlite3.Row
        cls.orig = sqlite3.connect(f"file:{ORIG_DB}?mode=ro", uri=True)
        cls.orig.row_factory = sqlite3.Row

    @classmethod
    def tearDownClass(cls) -> None:
        if hasattr(cls, "conn"):
            cls.conn.close()
        if hasattr(cls, "orig"):
            cls.orig.close()
        if hasattr(cls, "_tmpdir"):
            cls._tmpdir.cleanup()

    def test_schema_and_tag_format_mapping(self) -> None:
        self.assertEqual(self.conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        self.assertEqual(len(self.conn.execute("PRAGMA foreign_key_check").fetchall()), 0)
        alb_cnt = self.conn.execute("SELECT COUNT(*) FROM proposed_albums").fetchone()[0]
        self.assertGreater(alb_cnt, 400)
        mapped = {
            r[0]
            for r in self.conn.execute(
                "SELECT canonical_key FROM tag_format_mapping WHERE canonical_key IN ('PRODUCER', 'ENGINEER', 'ARRANGER')"
            )
        }
        self.assertEqual(mapped, {"PRODUCER", "ENGINEER", "ARRANGER"})

    def test_zero_movementnumber_gt_movementtotal(self) -> None:
        bad_cwp = self.conn.execute(
            """
            SELECT source_album_id, source_file_id, proposed_work, proposed_movement_number, proposed_movement_total
            FROM classical_work_part_issues
            WHERE proposed_movement_number IS NOT NULL
              AND proposed_movement_total IS NOT NULL
              AND proposed_movement_number > proposed_movement_total
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in bad_cwp], [])

        bad_staged = self.conn.execute(
            """
            SELECT mn.source_album_id, mn.source_file_id, mn.proposed_value AS mn, mt.proposed_value AS mt
            FROM proposed_file_tags mn
            JOIN proposed_file_tags mt
              ON mt.source_file_id = mn.source_file_id AND mt.tag_key = 'MOVEMENTTOTAL'
            WHERE mn.tag_key = 'MOVEMENTNUMBER'
              AND mn.action != 'remove_noise' AND mt.action != 'remove_noise'
              AND CAST(mn.proposed_value AS INTEGER) > CAST(mt.proposed_value AS INTEGER)
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in bad_staged], [])

    def test_catalognumber_barcode_date_hygiene(self) -> None:
        bad_cat = self.conn.execute(
            """
            SELECT source_album_id, source_file_id, action, proposed_value
            FROM proposed_file_tags
            WHERE tag_key = 'CATALOGNUMBER'
              AND action != 'remove_noise'
              AND LOWER(TRIM(COALESCE(proposed_value, ''))) IN ('[none]', 'none', 'n/a', 'null', 'unknown', '')
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in bad_cat], [])

        # Local [none] in catalog (#132, #308 etc.) must either be replaced or staged remove_noise
        local_none_fids = [
            r[0]
            for r in self.orig.execute(
                """
                SELECT f.id FROM files f JOIN v_audio_summary s ON s.file_id = f.id
                WHERE f.is_audio = 1 AND LOWER(TRIM(COALESCE(s.catalognumber, ''))) = '[none]'
                """
            )
        ]
        if local_none_fids:
            placeholders = ",".join("?" for _ in local_none_fids)
            staged_none = self.conn.execute(
                f"SELECT source_file_id, action, proposed_value FROM proposed_file_tags WHERE tag_key = 'CATALOGNUMBER' AND source_file_id IN ({placeholders})",
                local_none_fids,
            ).fetchall()
            self.assertEqual(len(staged_none), len(local_none_fids))
            for r in staged_none:
                self.assertNotEqual((r["proposed_value"] or "").strip().lower(), "[none]")

        for r in self.conn.execute(
            "SELECT source_album_id, source_file_id, tag_key, proposed_value FROM proposed_file_tags "
            "WHERE tag_key IN ('DATE', 'ORIGINALDATE') AND action != 'remove_noise'"
        ):
            self.assertEqual(
                r["proposed_value"],
                audio_io.sanitize_date(r["proposed_value"]),
                f"Invalid staged {r['tag_key']} on album #{r['source_album_id']}: {r['proposed_value']!r}",
            )

        for r in self.conn.execute(
            "SELECT source_album_id, source_file_id, proposed_value FROM proposed_file_tags "
            "WHERE tag_key = 'BARCODE' AND action != 'remove_noise'"
        ):
            self.assertEqual(
                r["proposed_value"],
                audio_io.sanitize_barcode(r["proposed_value"]),
                f"Invalid staged BARCODE on album #{r['source_album_id']}: {r['proposed_value']!r}",
            )

    def test_unicode_genre_entity_and_conductor_hygiene(self) -> None:
        placeholders = ",".join("?" for _ in CORE_TEXT_FIELDS)
        for r in self.conn.execute(
            f"""
            SELECT source_album_id, source_file_id, tag_key, proposed_value
            FROM proposed_file_tags
            WHERE tag_key IN ({placeholders})
              AND action != 'remove_noise'
              AND proposed_value IS NOT NULL
            """,
            CORE_TEXT_FIELDS,
        ):
            val = r["proposed_value"]
            self.assertNotIn("\u2010", val, f"U+2010 in {r['tag_key']} album #{r['source_album_id']}: {val!r}")
            self.assertNotIn("\u2011", val, f"U+2011 in {r['tag_key']} album #{r['source_album_id']}: {val!r}")
            self.assertNotIn("\xa0", val, f"NBSP in {r['tag_key']} album #{r['source_album_id']}: {val!r}")
            self.assertNotIn("\u3000", val, f"IDSP in {r['tag_key']} album #{r['source_album_id']}: {val!r}")
            self.assertEqual(val, val.strip(), f"Untrimmed whitespace in {r['tag_key']} album #{r['source_album_id']}: {val!r}")

        # Zero Classique/Other/Miscellaneous/Sound staged GENRE
        for r in self.conn.execute(
            "SELECT source_album_id, proposed_value FROM proposed_file_tags "
            "WHERE tag_key = 'GENRE' AND action != 'remove_noise'"
        ):
            val = r["proposed_value"]
            self.assertEqual(val, audio_io.normalize_genre(val), f"Non-canonical GENRE on album #{r['source_album_id']}: {val!r}")
            self.assertNotIn((val or "").casefold(), {"classique", "other", "miscellaneous", "sound"})

        # Zero Maria-João Pires fragmentation in staged tags or proposed_albums
        pires_bad = self.conn.execute(
            """
            SELECT source_album_id, tag_key, proposed_value
            FROM proposed_file_tags
            WHERE tag_key IN ('ALBUMARTIST', 'ARTIST', 'COMPOSER', 'CONDUCTOR')
              AND proposed_value LIKE '%Maria-João Pires%'
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in pires_bad], [])
        pires_alb_bad = self.conn.execute(
            "SELECT source_album_id, proposed_albumartist FROM proposed_albums WHERE proposed_albumartist LIKE '%Maria-João Pires%'"
        ).fetchall()
        self.assertEqual([dict(r) for r in pires_alb_bad], [])

        # Zero uncanonicalized DENON / impulse! / B-Gram in staged LABEL
        bad_labels = self.conn.execute(
            """
            SELECT source_album_id, proposed_value
            FROM proposed_file_tags
            WHERE tag_key = 'LABEL' AND action != 'remove_noise'
              AND proposed_value IN ('DENON', 'impulse!', 'B-Gram', 'B-Gram RECORDS')
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in bad_labels], [])

        # Whitespace-only local CONDUCTOR (#337, #351) must be staged as remove_noise (or replaced)
        ws_cond_fids = [
            r[0]
            for r in self.orig.execute(
                """
                SELECT f.id FROM files f JOIN v_audio_summary s ON s.file_id = f.id
                WHERE f.is_audio = 1 AND s.conductor IS NOT NULL AND TRIM(s.conductor) = ''
                """
            )
        ]
        if ws_cond_fids:
            ph = ",".join("?" for _ in ws_cond_fids)
            staged_cond = self.conn.execute(
                f"SELECT source_file_id, action, proposed_value FROM proposed_file_tags WHERE tag_key = 'CONDUCTOR' AND source_file_id IN ({ph})",
                ws_cond_fids,
            ).fetchall()
            self.assertEqual(len(staged_cond), len(ws_cond_fids))

    def test_multidisc_recovery_and_carmen_fantasie_order(self) -> None:
        # Multi-disc untagged/missing-disc albums (#48, #115, #301, #168) must receive DISCNUMBER
        for aid, expect_dsf in ((48, True), (115, True), (301, True), (168, False)):
            rows = self.conn.execute(
                """
                SELECT proposed_value, audio_format
                FROM proposed_file_tags
                WHERE source_album_id = ? AND tag_key = 'DISCNUMBER' AND action != 'remove_noise'
                """,
                (aid,),
            ).fetchall()
            trk_cnt = self.conn.execute(
                "SELECT track_count FROM proposed_albums WHERE source_album_id = ?",
                (aid,),
            ).fetchone()[0]
            self.assertEqual(len(rows), trk_cnt, f"Album #{aid} missing DISCNUMBER on some tracks")
            if expect_dsf:
                for r in rows:
                    self.assertRegex(r["proposed_value"], r"^\d+/\d+$")

        # Non-numeric garbage DISCNUMBER (#314, #315, #46, #96) must be replaced with clean numeric values
        for aid in (314, 315, 46, 96):
            rows = self.conn.execute(
                """
                SELECT proposed_value
                FROM proposed_file_tags
                WHERE source_album_id = ? AND tag_key = 'DISCNUMBER' AND action = 'update'
                """,
                (aid,),
            ).fetchall()
            self.assertGreater(len(rows), 0, f"Album #{aid} did not recover garbage DISCNUMBER")
            for r in rows:
                self.assertRegex(r["proposed_value"], r"^\d+$")

        # #45 Carmen-Fantasie: Track 6 (Introduction) must be movement 1/5, Tracks 7..10 must be 2/5..5/5
        carmen_rows = self.conn.execute(
            """
            SELECT c.filename, c.proposed_work, c.proposed_movement_number, c.proposed_movement_total,
                   t_num.proposed_value AS staged_mvt_num, t_tot.proposed_value AS staged_mvt_tot
            FROM classical_work_part_issues c
            LEFT JOIN proposed_file_tags t_num
              ON t_num.source_file_id = c.source_file_id AND t_num.tag_key = 'MOVEMENTNUMBER'
            LEFT JOIN proposed_file_tags t_tot
              ON t_tot.source_file_id = c.source_file_id AND t_tot.tag_key = 'MOVEMENTTOTAL'
            WHERE c.source_album_id = 45
              AND (c.proposed_work LIKE '%Carmen%' OR c.filename LIKE '%Introduction%' OR c.filename LIKE '%Moderato%' OR c.filename LIKE '%Lento%')
            ORDER BY c.filename
            """
        ).fetchall()
        by_fn = {r["filename"]: dict(r) for r in carmen_rows}
        intro = [v for k, v in by_fn.items() if "Introduction" in k]
        self.assertEqual(len(intro), 1, f"Expected 1 Introduction track on #45, got {by_fn}")
        self.assertEqual(intro[0]["proposed_movement_number"], 1)
        self.assertEqual(intro[0]["proposed_movement_total"], 5)
        self.assertEqual(intro[0]["staged_mvt_num"], "1")
        self.assertEqual(intro[0]["staged_mvt_tot"], "5")

        roman_expected = {
            "I. Moderato": 2,
            "II. Lento assai": 3,
            "III. Allegro moderato": 4,
            "IV. Moderato": 5,
        }
        for needle, exp_num in roman_expected.items():
            matched = [v for k, v in by_fn.items() if needle in k]
            self.assertEqual(len(matched), 1, f"Expected 1 track matching {needle!r} on #45, got {by_fn}")
            self.assertEqual(matched[0]["proposed_movement_number"], exp_num)
            self.assertEqual(matched[0]["proposed_movement_total"], 5)
            self.assertEqual(matched[0]["staged_mvt_num"], str(exp_num))
            self.assertEqual(matched[0]["staged_mvt_tot"], "5")

        # Titled albums missing TRACKNUMBER (#89, #164, #214, #412, #413) must recover TRACKNUMBER
        for aid in (89, 164, 214, 412, 413):
            miss_local = self.orig.execute(
                """
                SELECT f.id FROM files f
                JOIN albums a ON a.dir_path = f.dir_path
                JOIN v_audio_summary s ON s.file_id = f.id
                WHERE a.id = ? AND f.is_audio = 1 AND (s.tracknumber IS NULL OR TRIM(s.tracknumber) = '')
                """,
                (aid,),
            ).fetchall()
            if miss_local:
                fids = [r[0] for r in miss_local]
                ph = ",".join("?" for _ in fids)
                rec_rows = self.conn.execute(
                    f"SELECT source_file_id, proposed_value FROM proposed_file_tags WHERE tag_key = 'TRACKNUMBER' AND source_file_id IN ({ph})",
                    fids,
                ).fetchall()
                self.assertEqual(len(rec_rows), len(fids), f"Album #{aid} failed to recover missing TRACKNUMBER")
                for r in rec_rows:
                    self.assertRegex(r["proposed_value"], r"^\d+$")

    def test_dates_194_220_and_proposed_albums_hygiene(self) -> None:
        # #194 swapped date 2005-15-10 -> 2005-10-15; #220 multi-date 1994; 1998-10-12 -> 1998-10-12
        d194 = self.conn.execute(
            "SELECT DISTINCT proposed_value FROM proposed_file_tags WHERE source_album_id = 194 AND tag_key = 'DATE'"
        ).fetchall()
        self.assertEqual([r[0] for r in d194], ["2005-10-15"])
        d220 = self.conn.execute(
            "SELECT DISTINCT proposed_value FROM proposed_file_tags WHERE source_album_id = 220 AND tag_key = 'DATE'"
        ).fetchall()
        self.assertEqual([r[0] for r in d220], ["1998-10-12"])
        pa220 = self.conn.execute(
            "SELECT proposed_date, proposed_originaldate FROM proposed_albums WHERE source_album_id = 220"
        ).fetchone()
        self.assertEqual(tuple(pa220), ("1998-10-12", "1998-10-12"))

        # Album-level summary table hygiene & ReviewStore compatibility
        for r in self.conn.execute("SELECT * FROM proposed_albums"):
            for col in ("proposed_album", "proposed_albumartist", "proposed_composer", "proposed_label"):
                val = r[col]
                if val is not None:
                    self.assertNotIn("\u2010", val)
                    self.assertNotIn("\xa0", val)
                    self.assertEqual(val, val.strip())
            if r["proposed_catno"] is not None:
                self.assertEqual(r["proposed_catno"], audio_io.sanitize_catalognumber(r["proposed_catno"]))
            if r["proposed_barcode"] is not None:
                self.assertEqual(r["proposed_barcode"], audio_io.sanitize_barcode(r["proposed_barcode"]))
            if r["proposed_date"] is not None:
                self.assertEqual(r["proposed_date"], audio_io.sanitize_date(r["proposed_date"]))
            if r["proposed_originaldate"] is not None:
                self.assertEqual(r["proposed_originaldate"], audio_io.sanitize_date(r["proposed_originaldate"]))
            if r["proposed_genre"] is not None:
                self.assertEqual(r["proposed_genre"], audio_io.normalize_genre(r["proposed_genre"]))

        stats = review_ui.ReviewStore(ORIG_DB, self.prop_db_path).get_stats()
        self.assertGreater(stats["counts"]["total_albums"], 400)

    def test_never_split_and_multivalue_artists(self) -> None:
        # 伍佰 & China Blue must never be split into 伍佰; China Blue
        bad_wubai = self.conn.execute(
            """
            SELECT source_album_id, tag_key, proposed_value
            FROM proposed_file_tags
            WHERE tag_key IN ('ALBUMARTIST', 'ARTIST')
              AND (proposed_value LIKE '%伍佰;%' OR proposed_value LIKE '%; China Blue%')
            """
        ).fetchall()
        self.assertEqual([dict(r) for r in bad_wubai], [])


if __name__ == "__main__":
    unittest.main()
