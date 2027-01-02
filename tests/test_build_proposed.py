"""Integration and unit tests for consolidated build_proposed_enrichment.py."""

from __future__ import annotations

import re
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

    def test_short_composer_name(self) -> None:
        cases = {
            "Ludwig van Beethoven": "Beethoven",
            "Johann Sebastian Bach": "Bach",
            "Bach, Johann Sebastian": "Bach",
            "J.S. Bach": "Bach",
            "Carl Philipp Emanuel Bach": "C.P.E. Bach",
            "Richard Strauss": "R. Strauss",
            "Johann Strauss II": "J. Strauss II",
            "Robert Schumann": "Schumann",
            "Clara Schumann": "C. Schumann",
            "Ralph Vaughan Williams": "Vaughan Williams",
            "Johann Sebastian Bach; Ferruccio Busoni": "Bach/Busoni",
            "Pyotr Ilyich Tchaikovsky, Felix Mendelssohn": "Tchaikovsky/Mendelssohn",
            "Zhanhao He": "Zhanhao He",
            "ブラームス": "ブラームス",
            None: "",
        }
        for composer, expected in cases.items():
            with self.subTest(composer=composer):
                self.assertEqual(bpe.short_composer_name(composer), expected)

    def test_short_title_examples_in_readme(self) -> None:
        readme = (Path(bpe.__file__).parent / "README.md").read_text(encoding="utf-8")
        section = readme.split("### 6. Short Titles for Small Displays\n")[1].split("\n## ")[0]
        rows = re.findall(r"^\| `(.+?)` \| `(.+?)` \| `(.+?)` \| `(.+?)` \|$", section, re.M)
        examples = [row for row in rows if row[0] != "COMPOSER"]
        self.assertGreaterEqual(len(examples), 8)
        for composer, work, part, expected in examples:
            with self.subTest(work=work, part=part):
                self.assertEqual(bpe.short_title(work, part, None, composer), expected)

    def test_short_title_edge_cases(self) -> None:
        beethoven = "Ludwig van Beethoven"
        bach = "Johann Sebastian Bach"
        cases = {
            "spelling of numbers and keys": [
                (beethoven, "Piano Sonata No.31 in Ab, op.110", "II. Allegro molto", "Beethoven: Piano Sonata 31 op.110 - II"),
                (bach, "Keyboard Concerto No 7. in G Minor", "1. Allegro", "Bach: Keyboard Concerto 7 - I"),
                ("Franz Schubert", "Sonate B-Dur, D 960", "1. Molto moderato", "Schubert: Sonate D 960 - I"),
                (beethoven, "Sonate no 31 en la bémol majeur, op. 110", "1. Moderato", "Beethoven: Sonate 31 op.110 - I"),
                ("贝多芬", "D大调小提琴协奏曲 作品61", "2. Larghetto", "贝多芬: 小提琴协奏曲 作品61 - II"),
                ("ブラームス", "ヴァイオリン・ソナタ 第1番 ト長調 作品78", "1. Vivace", "ブラームス: ヴァイオリン・ソナタ 第1番 作品78 - I"),
            ],
            "nickname before the catalog number": [
                (beethoven, 'Piano Sonata No. 17 in D minor ("Tempest"), Op. 31/2', "2. Adagio", 'Beethoven: Piano Sonata 17 op.31/2 "Tempest" - II'),
                (beethoven, '"Triple Concert" in C major Op. 56', "I. Allegro", "Beethoven: Triple Concert op.56 - I"),
            ],
            "composer repeated in WORK": [
                (beethoven, "Beethoven Piano Sonata No. 6 in F major, Op. 10 No. 2", "1. Allegro", "Beethoven: Piano Sonata 6 op.10 no.2 - I"),
                (bach, "J.S. Bach: Partita No. 2 in C minor, BWV 826", "4. Sarabande", "Bach: Partita 2 BWV 826 - 4. Sarabande"),
            ],
            "scoring": [
                (beethoven, "Concerto for Violin and Orchestra in D major, Op. 61", "1. Allegro", "Beethoven: Violin Concerto op.61 - I"),
                (bach, "Sonata for Violin Solo No. 1 in G minor, BWV 1001", "1. Adagio", "Bach: Solo Violin Sonata 1 BWV 1001 - I"),
                ("Johannes Brahms", "Concerto for violin, cello & orchestra in A minor, Op. 102", "2. Andante", "Brahms: Concerto for violin, cello & orchestra op.102 - II"),
                ("Maurice Ravel", "Valses nobles, M. 61 (Version for Piano)", "1. Modéré", "Ravel: Valses nobles M. 61 (Version for Piano) - 1. Modéré"),
            ],
            "movements": [
                (beethoven, "Symphony No. 5 in C minor, Op. 67", "III. Allegro; IV. Finale", "Beethoven: Symphony 5 op.67 - III-IV"),
                (beethoven, "Symphony No. 5 in C minor, Op. 67", "Allegro con brio", "Beethoven: Symphony 5 op.67 - Allegro con brio"),
                (beethoven, "Bagatelles, Op. 126", "IV. B Minor. Presto", "Beethoven: Bagatelles op.126 - IV. Presto"),
                ("Johannes Brahms", "Intermezzi, Op. 117", "1. in E flat major", "Brahms: Intermezzi op.117 - 1. in E flat major"),
                ("Maurice Ravel", "Miroirs, M. 43 No.", "1. Noctuelles", "Ravel: Miroirs M. 43 - 1. Noctuelles"),
            ],
        }
        for topic, examples in cases.items():
            for composer, work, part, expected in examples:
                with self.subTest(topic, work=work, part=part):
                    self.assertEqual(bpe.short_title(work, part, None, composer), expected)
                    self.assertTrue(bpe.is_short_title(expected, work, part, None))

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


class TestClassicalWorkPolish(unittest.TestCase):
    def _make_synthetic_dbs(
        self,
        tmpdir: Path,
        albums_spec: list[tuple[str, str, list[dict[str, str | None]]]],
    ) -> tuple[Path, Path]:
        orig_db = tmpdir / "orig.db"
        prop_db = tmpdir / "prop.db"
        conn = sqlite3.connect(str(orig_db))
        conn.executescript(
            """
            CREATE TABLE scan_runs (id INTEGER PRIMARY KEY, root_dir TEXT);
            INSERT INTO scan_runs VALUES (1, '/tmp/Music');
            CREATE TABLE albums (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dir_path TEXT NOT NULL,
                is_podcast INTEGER DEFAULT 0,
                track_count INTEGER DEFAULT 0,
                formats TEXT DEFAULT 'FLAC',
                tag_origin TEXT DEFAULT 'native',
                local_album TEXT,
                local_albumartist TEXT,
                local_composer TEXT,
                local_date TEXT,
                local_label TEXT,
                local_catno TEXT,
                local_barcode TEXT,
                local_genre TEXT
            );
            CREATE TABLE files (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dir_path TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                abs_path TEXT NOT NULL,
                filename TEXT NOT NULL,
                file_size INTEGER DEFAULT 1000,
                mtime_ns INTEGER DEFAULT 1000,
                is_audio INTEGER DEFAULT 1,
                audio_format TEXT DEFAULT 'FLAC',
                codec TEXT DEFAULT 'flac'
            );
            CREATE TABLE file_tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                file_id INTEGER NOT NULL,
                is_foreign INTEGER DEFAULT 0,
                tag_order INTEGER DEFAULT 0,
                normalized_key TEXT NOT NULL,
                value_text TEXT
            );
            """
        )
        for dir_path, album_name, tracks in albums_spec:
            conn.execute(
                "INSERT INTO albums (dir_path, track_count, local_album, local_genre) VALUES (?, ?, ?, 'Classical')",
                (dir_path, len(tracks), album_name),
            )
            for idx, tr in enumerate(tracks, start=1):
                fn = tr.get("_fn") or f"{idx:02d}.flac"
                rel = f"{dir_path}/{fn}"
                cur = conn.execute(
                    "INSERT INTO files (dir_path, rel_path, abs_path, filename) VALUES (?, ?, ?, ?)",
                    (dir_path, rel, f"/tmp/Music/{rel}", fn),
                )
                fid = cur.lastrowid
                order = 0
                for k, v in tr.items():
                    if k.startswith("_") or v is None:
                        continue
                    conn.execute(
                        "INSERT INTO file_tags (file_id, tag_order, normalized_key, value_text) VALUES (?, ?, ?, ?)",
                        (fid, order, k.lower(), v),
                    )
                    order += 1
        conn.commit()
        conn.close()
        return orig_db, prop_db

    def _read_staged(self, prop_db: Path) -> dict[tuple[str, str], tuple[str, str | None]]:
        conn = sqlite3.connect(str(prop_db))
        out = {
            (r[0], r[1]): (r[2], r[3])
            for r in conn.execute(
                "SELECT rel_path, tag_key, action, proposed_value FROM proposed_file_tags"
            )
        }
        conn.close()
        return out

    def test_short_titles_are_staged_and_survive_later_polish(self) -> None:
        violin = "Violin Concerto in D major, Op. 61"
        tracks = [
            {"title": f"{violin}: I. Allegro ma non troppo", "work": violin, "part": "1. Allegro ma non troppo"},
            {"title": f"L. v. Beethoven: {violin}: II. Larghetto", "work": violin, "part": "2. Larghetto"},
            {"title": f"{violin}: III. Rondo (1962 Recording)", "work": violin, "part": "3. Rondo"},
        ]
        intermezzi = [
            {"title": f"{w}: Andante", "work": w, "part": "Andante"}
            for w in ("Intermezzo No. 1 in E-flat major, Op. 117", "Intermezzo No. 1 in A minor, Op. 118")
        ]
        for album in (tracks, intermezzi):
            for number, track in enumerate(album, 1):
                track.update(tracknumber=str(number), composer="Ludwig van Beethoven")
        # Two tracks of one movement need its name as well
        sonata = {"work": "Sonata, Op. 5", "composer": "Ludwig van Beethoven"}
        intermezzi += [
            {**sonata, "title": "Sonata, Op. 5: I. Adagio", "part": "1. Adagio", "tracknumber": "3"},
            {**sonata, "title": "Sonata, Op. 5: I. Presto", "part": "1. Presto", "tracknumber": "4"},
            {"title": "Sonata, Op. 6: I. Allegro", "work": "Sonata, Op. 6", "part": "1. Allegro", "tracknumber": "5"},
        ]
        expected = {
            "Violin/01.flac": "Beethoven: Violin Concerto op.61 - I",
            "Violin/02.flac": "Beethoven: Violin Concerto op.61 - II",
            "Intermezzi/01.flac": "Beethoven: Intermezzo 1 op.117 - Andante",
            "Intermezzi/02.flac": "Beethoven: Intermezzo 1 op.118 - Andante",
            "Intermezzi/03.flac": "Beethoven: Sonata op.5 - 1. Adagio",
            "Intermezzi/04.flac": "Beethoven: Sonata op.5 - 1. Presto",
        }
        with tempfile.TemporaryDirectory() as td:
            albums = [("Violin", "Violin Concerto", tracks), ("Intermezzi", "Intermezzi", intermezzi)]
            orig_db, prop_db = self._make_synthetic_dbs(Path(td), albums)
            bpe.build_classical_polish_staging_database(orig_db, prop_db, short_titles=True)
            ops = self._read_staged(prop_db)
            titles = {rel: value for (rel, key), (_, value) in ops.items() if key == "TITLE"}
            # Track 3 names a recording that WORK and PART lack, so its title is not shortened
            self.assertNotIn("op.61", titles.pop("Violin/03.flac", ""))
            # Without COMPOSER, the title cannot start with the composer
            self.assertNotIn("op.6", titles.pop("Intermezzi/05.flac", ""))
            self.assertEqual(titles, expected)

            for (rel, key), (_, value) in ops.items():
                album = {"Violin": tracks, "Intermezzi": intermezzi}[rel.split("/")[0]]
                album[int(rel[-7:-5]) - 1][key.lower()] = value
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(Path(td), albums)
            bpe.build_classical_polish_staging_database(orig_db, prop_db)
            self.assertFalse([k for k in self._read_staged(prop_db) if k[1] == "TITLE"])

    def test_wave1_splits_composer_work_leaked_and_truncated_parts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "Oistrakh",
                        "Bach Concertos",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Johann Sebastian Bach",
                                "title": "Concerto for Two Violins in D minor, BWV1043 - I. Vivace",
                                "work": "Double Concerto for 2 Violins, Strings, and Continuo in D Minor, BWV 1043",
                                "part": "1. Vivace",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Johann Sebastian Bach",
                                "title": "Concerto for Two Violins in D minor, BWV1043 - II. Largo ma non tanto",
                                "work": "Concerto for 2 Violins in D Minor, BWV 1043",
                                "part": "2. Largo ma non tanto",
                            },
                            {
                                "tracknumber": "3",
                                "composer": "Johann Sebastian Bach",
                                "title": "Concerto for Two Violins in D minor, BWV1043 - III. Allegro",
                                "work": "Double Concerto for 2 Violins, Strings, and Continuo in D Minor, BWV 1043",
                                "part": "3. Allegro",
                            },
                        ],
                    ),
                    (
                        "Johannsson",
                        "Piano Works",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Jóhann Jóhannsson",
                                "title": "Jóhann Jóhannsson: Bað (Performed on Piano)",
                                "work": "Jóhann Jóhannsson",
                                "part": "1. Bað\xa0(Performed on Piano)",
                                "movementnumber": "1",
                                "movementtotal": "2",
                            },
                        ],
                    ),
                    (
                        "BlueHour",
                        "Blue Hour",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Felix Mendelssohn",
                                "title": "Songs without Words, Book 7 (6), Op. 85 - No. 6 Allegretto con moto (Arr. Ottensamer)",
                                "work": "Songs without Words",
                                "section": "Book 7",
                                "part": "1. (6), Op. 85 - No. 6 Allegretto con moto (Arr. Ottensamer )",
                                "movementnumber": "1",
                                "movementtotal": "2",
                            },
                        ],
                    ),
                    (
                        "PoulencAndPaganini",
                        "Concertos",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Francis Poulenc",
                                "title": "Concerto in D minor for Two Pianos & Orchestra - I. Allegro ma non troppo",
                                "work": "Concerto for Two Pianos and Orchestra in D Minor",
                                "part": "1. Allegro Ma Non ...",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Niccolò Paganini",
                                "title": "Violin Concerto no. 3 in E major: I. Introduzione: Andantino - Allegro marziale",
                                "work": "Violin Concerto No. 3 in E major, MS 50",
                                "part": "1. Revised by Henryk Szeryng",
                            },
                            {
                                "tracknumber": "3",
                                "composer": "Giuseppe Verdi",
                                "title": 'Aida: "O Re, pei sacri Numi" … "Gloria all Egitto"',
                                "work": "Aida, opera",
                                "part": "14. O Re, pei sacri Numi' Gloria all Egitto...",
                            },
                        ],
                    ),
                    (
                        "ArgerichBach",
                        "Bach Partita",
                        [
                            {"tracknumber": "1", "composer": "Johann Sebastian Bach", "title": "Partita No. 2 in C Minor, BWV 826 I. Sinfonia", "work": "Partita for keyboard No. 2 in C minor, BWV 826 (BC L2)", "part": "1. Allemande"},
                            {"tracknumber": "2", "composer": "Johann Sebastian Bach", "title": "Partita No. 2 in C Minor, BWV 826 II. Allemande", "work": "Partita for keyboard No. 2 in C minor, BWV 826 (BC L2)", "part": "2. Courante"},
                            {"tracknumber": "3", "composer": "Johann Sebastian Bach", "title": "Partita No. 2 in C Minor, BWV 826 III. Courante", "work": "Partita for keyboard No. 2 in C minor, BWV 826 (BC L2)", "part": "3. Sarabande"},
                            {"tracknumber": "4", "composer": "Johann Sebastian Bach", "title": "Partita No. 2 in C Minor, BWV 826 IV. Sarabande", "work": "Partita for keyboard No. 2 in C minor, BWV 826 (BC L2)", "part": "4. Air"},
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            # Oistrakh BWV 1043 Track 2 unified
            self.assertEqual(
                ops[("Oistrakh/02.flac", "WORK")],
                ("update", "Double Concerto for 2 Violins, Strings, and Continuo in D Minor, BWV 1043"),
            )
            self.assertEqual(
                ops[("Oistrakh/02.flac", "TITLE")],
                ("update", "Double Concerto for 2 Violins, Strings, and Continuo in D Minor, BWV 1043: 2. Largo ma non tanto"),
            )
            # Johannsson standalone work, composer prefix stripped, spurious PART/MOVEMENT* removed
            self.assertEqual(ops[("Johannsson/01.flac", "WORK")], ("update", "Bað (Performed on Piano)"))
            self.assertEqual(ops[("Johannsson/01.flac", "TITLE")], ("update", "Bað (Performed on Piano)"))
            self.assertEqual(ops[("Johannsson/01.flac", "PART")], ("remove_noise", None))
            self.assertEqual(ops[("Johannsson/01.flac", "MOVEMENTTOTAL")], ("remove_noise", None))
            # Blue Hour unwrapped opus prefix
            self.assertEqual(ops[("BlueHour/01.flac", "WORK")], ("update", "Songs without Words, Book 7, Op. 85"))
            self.assertEqual(ops[("BlueHour/01.flac", "SECTION")], ("remove_noise", None))
            self.assertEqual(ops[("BlueHour/01.flac", "PART")], ("update", "No. 6, Allegretto con moto (Arr. Ottensamer)"))
            # Poulenc truncated ellipsis restored & Paganini editor credit replaced; Verdi ellipsis untouched
            self.assertEqual(ops[("PoulencAndPaganini/01.flac", "PART")], ("update", "1. Allegro ma non troppo"))
            self.assertEqual(ops[("PoulencAndPaganini/02.flac", "PART")], ("update", "1. Introduzione: Andantino - Allegro marziale"))
            self.assertNotIn(("PoulencAndPaganini/03.flac", "PART"), ops)
            # Argerich shifted Baroque movements restored
            self.assertEqual(ops[("ArgerichBach/01.flac", "PART")], ("update", "1. Sinfonia"))
            self.assertEqual(ops[("ArgerichBach/04.flac", "PART")], ("update", "4. Sarabande"))

    def test_wave2_nicknames_noise_attacca_and_cycle_consolidation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "ChopinNicknames",
                        "Chopin Etudes",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Frédéric Chopin",
                                "title": 'Études (12), Op. 10 - No. 1 in C Major "Waterfall"',
                                "work": "12 Études, Op. 10",
                                "part": "No. 1 in C Major",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Frédéric Chopin",
                                "title": 'Études (12), Op. 25 - No. 1 in A-Flat Major "Harp Study"',
                                "work": "12 Études, Op. 25",
                                "part": 'No. 1 in A-Flat Major "Aeolian Harp"',
                            },
                        ],
                    ),
                    (
                        "PolliniCD07",
                        "Chopin Preludes",
                        [
                            {"tracknumber": str(n), "composer": "Frédéric Chopin", "title": f"Prélude Op.28 No.{n} in C Major - Agitato", "work": f"Prélude Op.28 No.{n} in C Major", "part": "Agitato"}
                            for n in range(1, 5)
                        ],
                    ),
                    (
                        "NoiseAndAttacca",
                        "Mixed",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Richard Strauss",
                                "title": "Also sprach Zarathustra, Op. 30 - Prelude (Sonnenaufgang)",
                                "work": "Also sprach Zarathustra, Op. 30",
                                "part": "1. Prelude. Sonnenaufgang (Recorded 1973)",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Béla Bartók",
                                "title": "Piano Concerto No. 1 in A major, Sz. 83, BB 91- 2. Andante - Allegro - attaca?",
                                "work": "Piano Concerto No. 1 in A major, Sz. 83, BB 91",
                                "part": "2. Andante - Allegro - attaca:",
                            },
                            {
                                "tracknumber": "3",
                                "composer": "Robert Schumann",
                                "title": "Kinderszenen: No. 7 (Recorded February 1, 1968) [Version 1] - Remastered",
                                "work": "Kinderszenen, op. 15",
                                "part": "No. 7, Träumerei (Recorded February 1, 1968) [Version 1] - Remastered",
                            },
                            {
                                "tracknumber": "4",
                                "composer": "Dmitri Shostakovich",
                                "title": "Piano Concerto No. 1 in C minor, Op. 35 - III. Moderato - (attacca)",
                                "work": "Piano Concerto No. 1 in C minor, Op. 35",
                                "part": "3. Moderato - (Attacca)",
                            },
                            {
                                "tracknumber": "5",
                                "composer": "Ludwig van Beethoven",
                                "title": "Piano Sonata No. 26 in E-Flat Major, Op. 81a: 2. Abwesenheit. Andante espressivo",
                                "work": 'Piano Sonata No. 26 in E-Flat Major, Op. 81a "Les adieux"',
                                "part": "2. Abwesenheit. Andante espressivo –",
                            },
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            # Nickname preserved without duplicating synonym
            self.assertEqual(ops[("ChopinNicknames/01.flac", "PART")], ("update", 'No. 1 in C Major "Waterfall"'))
            self.assertEqual(ops[("ChopinNicknames/01.flac", "TITLE")], ("update", '12 Études, Op. 10: No. 1 in C Major "Waterfall"'))
            self.assertNotIn(("ChopinNicknames/02.flac", "PART"), ops)
            self.assertEqual(ops[("ChopinNicknames/02.flac", "TITLE")], ("update", '12 Études, Op. 25: No. 1 in A-Flat Major "Aeolian Harp"'))
            # Consolidated Op. 28 Préludes
            self.assertEqual(ops[("PolliniCD07/01.flac", "WORK")], ("update", "24 Préludes, Op. 28"))
            self.assertEqual(ops[("PolliniCD07/01.flac", "PART")], ("update", "No. 1 in C Major. Agitato"))
            self.assertEqual(ops[("PolliniCD07/01.flac", "MOVEMENTTOTAL")], ("add", "4"))
            # Noise stripped, attacca preserved & normalized to '- attacca', bare trailing dash stripped
            self.assertEqual(ops[("NoiseAndAttacca/01.flac", "PART")], ("update", "1. Prelude. Sonnenaufgang"))
            self.assertEqual(ops[("NoiseAndAttacca/02.flac", "PART")], ("update", "2. Andante - Allegro - attacca"))
            self.assertEqual(ops[("NoiseAndAttacca/03.flac", "PART")], ("update", "No. 7, Träumerei [Version 1]"))
            self.assertEqual(ops[("NoiseAndAttacca/04.flac", "PART")], ("update", "3. Moderato - attacca"))
            self.assertEqual(ops[("NoiseAndAttacca/05.flac", "PART")], ("update", "2. Abwesenheit. Andante espressivo"))

    def test_wave1_2_precision_guards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "StravinskyMidName",
                        "Petrushka",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Igor Stravinsky",
                                "title": "Igor Feodorovich Stravinsky: Petrouchka / Tableau I - Fête populaire",
                                "work": "Igor Feodorovich Stravinsky",
                                "part": "1. Petrouchka / Tableau I - Fête populaire",
                            },
                        ],
                    ),
                    (
                        "ArgerichLangSplit",
                        "Prokofiev 3",
                        [
                            {"tracknumber": "1", "composer": "Sergei Prokofiev", "title": "Piano Concerto No. 3 in C major, Op. 26 I. Andante", "work": "Konzert für Klavier und Orchester Nr. 3 C-dur, op. 26", "part": "1. Andante"},
                            {"tracknumber": "2", "composer": "Sergei Prokofiev", "title": "Piano Concerto No. 3 in C major, Op. 26 II. Tema", "work": "Piano Concerto No. 3 in C major, Op. 26", "part": "2. Tema"},
                            {"tracknumber": "3", "composer": "Sergei Prokofiev", "title": "Piano Concerto No. 3 in C major, Op. 26 III. Allegro", "work": "Konzert für Klavier und Orchester Nr. 3 C-dur, op. 26", "part": "3. Allegro"},
                        ],
                    ),
                    (
                        "SafeGuards",
                        'Symphony No. 2 "Resurrection"',
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Gustav Mahler",
                                "title": "First movement: Allegro",
                                "work": 'Symphony No. 2 "Resurrection"',
                                "part": "First movement: Allegro",
                                "movementnumber": "1",
                                "movementtotal": "2",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Gustav Mahler",
                                "title": "Second movement: Andante",
                                "work": 'Symphony No. 2 "Resurrection"',
                                "part": "Second movement: Andante",
                                "movementnumber": "2",
                                "movementtotal": "2",
                            },
                        ],
                    ),
                    (
                        "VocalQuoteGuard",
                        "Die Zauberflöte",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Wolfgang Amadeus Mozart",
                                "title": 'Die Zauberflöte, K. 620: 13. "Es lebe Sarastro"',
                                "work": "Die Zauberflöte, opera, K. 620",
                                "part": "13. Es liebe Sarastro!",
                            },
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            # Middle-name composer in WORK repaired
            self.assertEqual(ops[("StravinskyMidName/01.flac", "WORK")], ("update", "Petrushka"))
            self.assertEqual(ops[("StravinskyMidName/01.flac", "PART")], ("update", "1. Tableau I: Fête populaire"))
            # English beats German even when German sandwiches English
            self.assertEqual(ops[("ArgerichLangSplit/01.flac", "WORK")], ("update", "Piano Concerto No. 3 in C major, Op. 26"))
            self.assertEqual(ops[("ArgerichLangSplit/03.flac", "WORK")], ("update", "Piano Concerto No. 3 in C major, Op. 26"))
            # Multi-track album==work NOT stripped
            self.assertNotIn(("SafeGuards/01.flac", "PART"), ops)
            self.assertNotIn(("SafeGuards/01.flac", "MOVEMENTTOTAL"), ops)
            # Opera aria incipit quote NOT appended as nickname
            self.assertNotIn(("VocalQuoteGuard/01.flac", "PART"), ops)

    def test_wave1_2_zero_information_loss_safeguards(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "PaganiniArranger",
                        "The 6 Violin Concertos",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Niccolò Paganini",
                                "title": "Violin Concerto no. 3 in E major: I. Introduzione: Andantino - Allegro marziale",
                                "work": "Violin Concerto No. 3 in E major, MS 50",
                                "part": "1. Revised by Henryk Szeryng",
                            },
                        ],
                    ),
                    (
                        "HorowitzDatesAndLive",
                        "Horowitz on Television - January 2 & February 1, 1968",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Frédéric Chopin",
                                "originaldate": "1968",
                                "title": "Polonaise No. 5 in F-Sharp Minor, Op. 44 (Recorded January 2, 1968) (Remastered)",
                                "work": "Polonaise No. 5 in F-Sharp Minor, Op. 44 (Recorded January 2, 1968)  (Remastered)",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Sergei Rachmaninoff",
                                "title": "Prelude in G-sharp minor, Op. 32, No. 12 (Live)",
                                "work": "Prelude in G-sharp minor, Op. 32, No. 12 (Live)",
                            },
                        ],
                    ),
                    (
                        "BrendelLiveAndTempos",
                        "Beethoven: The Complete Piano Sonatas",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Ludwig van Beethoven",
                                "title": 'Piano Sonata No. 29 in B-Flat Major, Op. 106 "Hammerklavier" 2. Scherzo. Assai vivace - Presto - Prestissimo - Tempo I (Live In Vienna / 1995)',
                                "work": 'Piano Sonata No. 29 in B flat major ("Hammerklavier"), Op. 106',
                                "part": "2. Scherzo: Assai vivace",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Ludwig van Beethoven",
                                "title": "Piano Sonata No. 1 in F minor, Op. 2 No. 1 - I. Allegro",
                                "work": "Piano Sonata No. 1 in F minor, Op. 2/1",
                                "part": "1. Allegro",
                            },
                        ],
                    ),
                    (
                        "ArrangementsCatalogsTypos",
                        "Mixed Classics",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Sergei Rachmaninoff",
                                "title": "Sonata in G Minor, Op. 19 - III. Andante (Arr. for Violin and Piano)",
                                "work": "Sonata for cello and piano Op. 19",
                                "part": "3. Andante",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Francis Poulenc",
                                "title": "Concerto in D minor for Two Pianos & Orchestra - III. Finale: Allegro molto",
                                "work": "Concerto for Two Pianos and Orchestra in D Minor",
                                "part": "3. Finale. Allegro ...",
                            },
                            {
                                "tracknumber": "3",
                                "composer": "Franz Schubert",
                                "title": "Die schöne Müllerin, D795 - No. 13, Mit dem grünen Lautenbande",
                                "work": "Die schöne Müllerin, D. 795",
                                "part": "13. Mit dem grunen Latenbande",
                            },
                            {
                                "tracknumber": "4",
                                "composer": "Maurice Ravel",
                                "title": "Gaspard de la Nuit, M. 55 I. Ondine",
                                "work": "Gaspard de la nuit",
                                "part": "1. Ondine. Lent",
                            },
                            {
                                "tracknumber": "5",
                                "composer": "Johann Sebastian Bach",
                                "title": "English Suite No. 2 in A Minor, BWV 807 IV. Sarabande - IVa. Les agréments de la même Sarabande",
                                "work": "English Suite, for keyboard No. 2 in A minor, BWV 807",
                                "part": "4. Sarabande",
                            },
                            {
                                "tracknumber": "6",
                                "composer": "Modest Mussorgsky",
                                "title": "Pictures at an Exhibition - The Hut on Fowl's Legs (Baba-Yaga).Allegro con brio",
                                "work": "Pictures at an Exhibition (Kartinki s vïstavski), for piano",
                                "part": "13. Movement IX, La Cabane Sur Des Pattes De Poule - The Hut On Fowl's Legs",
                            },
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            # 1. Stripped editor credit relocated to ARRANGER
            self.assertEqual(ops[("PaganiniArranger/01.flac", "PART")], ("update", "1. Introduzione: Andantino - Allegro marziale"))
            self.assertEqual(ops[("PaganiniArranger/01.flac", "ARRANGER")], ("add", "Henryk Szeryng"))
            # 2. Exact recording date relocated to ORIGINALDATE; (Live) stripped from WORK but kept on TITLE for non-live album
            self.assertEqual(ops[("HorowitzDatesAndLive/01.flac", "ORIGINALDATE")], ("update", "1968-01-02"))
            self.assertEqual(ops[("HorowitzDatesAndLive/01.flac", "WORK")], ("update", "Polonaise No. 5 in F-Sharp Minor, Op. 44"))
            self.assertEqual(ops[("HorowitzDatesAndLive/02.flac", "WORK")], ("update", "Prelude in G-sharp minor, Op. 32, No. 12"))
            self.assertNotIn(("HorowitzDatesAndLive/02.flac", "TITLE"), ops)
            # 3. Full Scherzo tempo + Live In Vienna preserved; Op. 2/1 NOT duplicated with ', Op. 2'
            self.assertEqual(
                ops[("BrendelLiveAndTempos/01.flac", "PART")],
                ("update", "2. Scherzo. Assai vivace - Presto - Prestissimo - Tempo I"),
            )
            self.assertEqual(
                ops[("BrendelLiveAndTempos/01.flac", "TITLE")],
                ("update", 'Piano Sonata No. 29 in B flat major ("Hammerklavier"), Op. 106: 2. Scherzo. Assai vivace - Presto - Prestissimo - Tempo I (Live In Vienna / 1995)'),
            )
            self.assertNotIn(("BrendelLiveAndTempos/02.flac", "WORK"), ops)
            # 4. Arrangement qualifier + key, Poulenc Finale:, Schubert diacritics/typo, Ravel M. 55, Bach Sarabande ornament, Baba-Yaga
            self.assertEqual(ops[("ArrangementsCatalogsTypos/01.flac", "WORK")], ("update", "Sonata for cello and piano in G minor, Op. 19"))
            self.assertEqual(
                ops[("ArrangementsCatalogsTypos/01.flac", "TITLE")],
                ("update", "Sonata for cello and piano in G minor, Op. 19: 3. Andante (Arr. for Violin and Piano)"),
            )
            self.assertEqual(ops[("ArrangementsCatalogsTypos/02.flac", "WORK")], ("update", "Concerto for 2 pianos & orchestra in D minor, FP 61"))
            self.assertEqual(ops[("ArrangementsCatalogsTypos/02.flac", "PART")], ("update", "3. Finale: Allegro molto"))
            self.assertEqual(ops[("ArrangementsCatalogsTypos/03.flac", "PART")], ("update", "13. Mit dem grünen Lautenbande"))
            self.assertEqual(ops[("ArrangementsCatalogsTypos/04.flac", "WORK")], ("update", "Gaspard de la nuit, M. 55"))
            self.assertEqual(
                ops[("ArrangementsCatalogsTypos/05.flac", "PART")],
                ("update", "4. Sarabande - Les agréments de la même Sarabande"),
            )
            self.assertEqual(
                ops[("ArrangementsCatalogsTypos/06.flac", "PART")],
                ("update", "13. Movement IX, La Cabane Sur Des Pattes De Poule - The Hut On Fowl's Legs (Baba-Yaga)"),
            )

    def test_wave1_2_roon_canonical_linking_polish(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "PrevinRoonLink",
                        "Shostakovich & Poulenc",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Dmitri Shostakovich",
                                "title": "Piano Concerto No. 1 in C minor for piano, trumpet & strings, Op. 35 - I. Allegro moderato",
                                "work": "Concerto for Piano and Orchestra No. 1 in C Minor",
                                "part": "1. Allegro Moderato",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Dmitri Shostakovich",
                                "title": "Piano Concerto No. 2 in F major, Op. 102 - I. Allegro",
                                "work": "Concerto for Piano and Orchestra No. 2 in F Major",
                                "part": "1. Allegro",
                            },
                        ],
                    ),
                    (
                        "YsayeRoonLink",
                        "Six Sonatas for Violin Solo, op. 27",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Eugène Ysaÿe",
                                "title": "Six Sonatas for Violin Solo, op. 27: Sonata no. 2 in A minor: 1. Obsession. Prèlude",
                                "work": "Six Sonatas for Violin Solo Op. 27: Sonata No. 2 in A minor",
                                "part": "1. Obsession. Prélude. Poco vivace",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Eugène Ysaÿe",
                                "title": 'Six Sonatas for Violin Solo, op. 27: Sonata no. 3 in D minor “Ballade”',
                                "work": "Six Sonatas for Violin Solo Op. 27",
                                "part": 'Sonata No. 3 in D minor "Ballade"',
                            },
                        ],
                    ),
                    (
                        "DebussyBookII",
                        "Préludes, Book II",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Claude Debussy",
                                "title": "Préludes: Book II: 1. Brouillards",
                                "work": "Préludes, 2e Livre",
                                "section": "Book II",
                                "part": "1. Brouillards. Modéré",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Claude Debussy",
                                "title": "Préludes: Book II: 3. La puerta del vino",
                                "work": "Préludes",
                                "section": "Book II",
                                "part": "3. La puerta del vino",
                            },
                        ],
                    ),
                    (
                        "SchoenbergAndTrad",
                        "Mixed Fixes",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Robert Schumann",
                                "title": "Konzert Fr Klavier U. Orch. Op.42 1. Andante",
                                "work": "Konzert Fr Klavier U. Orch. Op.42",
                                "part": "1. Andante",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "trad.",
                                "title": "trad.: What Child is this? (Greensleeves)",
                                "work": "trad.: What Child is this? (Greensleeves)",
                            },
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            self.assertEqual(
                ops[("PrevinRoonLink/01.flac", "WORK")],
                ("update", "Piano Concerto No. 1, for piano, trumpet & strings, in C minor, Op. 35"),
            )
            self.assertEqual(ops[("PrevinRoonLink/02.flac", "WORK")], ("update", "Piano Concerto No. 2 in F major, Op. 102"))
            self.assertEqual(
                ops[("YsayeRoonLink/01.flac", "WORK")],
                ("update", 'Sonata for violin solo No. 2 in A minor ("Obsession"), Op. 27/2'),
            )
            self.assertEqual(
                ops[("YsayeRoonLink/02.flac", "WORK")],
                ("update", 'Sonata for violin solo No. 3 in D minor ("Ballade"), Op. 27/3'),
            )
            self.assertEqual(ops[("YsayeRoonLink/02.flac", "PART")], ("remove_noise", None))
            self.assertEqual(
                ops[("DebussyBookII/01.flac", "WORK")],
                ("update", "Préludes (12) for piano, Book II, CD 131 (L. 123)"),
            )
            self.assertEqual(ops[("DebussyBookII/01.flac", "SECTION")], ("remove_noise", None))
            self.assertEqual(
                ops[("DebussyBookII/01.flac", "TITLE")],
                ("update", "Préludes (12) for piano, Book II, CD 131 (L. 123): 1. Brouillards. Modéré"),
            )
            self.assertEqual(
                ops[("DebussyBookII/02.flac", "WORK")],
                ("update", "Préludes (12) for piano, Book II, CD 131 (L. 123)"),
            )
            self.assertEqual(ops[("SchoenbergAndTrad/01.flac", "COMPOSER")], ("update", "Arnold Schoenberg"))
            self.assertEqual(ops[("SchoenbergAndTrad/01.flac", "WORK")], ("update", "Piano Concerto, Op. 42"))
            self.assertEqual(ops[("SchoenbergAndTrad/02.flac", "WORK")], ("update", "What Child is this? (Greensleeves)"))
            self.assertEqual(ops[("SchoenbergAndTrad/02.flac", "TITLE")], ("update", "What Child is this? (Greensleeves)"))
            self.assertEqual(ops[("SchoenbergAndTrad/02.flac", "COMPOSER")], ("update", "Traditional"))

    def test_wave1_2_roon_ui_and_full_cloud_cross_check_fixes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            orig_db, prop_db = self._make_synthetic_dbs(
                Path(td),
                [
                    (
                        "MarrinerCD04",
                        "20th Century Classics",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Igor Stravinsky",
                                "title": "Capriccio for Piano & Orchestra: 2. Andante Rapsodico",
                                "work": "Capriccio",
                                "part": "2. 2, Andante rapsodico",
                            },
                            {
                                "tracknumber": "2",
                                "composer": "Dmitri Shostakovich",
                                "title": "Concerto for piano, trumpet & strings: Allegro moderato",
                                "work": "Piano Concerto No. 1 in C minor, Op. 35",
                                "part": "1. Allegro moderato",
                            },
                            {
                                "tracknumber": "3",
                                "composer": "Dmitri Shostakovich",
                                "title": "Concerto for piano, trumpet & strings: Lento",
                                "work": "Concerto for piano, trumpet & strings",
                                "part": "Lento",
                            },
                            {
                                "tracknumber": "4",
                                "composer": "Dmitri Shostakovich",
                                "title": "Concerto for piano, trumpet & strings: Moderato",
                                "work": "Piano Concerto No. 1 in C minor, Op. 35",
                                "part": "3. Moderato -",
                            },
                            {
                                "tracknumber": "5",
                                "composer": "Dmitri Shostakovich",
                                "title": "Concerto for piano, trumpet & strings: Allegro con brio",
                                "work": "Piano Concerto No. 1 in C minor, Op. 35",
                                "part": "4. Allegro con brio",
                            },
                        ],
                    ),
                    (
                        "MixedLiveAlbum",
                        "Arvo Pärt: Tabula Rasa",
                        [
                            {
                                "tracknumber": "1",
                                "composer": "Arvo Pärt",
                                "title": "Tabula rasa - I. Ludus: Con moto (Live)",
                                "work": "Tabula rasa",
                                "part": "1. Ludus. Con moto (Live)",
                            },
                        ],
                    ),
                    (
                        "HorowitzTV/CD 1",
                        "Horowitz on Television - January 2 & February 1, 1968",
                        [
                            {
                                "discnumber": "1",
                                "tracknumber": "1",
                                "title": "Opening Applause (Remastered)",
                                "part": "Opening Applause (Remastered)",
                            },
                            {
                                "discnumber": "1",
                                "tracknumber": "2",
                                "composer": "Frédéric Chopin",
                                "originaldate": "1968",
                                "title": "Polonaise No. 5 in F-Sharp Minor, Op. 44 (Recorded January 2, 1968) (Remastered)",
                                "work": "Polonaise No. 5 in F-Sharp Minor, Op. 44 (Recorded January 2, 1968) (Remastered)",
                            },
                            {
                                "discnumber": "1",
                                "tracknumber": "3",
                                "composer": "Frédéric Chopin",
                                "originaldate": "1968",
                                "title": "Nocturne No. 15 in F Minor, Op. 55, No. 1 (Recorded January 2, 1968) (Remastered)",
                                "work": "Nocturne No. 15 in F Minor, Op. 55, No. 1 (Recorded January 2, 1968) (Remastered)",
                            },
                            {
                                "discnumber": "1",
                                "tracknumber": "4",
                                "composer": "Frédéric Chopin",
                                "originaldate": "1968",
                                "title": "Ballade No. 1 in G Minor, Op. 23 (Recorded January 2, 1968) (Remastered)",
                                "work": "Ballade No. 1 in G Minor, Op. 23 (Recorded January 2, 1968) (Remastered)",
                            },
                        ],
                    ),
                    (
                        "CloudAndOptionalFixes",
                        "Mahler: Kindertotenlieder ((Remastered))",
                        [
                            {
                                "tracknumber": "1",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Anton Webern",
                                "title": "5 Movements for String Quartet, Op. 5 - Arr. by Webern for orch. (1929): 1. Heftig bewegt",
                                "work": "5 Movements, Op. 5",
                                "part": "1. Heftig bewegt - Etwas ruhiger",
                            },
                            {
                                "tracknumber": "2",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Franz Liszt",
                                "artist": "Vincent Genvrin, E.F. Walcker Organ of the Riga Cathedral (Latvia)",
                                "title": "Weinen, Klagen, Sorgen, Zagen, S. 179",
                                "work": "Weinen, Klagen, Sorgen, Zagen, S. 179",
                            },
                            {
                                "tracknumber": "3",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Frédéric Chopin",
                                "title": "Barcarolle in F sharp, Op.60 Chopin: Barcarolle, Op. 60",
                                "work": "Barcarolle in F sharp, Op.60 Chopin",
                                "part": "Barcarolle, Op. 60",
                            },
                            {
                                "tracknumber": "4",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Ludwig van Beethoven",
                                "title": "Piano Sonata no. 28 in A major, op. 101: III. Langsam",
                                "work": "Piano Sonata in A major, Op. 101",
                                "part": "3. Langsam - attacca:",
                            },
                            {
                                "tracknumber": "5",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Franz Schubert",
                                "title": "Fantasy For Piano 4 Hands In F Minor, D. 940: I. Allegro Molto Moderato –",
                                "work": "Fantasia in F minor for piano 4 hands D 940",
                                "part": "1. Allegro molto moderato –",
                            },
                            {
                                "tracknumber": "6",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Claude Debussy",
                                "title": "Préludes: La cathédrale engloutie (The Submerged Cathedral): Profondément calme",
                                "work": "Préludes (12) for piano, Book I, L. 117",
                                "part": 'No. 10, "La cathedrale engloutie" (The Sunken Cathedral)',
                            },
                            {
                                "tracknumber": "7",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Astor Piazzolla",
                                "title": "Estaciónes porteñas: No. 3, Invierno porteño (Arr. Storløkken for Trumpet and Ensemble)",
                                "work": "Estaciónes porteñas",
                                "part": "No. 3, Invierno porteño",
                            },
                            {
                                "tracknumber": "8",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Igor Stravinsky",
                                "artist": "Igor Stravinsky-The Columbia Symphony Orchestra",
                                "title": "Stravinsky - Le Sacre du Printemps - Introduction - Lento",
                                "work": "Le Sacre du printemps (The Rite of Spring), ballet in 2 parts for orchestra",
                                "part": "1. The Adoration of the Earth. Introduction",
                            },
                            {
                                "tracknumber": "9",
                                "album": "Mahler: Kindertotenlieder ((Remastered))",
                                "composer": "Katherine Kennicott Davis, Henry V. Onorati, Harry Simeone",
                                "title": "Katherine Kennicott Davis, Henry V. Onorati, Harry Simeone: The Little Drummer Boy",
                                "work": "Katherine Kennicott Davis, Henry",
                                "part": "5. Onorati, Harry Simeone: The Little Drummer Boy",
                            },
                        ],
                    ),
                ],
            )
            bpe.build_classical_polish_staging_database(orig_db, prop_db, preserve_nicknames=True)
            ops = self._read_staged(prop_db)

            # 1. Marriner CD04 unified Shostakovich Op. 35 across all 4 movements + 2. 2, fix
            self.assertEqual(ops[("MarrinerCD04/01.flac", "PART")], ("update", "2. Andante rapsodico"))
            for tn in ("02", "03", "04", "05"):
                self.assertEqual(
                    ops[(f"MarrinerCD04/{tn}.flac", "WORK")],
                    ("update", "Piano Concerto No. 1, for piano, trumpet & strings, in C minor, Op. 35"),
                )
            self.assertEqual(ops[("MarrinerCD04/03.flac", "PART")], ("update", "2. Lento"))
            self.assertEqual(ops[("MarrinerCD04/03.flac", "MOVEMENTNUMBER")], ("add", "2"))
            self.assertEqual(ops[("MarrinerCD04/03.flac", "MOVEMENTTOTAL")], ("add", "4"))

            # 2. Mixed studio/live album preserves (Live) in PART AND sets native LIVE=1
            self.assertNotIn(("MixedLiveAlbum/01.flac", "PART"), ops)
            self.assertEqual(ops[("MixedLiveAlbum/01.flac", "LIVE")], ("add", "1"))
            self.assertEqual(ops[("MixedLiveAlbum/01.flac", "TITLE")], ("update", "Tabula rasa: 1. Ludus. Con moto (Live)"))

            # 3. Horowitz TV relies on RECORDINGDATE + DISCSUBTITLE + LIVE across ALL tracks including T1-01 applause
            for tn in ("01", "02", "03", "04"):
                self.assertEqual(ops[(f"HorowitzTV/CD 1/{tn}.flac", "DISCSUBTITLE")], ("add", "Recorded January 2, 1968"))
                self.assertEqual(ops[(f"HorowitzTV/CD 1/{tn}.flac", "RECORDINGDATE")], ("add", "1968-01-02"))
                self.assertEqual(ops[(f"HorowitzTV/CD 1/{tn}.flac", "LIVE")], ("add", "1"))

            # 4. Webern WORK+ARRANGER, Liszt S. 673, Argerich trailing surname, Pollini CD59/60/34, Piazzolla, Stravinsky, ALBUM, COMPOSER
            self.assertEqual(
                ops[("CloudAndOptionalFixes/01.flac", "WORK")],
                ("update", "5 Movements for String Quartet, Op. 5 (Arr. by Webern for orch., 1929)"),
            )
            self.assertEqual(ops[("CloudAndOptionalFixes/01.flac", "ARRANGER")], ("add", "Anton Webern"))
            self.assertEqual(ops[("CloudAndOptionalFixes/01.flac", "ALBUM")], ("update", "Mahler: Kindertotenlieder (Remastered)"))
            self.assertEqual(ops[("CloudAndOptionalFixes/02.flac", "WORK")], ("update", "Weinen, Klagen, Sorgen, Zagen, S. 673"))
            self.assertEqual(ops[("CloudAndOptionalFixes/02.flac", "TITLE")], ("update", "Weinen, Klagen, Sorgen, Zagen, S. 673"))
            self.assertEqual(ops[("CloudAndOptionalFixes/03.flac", "WORK")], ("update", "Barcarolle in F sharp, Op. 60"))
            self.assertEqual(ops[("CloudAndOptionalFixes/03.flac", "PART")], ("remove_noise", None))
            self.assertEqual(ops[("CloudAndOptionalFixes/04.flac", "WORK")], ("update", "Piano Sonata No. 28 in A major, Op. 101"))
            self.assertEqual(
                ops[("CloudAndOptionalFixes/05.flac", "TITLE")],
                ("update", "Fantasy For Piano 4 Hands In F Minor, D. 940: I. Allegro Molto Moderato"),
            )
            self.assertEqual(
                ops[("CloudAndOptionalFixes/06.flac", "PART")],
                ("update", 'No. 10, "La cathédrale engloutie" (The Sunken Cathedral). Profondément calme'),
            )
            self.assertEqual(ops[("CloudAndOptionalFixes/07.flac", "WORK")], ("update", "Estaciones porteñas"))
            self.assertEqual(ops[("CloudAndOptionalFixes/07.flac", "ARRANGER")], ("add", "Jarle Storløkken"))
            self.assertEqual(
                ops[("CloudAndOptionalFixes/08.flac", "ARTIST")],
                ("update", "Igor Stravinsky; Columbia Symphony Orchestra"),
            )
            self.assertEqual(
                ops[("CloudAndOptionalFixes/09.flac", "COMPOSER")],
                ("update", "Katherine Kennicott Davis; Henry V. Onorati; Harry Simeone"),
            )


if __name__ == "__main__":
    unittest.main()
