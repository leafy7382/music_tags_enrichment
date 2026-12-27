#!/usr/bin/env python3
"""Read-only AcoustID (Chromaprint) waveform fingerprinting & reconciliation pass.

Uses `ffmpeg -f chromaprint` to compute Chromaprint audio fingerprints strictly
read-only (handles FLAC, DSF/DSD, MP3, M4A, etc.) without modifying any files
in $HOME/Music, then queries the AcoustID API v2 (using ACOUSTID_API_KEY env var)
to identify untagged and unmatched/low-confidence albums and tracks and reconcile
them with MusicBrainz recordings & releases in music_catalog.db.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import sqlite3
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from reconcile_catalogs import (
    CachedRateLimitedHTTP,
    _mb_fetch_full_release,
    _mb_parse_release,
    compute_diffs_and_track_alignment,
    confidence_tier,
    save_match,
    score_candidate,
    parse_year,
    text_similarity,
)

ACOUSTID_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS acoustid_fingerprints (
    file_id             INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    album_id            INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    duration_int        INTEGER NOT NULL,
    acoustid_id         TEXT,
    acoustid_score      REAL,
    mb_recording_id     TEXT,
    mb_recording_title  TEXT,
    mb_recording_artist TEXT,
    candidate_releases  INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL,
    matched_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_acoustid_album ON acoustid_fingerprints(album_id);
CREATE INDEX IF NOT EXISTS idx_acoustid_rec ON acoustid_fingerprints(mb_recording_id);
"""


def init_fp_cache(cache_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(cache_path), check_same_thread=False)
    c.execute("""
        CREATE TABLE IF NOT EXISTS fingerprint_cache (
            abs_path TEXT PRIMARY KEY,
            file_size INTEGER NOT NULL,
            mtime_ns INTEGER NOT NULL,
            duration_int INTEGER NOT NULL,
            fingerprint TEXT NOT NULL,
            computed_at TEXT NOT NULL
        )
    """)
    c.execute("""
        CREATE TABLE IF NOT EXISTS acoustid_lookup_cache (
            fp_key TEXT PRIMARY KEY,
            response_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        )
    """)
    c.commit()
    return c


def compute_chromaprint(
    abs_path: str,
    file_size: int,
    mtime_ns: int,
    duration_sec: float | None,
    cache_conn: sqlite3.Connection,
) -> tuple[int, str] | None:
    """Compute (duration_int, base64_chromaprint) strictly read-only via ffmpeg."""
    row = cache_conn.execute(
        "SELECT duration_int, fingerprint FROM fingerprint_cache WHERE abs_path = ? AND file_size = ? AND mtime_ns = ?",
        (abs_path, file_size, mtime_ns),
    ).fetchone()
    if row is not None:
        return int(row[0]), str(row[1])

    dur_int = max(1, int(round(duration_sec or 0)))
    cmd = [
        "ffmpeg", "-v", "error", "-nostdin",
        "-i", abs_path,
        "-t", "120",
        "-f", "chromaprint", "-fp_format", "base64", "-",
    ]
    try:
        fp = subprocess.check_output(cmd, timeout=30).decode("ascii").strip()
    except Exception:
        return None
    if not fp:
        return None

    cache_conn.execute(
        "INSERT OR REPLACE INTO fingerprint_cache (abs_path, file_size, mtime_ns, duration_int, fingerprint, computed_at) VALUES (?, ?, ?, ?, ?, ?)",
        (abs_path, file_size, mtime_ns, dur_int, fp, dt.datetime.now(dt.timezone.utc).isoformat()),
    )
    cache_conn.commit()
    return dur_int, fp


def lookup_acoustid(
    api_key: str,
    app_name: str,
    duration_int: int,
    fingerprint: str,
    cache_conn: sqlite3.Connection,
    last_call: list[float],
) -> dict[str, Any] | None:
    """Lookup fingerprint on AcoustID API v2 (rate-limited to <= 2.7 req/sec). Never caches API key."""
    fp_key = f"{duration_int}:{fingerprint[:64]}:{len(fingerprint)}"
    row = cache_conn.execute(
        "SELECT response_json FROM acoustid_lookup_cache WHERE fp_key = ?",
        (fp_key,),
    ).fetchone()
    if row is not None:
        return json.loads(row[0])

    for attempt in range(3):
        gap = time.monotonic() - last_call[0]
        if gap < 0.38:
            time.sleep(0.38 - gap)
        params = urllib.parse.urlencode({
            "client": api_key,
            "meta": "recordings releasegroups releases compress",
            "duration": str(duration_int),
            "fingerprint": fingerprint,
        }).encode("utf-8")
        req = urllib.request.Request(
            "https://api.acoustid.org/v2/lookup",
            data=params,
            headers={"User-Agent": f"{app_name}/1.0"},
        )
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                last_call[0] = time.monotonic()
                data = json.loads(raw)
                if data.get("status") == "ok":
                    cache_conn.execute(
                        "INSERT OR REPLACE INTO acoustid_lookup_cache (fp_key, response_json, fetched_at) VALUES (?, ?, ?)",
                        (fp_key, raw, dt.datetime.now(dt.timezone.utc).isoformat()),
                    )
                    cache_conn.commit()
                    return data
                return None
        except urllib.error.HTTPError as e:
            last_call[0] = time.monotonic()
            if e.code in (429, 503, 502, 504):
                time.sleep(1.5 * (2 ** attempt))
                continue
            return None
        except Exception:
            last_call[0] = time.monotonic()
            time.sleep(1.5 * (attempt + 1))
    return None


def run_acoustid_reconciliation(
    db_path: Path,
    cache_path: Path,
    api_key: str,
    app_name: str = "Update_Tag",
    discogs_token: str | None = None,
    mode: str = "untagged_and_unmatched",
    max_tracks_per_dir: int = 5,
) -> None:
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(ACOUSTID_SCHEMA_SQL)

    cache_conn = init_fp_cache(cache_path)
    cache_lock = threading.Lock()
    http = CachedRateLimitedHTTP(
        cache_path,
        min_intervals={"musicbrainz.org": 1.12, "api.discogs.com": 1.05},
    )

    if mode == "adjudicated_gaps":
        targets = [
            dict(r)
            for r in conn.execute("""
                SELECT a.*, g.mb_same_release_prob, g.best_catalog_choice
                FROM albums a
                JOIN gemini_adjudications g ON g.album_id = a.id
                WHERE a.is_podcast = 0
                  AND (
                    g.best_catalog_choice = 'other'
                    OR g.auto_enrich_safe_prob < 0.55
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM acoustid_fingerprints af WHERE af.album_id = a.id
                  )
                ORDER BY CASE WHEN g.best_catalog_choice = 'other' THEN 0 ELSE 1 END, a.dir_path
            """)
        ]
    else:
        targets = [
            dict(r)
            for r in conn.execute("""
                SELECT a.*, NULL AS mb_same_release_prob, NULL AS best_catalog_choice
                FROM albums a
                WHERE a.is_podcast = 0
                  AND (a.tag_origin = 'untagged' OR a.reconciled_status IN ('unmatched', 'low_confidence'))
                ORDER BY CASE WHEN a.tag_origin = 'untagged' THEN 0 ELSE 1 END, a.dir_path
            """)
        ]
    print(f"AcoustID target directories ({mode}): {len(targets)}", flush=True)

    last_call = [0.0]
    total_fps = 0
    matched_fps = 0
    albums_identified = 0

    def fp_one(lf: dict[str, Any]) -> tuple[dict[str, Any], tuple[int, str] | None]:
        with cache_lock:
            row = cache_conn.execute(
                "SELECT duration_int, fingerprint FROM fingerprint_cache WHERE abs_path = ? AND file_size = ? AND mtime_ns = ?",
                (lf["abs_path"], lf["file_size"], lf["mtime_ns"]),
            ).fetchone()
        if row is not None:
            return lf, (int(row[0]), str(row[1]))
        dur_int = max(1, int(round(lf["duration_sec"] or 0)))
        cmd = [
            "ffmpeg", "-v", "error", "-nostdin",
            "-i", lf["abs_path"],
            "-t", "120",
            "-f", "chromaprint", "-fp_format", "base64", "-",
        ]
        try:
            fp = subprocess.check_output(cmd, timeout=30).decode("ascii").strip()
        except Exception:
            return lf, None
        if not fp:
            return lf, None
        with cache_lock:
            cache_conn.execute(
                "INSERT OR REPLACE INTO fingerprint_cache (abs_path, file_size, mtime_ns, duration_int, fingerprint, computed_at) VALUES (?, ?, ?, ?, ?, ?)",
                (lf["abs_path"], lf["file_size"], lf["mtime_ns"], dur_int, fp, dt.datetime.now(dt.timezone.utc).isoformat()),
            )
            cache_conn.commit()
        return lf, (dur_int, fp)

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as fp_pool:
            for idx_alb, alb in enumerate(targets, start=1):
                aid = alb["id"]
                is_untagged = alb["tag_origin"] == "untagged"
                local_files = [
                    dict(r)
                    for r in conn.execute("""
                        SELECT f.id AS file_id, f.abs_path, f.filename, f.file_size, f.mtime_ns, f.duration_sec,
                               s.title
                        FROM files f
                        JOIN v_audio_summary s ON s.file_id = f.id
                        WHERE f.is_audio = 1 AND f.dir_path = ?
                        ORDER BY f.filename
                    """, (alb["dir_path"],))
                ]
                if is_untagged or len(local_files) <= max_tracks_per_dir:
                    files_to_fp = local_files
                else:
                    step = max(1, len(local_files) // max_tracks_per_dir)
                    files_to_fp = local_files[::step][:max_tracks_per_dir]

                # Compute Chromaprint fingerprints in parallel (read-only) for this album's tracks
                fp_results = list(fp_pool.map(fp_one, files_to_fp))

                rel_votes: Counter[str] = Counter()
                rel_meta: dict[str, dict[str, Any]] = {}

                for lf, fp_res in fp_results:
                    if fp_res is None:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO acoustid_fingerprints
                                (file_id, album_id, duration_int, status, matched_at)
                            VALUES (?, ?, 0, 'fp_error', ?)
                            """,
                            (lf["file_id"], aid, dt.datetime.now(dt.timezone.utc).isoformat()),
                        )
                        continue

                    dur_int, fp = fp_res
                    total_fps += 1
                    with cache_lock:
                        data = lookup_acoustid(api_key, app_name, dur_int, fp, cache_conn, last_call)
                    results = (data or {}).get("results") or []
                    if not results:
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO acoustid_fingerprints
                                (file_id, album_id, duration_int, status, matched_at)
                            VALUES (?, ?, ?, 'no_acoustid_match', ?)
                            """,
                            (lf["file_id"], aid, dur_int, dt.datetime.now(dt.timezone.utc).isoformat()),
                        )
                        continue

                    top_res = results[0]
                    ac_id = top_res.get("id")
                    ac_score = float(top_res.get("score") or 0.0)
                    recordings = top_res.get("recordings") or []

                    local_hint = lf["title"] or os.path.splitext(lf["filename"])[0]
                    best_rec = None
                    best_rec_sim = -1.0
                    track_seen_rels: set[str] = set()

                    for res in results:
                        if float(res.get("score") or 0.0) < 0.72:
                            continue
                        for rec in res.get("recordings") or []:
                            rtitle = rec.get("title") or ""
                            rartists = ", ".join(a.get("name", "") for a in rec.get("artists", []))
                            sim = text_similarity(local_hint, rtitle)
                            if sim > best_rec_sim:
                                best_rec_sim = sim
                                best_rec = (rec.get("id"), rtitle, rartists)
                            for rg in rec.get("releasegroups") or []:
                                rg_title = rg.get("title") or ""
                                rg_artists = ", ".join(a.get("name", "") for a in rg.get("artists", []))
                                for rel in rg.get("releases") or []:
                                    rid = rel.get("id")
                                    if not rid:
                                        continue
                                    if rid not in track_seen_rels:
                                        rel_votes[rid] += 1
                                        track_seen_rels.add(rid)
                                    if rid not in rel_meta:
                                        tcnt = rel.get("track_count") or sum(m.get("track_count", 0) for m in rel.get("mediums", []))
                                        rel_meta[rid] = {
                                            "title": rel.get("title") or rg_title,
                                            "artist": rg_artists,
                                            "track_count": tcnt,
                                            "country": rel.get("country"),
                                            "date": (rel.get("date") or {}).get("year"),
                                        }

                    if best_rec is None and recordings:
                        r0 = recordings[0]
                        best_rec = (
                            r0.get("id"),
                            r0.get("title"),
                            ", ".join(a.get("name", "") for a in r0.get("artists", [])),
                        )

                    matched_fps += 1
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO acoustid_fingerprints (
                            file_id, album_id, duration_int, acoustid_id, acoustid_score,
                            mb_recording_id, mb_recording_title, mb_recording_artist,
                            candidate_releases, status, matched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            lf["file_id"],
                            aid,
                            dur_int,
                            ac_id,
                            round(ac_score, 4),
                            best_rec[0] if best_rec else None,
                            best_rec[1] if best_rec else None,
                            best_rec[2] if best_rec else None,
                            len(track_seen_rels),
                            "matched" if best_rec else "acoustid_only",
                            dt.datetime.now(dt.timezone.utc).isoformat(),
                        ),
                    )

                if rel_votes:
                    local_album = alb["local_album"] or alb["query_album"]
                    local_artist = alb["local_albumartist"] or alb["local_artist"] or alb["query_artist"]
                    local_year = parse_year(alb["local_date"])
                    n_fp = max(1, len(files_to_fp))

                    scored_rels = []
                    for rid, votes in rel_votes.most_common(40):
                        rm = rel_meta[rid]
                        vote_frac = votes / n_fp
                        text_sc = score_candidate(
                            local_album,
                            local_artist,
                            alb["group_track_count"],
                            local_year,
                            rm["title"],
                            rm["artist"],
                            rm["track_count"] or None,
                            rm["date"],
                        )
                        combined = round(0.58 * vote_frac + 0.42 * text_sc, 4)
                        if votes >= 2 and rm["track_count"] == alb["group_track_count"]:
                            combined = min(0.99, round(combined + 0.12, 4))
                        scored_rels.append((combined, votes, rid))

                    scored_rels.sort(key=lambda x: (-x[0], -x[1]))
                    top_comb, top_votes, best_rid = scored_rels[0]
                    if top_comb >= 0.50 and (top_votes >= 2 or len(files_to_fp) == 1 or top_comb >= 0.70):
                        full_mb = _mb_fetch_full_release(http, best_rid)
                        if full_mb:
                            final_sc = min(0.99, max(top_comb, 0.90 if top_votes >= 3 else top_comb))
                            ac_match = _mb_parse_release(
                                full_mb,
                                f"acoustid_fp_consensus({top_votes}/{len(files_to_fp)})",
                                final_sc,
                                exact=(top_votes >= 3 and final_sc >= 0.90),
                            )
                            ac_copy = dict(ac_match, source="acoustid")
                            save_match(conn, aid, ac_copy)

                            mb_rejected = alb.get("mb_same_release_prob") is not None and float(alb["mb_same_release_prob"]) < 0.50
                            existing_mb = conn.execute(
                                "SELECT confidence_score FROM catalog_matches WHERE album_id = ? AND source = 'musicbrainz'",
                                (aid,),
                            ).fetchone()
                            if existing_mb is None or mb_rejected or float(existing_mb["confidence_score"]) < final_sc:
                                save_match(conn, aid, ac_match)
                            albums_identified += 1

                conn.commit()
                if idx_alb % 15 == 0 or idx_alb == len(targets):
                    print(
                        f"[AcoustID] {idx_alb}/{len(targets)} dirs processed | "
                        f"fingerprints={total_fps}, acoustic_hits={matched_fps}, albums_resolved={albums_identified} ({time.monotonic()-t0:.1f}s)",
                        flush=True,
                    )

        conn.execute(
            "UPDATE catalog_sites SET reconciled_live = 1, notes = 'Reconciled live via ffmpeg Chromaprint + AcoustID API v2 (app: Update_Tag) across untagged, unmatched, and Gemini-rejected albums.' WHERE slug = 'acoustid'"
        )
        all_albums = [dict(r) for r in conn.execute("SELECT * FROM albums ORDER BY dir_path")]
        for a in all_albums:
            a["sample_isrcs"] = json.loads(a["sample_isrcs_json"] or "[]")
        conn.execute("DELETE FROM reconciliation_diffs;")
        conn.execute("DELETE FROM track_reconciliation;")
        compute_diffs_and_track_alignment(conn, all_albums)
        conn.execute("ANALYZE;")
        conn.commit()
    finally:
        http.close()
        cache_conn.close()
        conn.close()

    print(
        f"AcoustID pass complete in {time.monotonic()-t0:.1f}s: "
        f"{total_fps} fingerprints, {matched_fps} acoustic hits, {albums_identified}/{len(targets)} albums resolved.",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only AcoustID waveform reconciliation for music_catalog.db.")
    parser.add_argument("--db", type=Path, default=Path(__file__).resolve().parent / "music_catalog.db")
    parser.add_argument("--cache", type=Path, default=Path(__file__).resolve().parent / "reconcile_cache.db")
    parser.add_argument("--api-key", type=str, default=os.environ.get("ACOUSTID_API_KEY"))
    parser.add_argument("--app-name", type=str, default="Update_Tag")
    parser.add_argument("--mode", type=str, default="untagged_and_unmatched", choices=["untagged_and_unmatched", "adjudicated_gaps"])
    parser.add_argument("--max-tracks", type=int, default=5)
    args = parser.parse_args()
    if not args.api_key:
        raise SystemExit("Error: set ACOUSTID_API_KEY env var or pass --api-key")
    run_acoustid_reconciliation(args.db, args.cache, args.api_key, app_name=args.app_name, mode=args.mode, max_tracks_per_dir=args.max_tracks)


if __name__ == "__main__":
    main()
