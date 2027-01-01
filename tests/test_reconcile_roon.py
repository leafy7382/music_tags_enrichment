#!/usr/bin/env python3
"""Unit tests for `reconcile_roon.py` helpers (local-tag echo detection and title splitting)."""

from __future__ import annotations

import sqlite3
import unittest

import reconcile_roon as rr


def _make_recon_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE albums (
            id INTEGER PRIMARY KEY,
            dir_path TEXT NOT NULL,
            local_album TEXT
        );
        CREATE TABLE roon_track_reconciliation (
            file_id INTEGER PRIMARY KEY,
            album_id INTEGER NOT NULL,
            roon_album_title TEXT,
            local_title TEXT,
            roon_clean_title TEXT,
            status TEXT NOT NULL
        );
        """
    )
    return conn


class TestLocalTagEchoDetection(unittest.TestCase):
    def test_detects_exact_local_echo_and_ignores_cloud_diffs(self) -> None:
        conn = _make_recon_db()
        conn.executemany(
            "INSERT INTO albums (id, dir_path, local_album) VALUES (?, ?, ?)",
            [
                (1, "Artist/Echoed Album", "Echoed Album"),
                (2, "Artist/Cloud Album", "Local Title"),
                (3, "Artist/Cloud Track Diff", "Same Album"),
                (4, "Artist/Untagged Album", "Untagged Album"),
            ],
        )
        conn.executemany(
            "INSERT INTO roon_track_reconciliation (file_id, album_id, roon_album_title, local_title, roon_clean_title, status) VALUES (?, ?, ?, ?, ?, ?)",
            [
                # Album 1: album + both tracks identical -> echo!
                (101, 1, "Echoed Album", "Sonata No. 1 - I. Allegro", "Sonata No. 1 - I. Allegro", "matched"),
                (102, 1, "Echoed Album", "Sonata No. 1 - II. Adagio", "Sonata No. 1 - II. Adagio", "matched"),
                # Album 2: album title differs -> real cloud data
                (201, 2, "Cloud Title", "Track 1", "Track 1", "matched"),
                # Album 3: album title same, track 2 differs -> real cloud data
                (301, 3, "Same Album", "I. Allegro", "I. Allegro", "matched"),
                (302, 3, "Same Album", "II. Adagio", "Sonata: II. Adagio", "title_diff"),
                # Album 4: untagged local track -> not an echo
                (401, 4, "Untagged Album", None, "Sonata: I. Allegro", "missing_local_title"),
            ],
        )

        echoes = rr.detect_local_tag_echo_albums(conn)
        self.assertEqual([e["album_id"] for e in echoes], [1])
        self.assertEqual(echoes[0]["exact_echo_tracks"], 2)
        self.assertEqual(echoes[0]["comparable_tracks"], 2)

        warn = rr.format_local_tag_echo_warning(echoes, matched_albums=4)
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("1/4 matched album(s)", warn)
        self.assertIn("Artist/Echoed Album", warn)
        self.assertIn("Edit -> Metadata Preference -> 'Prefer Roon'", warn)
        self.assertNotIn("Import Settings", warn)

    def test_large_echo_batch_mentions_global_import_settings(self) -> None:
        echoes = [
            {
                "album_id": i,
                "dir_path": f"Artist/Album {i}",
                "exact_echo_tracks": 5,
                "comparable_tracks": 5,
            }
            for i in range(1, 13)
        ]
        warn = rr.format_local_tag_echo_warning(echoes, matched_albums=15)
        self.assertIsNotNone(warn)
        assert warn is not None
        self.assertIn("12/15 matched album(s)", warn)
        self.assertIn("... and 7 more album(s)", warn)
        self.assertIn("Import Settings to 'Prefer Roon'", warn)

    def test_no_echo_returns_none(self) -> None:
        self.assertIsNone(rr.format_local_tag_echo_warning([], matched_albums=5))


if __name__ == "__main__":
    unittest.main()
