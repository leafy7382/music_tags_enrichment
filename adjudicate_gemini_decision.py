#!/usr/bin/env python3
"""Gemini Decisions API (gemini-decision-2) adjudication pass for music_catalog.db.

Strictly read-only with respect to $HOME/Music (never touches audio files — only
reads/writes SQLite tables in music_catalog.db and caches responses in
reconcile_cache.db without storing any API keys).

Uses the official `google-genai` SDK (`client.decisions.create`) with
`api_version="v1beta"` and `model="gemini-decision-2"` (configurable via --model)
to evaluate a single batched set of closed-ended `noul`, `choice`, and `score`
questions per album:
  - Candidate disambiguation & per-source release verification (filters out
    streaming compilations, wrong performers, or mismatched classical pressings)
  - Calibrated `auto_enrich_safe` gating probability
  - Controlled taxonomy classification (`primary_genre_category`, `classical_epoch`)
  - Metadata QA flags (`is_compilation`, `is_live_recording`,
    `has_swapped_composer_artist`, `has_tag_conflict_or_noise`, `local_tag_quality`)
  - Date source arbitration when local vs. catalog dates disagree
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from google import genai

DEFAULT_MODEL = "gemini-decision-2"

ADJUDICATION_SCHEMA_SQL = """
DROP VIEW IF EXISTS v_adjudicated_albums;
DROP TABLE IF EXISTS gemini_adjudications;

CREATE TABLE gemini_adjudications (
    album_id                    INTEGER PRIMARY KEY REFERENCES albums(id) ON DELETE CASCADE,
    model                       TEXT NOT NULL,
    best_catalog_choice         TEXT,
    best_catalog_confidence     REAL,
    best_catalog_probs_json     TEXT,
    mb_same_release_prob        REAL,
    discogs_same_release_prob   REAL,
    deezer_same_release_prob    REAL,
    itunes_same_release_prob    REAL,
    acoustid_same_release_prob  REAL,
    roon_same_release_prob      REAL,
    auto_enrich_safe_prob       REAL,
    auto_enrich_confidence      REAL,
    primary_genre_category      TEXT,
    primary_genre_confidence    REAL,
    classical_epoch             TEXT,
    classical_epoch_confidence  REAL,
    is_compilation_prob         REAL,
    is_live_recording_prob      REAL,
    swapped_composer_prob       REAL,
    tag_conflict_noise_prob     REAL,
    canonical_date_source       TEXT,
    canonical_date_confidence   REAL,
    local_tag_quality_score     REAL,
    local_tag_quality_conf      REAL,
    input_tokens                INTEGER,
    answers_json                TEXT NOT NULL,
    adjudicated_at              TEXT NOT NULL
);

CREATE INDEX idx_gemini_adj_safe ON gemini_adjudications(auto_enrich_safe_prob);
CREATE INDEX idx_gemini_adj_genre ON gemini_adjudications(primary_genre_category);
CREATE INDEX idx_gemini_adj_choice ON gemini_adjudications(best_catalog_choice);

CREATE VIEW v_adjudicated_albums AS
SELECT
    a.id AS album_id,
    a.dir_path,
    a.track_count,
    a.formats,
    a.tag_origin,
    a.reconciled_status,
    a.best_source AS heuristic_best_source,
    a.best_score AS heuristic_best_score,
    g.model AS decision_model,
    g.best_catalog_choice AS adjudicated_source,
    g.best_catalog_confidence AS adjudicated_source_conf,
    g.auto_enrich_safe_prob,
    CASE
        WHEN g.auto_enrich_safe_prob >= 0.85 AND g.best_catalog_choice != 'other' THEN 'auto_enrich_ready'
        WHEN g.auto_enrich_safe_prob >= 0.55 AND g.best_catalog_choice != 'other' THEN 'needs_review'
        ELSE 'manual_or_unmatched'
    END AS enrichment_gate,
    g.mb_same_release_prob,
    g.discogs_same_release_prob,
    g.deezer_same_release_prob,
    g.itunes_same_release_prob,
    g.acoustid_same_release_prob,
    g.roon_same_release_prob,
    g.primary_genre_category,
    g.classical_epoch,
    g.is_compilation_prob,
    g.is_live_recording_prob,
    g.swapped_composer_prob,
    g.tag_conflict_noise_prob,
    g.canonical_date_source,
    g.local_tag_quality_score,
    a.local_album,
    a.local_albumartist,
    a.local_artist,
    a.local_date,
    a.mb_release_id,
    a.discogs_url
FROM albums a
LEFT JOIN gemini_adjudications g ON g.album_id = a.id
ORDER BY a.dir_path;
"""


def init_decision_cache(cache_path: Path) -> sqlite3.Connection:
    c = sqlite3.connect(str(cache_path), check_same_thread=False)
    c.execute("""
        CREATE TABLE IF NOT EXISTS gemini_decision_cache (
            cache_key TEXT PRIMARY KEY,
            model TEXT NOT NULL,
            response_json TEXT NOT NULL,
            fetched_at TEXT NOT NULL
        )
    """)
    c.commit()
    return c


def build_album_payload(
    album: dict[str, Any],
    tracks: list[dict[str, Any]],
    matches: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any]]:
    """Build concise shared input text and closed-ended question map for one album."""
    lines = [
        "=== LOCAL ALBUM ===",
        f"Folder path: {album['dir_path']}",
        f"Formats: {album['formats']} | Track count in folder: {album['track_count']} | Group track count: {album['group_track_count']}",
        f"Tag origin: {album['tag_origin']}",
        f"Local Album: {album['local_album']}",
        f"Local AlbumArtist: {album['local_albumartist']}",
        f"Local Artist: {album['local_artist']}",
        f"Local Composer: {album['local_composer']}",
        f"Local Date: {album['local_date']} | Genre: {album['local_genre']}",
        f"Local Label: {album['local_label']} | CatNo: {album['local_catno']} (Folder CatNo: {album['folder_catno']}) | Barcode: {album['local_barcode']}",
        f"Embedded IDs: MB={album['embedded_mb_albumid']}, Discogs={album['embedded_discogs_id'] or album['embedded_discogs_url']}, AllMusic={album['embedded_allmusic_url']}",
        "Sample local tracks (up to 12):",
    ]
    for tr in tracks[:12]:
        dur = f"{int(round(tr['duration_sec']))}s" if tr["duration_sec"] else "?"
        lines.append(
            f"  - [{tr['discnumber'] or '-'}:{tr['tracknumber'] or '-'}] title={tr['title']!r} | file={tr['filename']!r} | dur={dur} | artist={tr['artist']!r}"
        )

    lines.append("\n=== RECONCILED CATALOG CANDIDATES ===")
    if not matches:
        lines.append("No external catalog matches were found.")
    else:
        for src in ("musicbrainz", "discogs", "acoustid", "roon", "deezer", "itunes", "web_search"):
            m = matches.get(src)
            if not m:
                continue
            r_tc = m["remote_track_count"]
            tc_delta = (
                f"delta={r_tc - album['group_track_count']:+d}"
                if r_tc is not None
                else "delta=unknown"
            )
            lines.append(
                f"[{src.upper()}] method={m['match_method']} heuristic_score={m['confidence_score']} ({m['confidence_tier']})"
            )
            lines.append(
                f"  title={m['remote_title']!r} | artist={m['remote_artist']!r} | date={m['remote_date']!r} | country={m['remote_country']!r}"
            )
            lines.append(
                f"  label={m['remote_label']!r} | catno={m['remote_catno']!r} | barcode={m['remote_barcode']!r} | format={m['remote_format']!r} | genre={m['remote_genre']!r}"
            )
            lines.append(f"  track_count={r_tc} ({tc_delta})")
            r_tracks = json.loads(m["tracks_json"] or "[]")
            if r_tracks:
                sample_rt = ", ".join(
                    f"{t.get('track')}.{t.get('title')}" for t in r_tracks[:6] if t.get("title")
                )
                lines.append(f"  sample_remote_tracks: {sample_rt}")

    shared_input = "\n".join(lines)

    # Construct independent closed-ended questions following Decisions API best practices
    questions: dict[str, Any] = {}

    if matches:
        choice_criteria: dict[str, str] = {}
        desc_map = {
            "musicbrainz": "MusicBrainz candidate is the most accurate and authoritative match for this local album.",
            "discogs": "Discogs candidate is the most accurate and authoritative match for this local album.",
            "acoustid": "AcoustID acoustic-fingerprint candidate is the most accurate match for this local album.",
            "roon": "Roon Core live library candidate is the most accurate match for this local album.",
            "deezer": "Deezer candidate is the most accurate match for this local album.",
            "itunes": "Apple iTunes candidate is the most accurate match for this local album.",
            "web_search": "Web-search / regional secondhand-catalog candidate is the most accurate match for this local album.",
        }
        for src in ("musicbrainz", "discogs", "acoustid", "roon", "deezer", "itunes", "web_search"):
            if src in matches:
                choice_criteria[src] = desc_map[src]
        choice_criteria["other"] = "None of the listed catalog candidates faithfully matches this local album (wrong work, wrong performer, or unrelated compilation)."

        questions["best_catalog_match"] = {
            "type": "choice",
            "instructions": (
                "Compare the LOCAL ALBUM metadata and sample tracks against the RECONCILED CATALOG CANDIDATES. "
                "Which catalog candidate best represents the exact same album release (preferring authoritative full discography "
                "records like MusicBrainz, Discogs, AcoustID, or Roon over streaming compilations when equally accurate, and selecting 'other' "
                "if none actually matches the local album)?"
            ),
            "criteria": choice_criteria,
        }

        for src, label in (
            ("musicbrainz", "MusicBrainz"),
            ("discogs", "Discogs"),
            ("deezer", "Deezer"),
            ("itunes", "Apple iTunes"),
            ("acoustid", "AcoustID"),
            ("roon", "Roon Core"),
        ):
            if src in matches:
                questions[f"is_{src}_same_release"] = {
                    "type": "noul",
                    "instructions": (
                        f"Does the {label} candidate represent the same album or recording edition as the LOCAL ALBUM "
                        f"(allowing translated titles like German vs English for classical labels, or same album reissue, "
                        f"but rejecting different performers, different works, or unrelated compilation playlists)?"
                    ),
                    "criteria": {
                        "true_description": f"The {label} candidate matches the same album/performers/works (including legitimate localized title editions or reissues of the same album).",
                        "false_description": f"The {label} candidate is a different album, different performer, unrelated streaming playlist/compilation, or wrong work.",
                    },
                }

        questions["auto_enrich_safe"] = {
            "type": "noul",
            "instructions": (
                "Is there at least one catalog candidate that unambiguously matches the LOCAL ALBUM closely enough "
                "that automated metadata enrichment (filling missing label, catalog number, barcode, release IDs, or track titles) "
                "is safe to perform without manual human review?"
            ),
            "criteria": {
                "true_description": "The best catalog match is clearly the exact album/recording and safe for automated tag enrichment.",
                "false_description": "The match is ambiguous, a compilation mismatch, a partial box-set mismatch, or needs human verification before writing tags.",
            },
        }

        # Date arbitration if multiple distinct years exist
        date_criteria: dict[str, str] = {}
        if album["local_date"]:
            date_criteria["local"] = f"Local tag date ({album['local_date']}) is the most accurate release or recording date."
        for src in ("musicbrainz", "discogs", "deezer", "itunes", "web_search"):
            if src in matches and matches[src].get("remote_date"):
                date_criteria[src] = f"{src.title()} date ({matches[src]['remote_date']}) is the most accurate release date."
        if len(date_criteria) >= 2:
            date_criteria["other"] = "None of the dates is clearly reliable or they cannot be reconciled."
            questions["canonical_date_source"] = {
                "type": "choice",
                "instructions": "Which source provides the most reliable canonical release date for this album edition?",
                "criteria": date_criteria,
            }

    questions["primary_genre_category"] = {
        "type": "choice",
        "instructions": "Classify this album into one primary top-level library genre category based on its composer, artists, album title, and tracklist.",
        "criteria": {
            "classical": "Western classical music (orchestral, piano, chamber, opera, vocal art song, baroque/romantic/modern classical).",
            "jazz": "Jazz, jazz trio, jazz vocals, crossover jazz, or classical-jazz (e.g. Jacques Loussier, Bill Evans, Miles Davis, Diana Krall, Keith Jarrett).",
            "chinese_pop_folk": "Mandopop, Cantopop, Taiwanese folk/rock/singer-songwriter (e.g. 蔡琴, 林生祥, 羅大佑, 伍佰, 陳明章, 王菲, 齊秦).",
            "chinese_traditional_orchestral": "Chinese traditional instrumental or Chinese orchestral music (e.g. 彭修文, 劉星, 香港中樂團).",
            "japanese_pop_ost": "Japanese pop, J-Rock, or Japanese film/anime soundtrack (e.g. ZARD, Joe Hisaishi, Kodo).",
            "western_pop_rock_folk": "Western pop, rock, soul, folk, blues, or world music outside jazz/classical.",
            "soundtrack_stage": "Film score, stage soundtrack, or musical theater.",
            "spoken_comedy_podcast": "Spoken word, crosstalk/相聲 (e.g. 表演工作坊), or podcast.",
            "other": "Does not fit any of the categories above.",
        },
    }

    questions["classical_epoch"] = {
        "type": "choice",
        "instructions": "If this album is Western classical music, which musical era/epoch best describes the repertoire?",
        "criteria": {
            "baroque": "Baroque era (~1600–1750, e.g. Bach, Vivaldi, Handel, Couperin, Scarlatti).",
            "classical_era": "Classical era (~1750–1820, e.g. Mozart, Haydn, early/middle Beethoven, Schubert).",
            "romantic": "Romantic era (~1820–1910, e.g. Chopin, Brahms, Schumann, Liszt, Rachmaninoff, Tchaikovsky, Dvorak, Grieg, Mahler, Verdi, Strauss, Paganini).",
            "impressionist": "Impressionist era (e.g. Debussy, Ravel, Satie, Faure).",
            "modern_20c": "20th-century modern classical (e.g. Shostakovich, Stravinsky, Bartok, Prokofiev, Schoenberg, Webern).",
            "contemporary": "Late 20th / 21st-century contemporary classical (e.g. Johann Johannsson, contemporary composers).",
            "mixed_classical": "Classical recital or collection spanning multiple distinct classical eras.",
            "not_classical": "Not Western classical music.",
        },
    }

    questions["is_compilation"] = {
        "type": "noul",
        "instructions": "Is the LOCAL ALBUM a compilation, greatest hits, career retrospective, or multi-artist anthology rather than a standard single album release?",
        "criteria": {
            "true_description": "A compilation, Best Of, Greatest Hits, retrospective, or multi-artist anthology.",
            "false_description": "A standard studio album, live concert album, complete work recording, or single recital program.",
        },
    }

    questions["is_live_recording"] = {
        "type": "noul",
        "instructions": "Does the LOCAL ALBUM represent a live concert, live recital, or live stage recording?",
        "criteria": {
            "true_description": "Recorded live in concert, recital, club, or theater.",
            "false_description": "Studio recording or not indicated as live.",
        },
    }

    questions["has_swapped_composer_artist"] = {
        "type": "noul",
        "instructions": (
            "Do the LOCAL ALBUM tags exhibit artist/composer role problems—such as listing only the dead composer in the "
            "artist/albumartist tag instead of the performer, or dumping multi-line role credits (like 'MainArtist\\nComposer') "
            "into the artist field?"
        ),
        "criteria": {
            "true_description": "Local artist/albumartist is swapped with composer or polluted with multi-line role labels.",
            "false_description": "Local artist/albumartist cleanly identifies the performer(s), or album is completely untagged.",
        },
    }

    questions["has_tag_conflict_or_noise"] = {
        "type": "noul",
        "instructions": (
            "Do the LOCAL ALBUM tags have notable metadata issues such as being completely untagged, having foreign-only tags "
            "(missing native Vorbis tags), garbled/mojibake characters, missing dates/labels, or conflicting album/artist names "
            "relative to the matched catalog?"
        ),
        "criteria": {
            "true_description": "Missing core tags, foreign-only tags, garbled text, or significant discrepancy with catalog.",
            "false_description": "Local tags are clean, native, complete, and consistent with external catalogs.",
        },
    }

    questions["local_tag_quality"] = {
        "type": "score",
        "instructions": "Rate the completeness and cleanliness of the LOCAL ALBUM's existing embedded tags on a 0-to-4 scale.",
        "criteria": [
            "Untagged or broken: no embedded tags at all or severely corrupted text.",
            "Poor or foreign-only: tags only exist in foreign RIFF/AIFF blocks or are missing key fields like artist, date, or genre.",
            "Basic: native title, album, artist, and track numbers are present, but lacks release metadata (label, catalog number, barcode, IDs) or has formatting quirks.",
            "Good: clean native tags with performer/composer, date, genre, and at least some release metadata or catalog IDs.",
            "Archival: complete, accurate native tags including clean classical/jazz credits, label, catalog number/barcode, and authoritative catalog IDs with no conflicts.",
        ],
    }

    return shared_input, questions


def _answer_to_dict(ans: Any) -> dict[str, Any]:
    if hasattr(ans, "model_dump"):
        return ans.model_dump(exclude_none=True)
    if isinstance(ans, dict):
        return ans
    out: dict[str, Any] = {}
    for k in ("type", "noul", "choice", "score", "confidence", "probabilities", "legend"):
        v = getattr(ans, k, None)
        if v is not None:
            out[k] = v
    return out


def adjudicate_library(
    db_path: Path,
    cache_path: Path,
    api_key: str,
    model: str = DEFAULT_MODEL,
    workers: int = 8,
    limit: int | None = None,
) -> None:
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    conn.executescript(ADJUDICATION_SCHEMA_SQL)

    cache_conn = init_decision_cache(cache_path)
    cache_lock = threading.Lock()

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})

    albums = [
        dict(r)
        for r in conn.execute("SELECT * FROM albums WHERE is_podcast = 0 ORDER BY dir_path")
    ]
    if limit:
        albums = albums[:limit]

    # Preload sample tracks & catalog matches for all albums
    tracks_by_dir: dict[str, list[dict[str, Any]]] = {}
    for r in conn.execute("""
        SELECT f.dir_path, f.filename, f.duration_sec, s.title, s.artist, s.tracknumber, s.discnumber
        FROM files f JOIN v_audio_summary s ON s.file_id = f.id
        WHERE f.is_audio = 1
        ORDER BY f.dir_path, f.filename
    """):
        lst = tracks_by_dir.setdefault(r["dir_path"], [])
        if len(lst) < 12:
            lst.append(dict(r))

    matches_by_album: dict[int, dict[str, dict[str, Any]]] = {}
    for r in conn.execute("SELECT * FROM catalog_matches"):
        matches_by_album.setdefault(r["album_id"], {})[r["source"]] = dict(r)

    print(f"Adjudicating {len(albums)} music albums with model={model} (workers={workers})...", flush=True)

    stats = {"cache_hit": 0, "api_call": 0, "errors": 0, "total_input_tokens": 0}
    stats_lock = threading.Lock()

    def process_one(alb: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None, str | None]:
        aid = alb["id"]
        shared_input, questions = build_album_payload(
            alb, tracks_by_dir.get(alb["dir_path"], []), matches_by_album.get(aid, {})
        )
        payload_hash = hashlib.sha256(
            (model + "\n" + shared_input + "\n" + json.dumps(questions, sort_keys=True, ensure_ascii=False)).encode("utf-8")
        ).hexdigest()

        with cache_lock:
            row = cache_conn.execute(
                "SELECT response_json FROM gemini_decision_cache WHERE cache_key = ?",
                (payload_hash,),
            ).fetchone()
        if row is not None:
            with stats_lock:
                stats["cache_hit"] += 1
            return alb, json.loads(row[0]), None

        last_err = None
        for attempt in range(4):
            try:
                res = client.decisions.create(
                    model=model,
                    input=shared_input,
                    questions=questions,
                )
                answers_dict = {k: _answer_to_dict(v) for k, v in (res.answers or {}).items()}
                usage_obj = getattr(res, "usage", None)
                in_tokens = getattr(usage_obj, "total_input_tokens", None) if usage_obj else None
                resp_obj = {"answers": answers_dict, "input_tokens": in_tokens}
                raw_json = json.dumps(resp_obj, ensure_ascii=False)
                with cache_lock:
                    cache_conn.execute(
                        "INSERT OR REPLACE INTO gemini_decision_cache (cache_key, model, response_json, fetched_at) VALUES (?, ?, ?, ?)",
                        (payload_hash, model, raw_json, dt.datetime.now(dt.timezone.utc).isoformat()),
                    )
                    cache_conn.commit()
                with stats_lock:
                    stats["api_call"] += 1
                    stats["total_input_tokens"] += int(in_tokens or 0)
                return alb, resp_obj, None
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                if "429" in last_err or "503" in last_err or "500" in last_err or "RESOURCE_EXHAUSTED" in last_err:
                    time.sleep(1.5 * (2 ** attempt))
                    continue
                break

        with stats_lock:
            stats["errors"] += 1
        return alb, None, last_err

    done = 0
    first_error = None
    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(process_one, alb) for alb in albums]
            for fut in concurrent.futures.as_completed(futs):
                alb, resp_obj, err = fut.result()
                done += 1
                if err is not None:
                    if first_error is None:
                        first_error = err
                        print(f"[ERROR sample] {alb['dir_path']}: {err}", flush=True)
                    continue
                assert resp_obj is not None
                ans = resp_obj["answers"]
                best_cat = ans.get("best_catalog_match") or {}
                auto_safe = ans.get("auto_enrich_safe") or {}
                genre = ans.get("primary_genre_category") or {}
                epoch = ans.get("classical_epoch") or {}
                date_src = ans.get("canonical_date_source") or {}
                qual = ans.get("local_tag_quality") or {}

                conn.execute(
                    """
                    INSERT OR REPLACE INTO gemini_adjudications (
                        album_id, model,
                        best_catalog_choice, best_catalog_confidence, best_catalog_probs_json,
                        mb_same_release_prob, discogs_same_release_prob, deezer_same_release_prob,
                        itunes_same_release_prob, acoustid_same_release_prob, roon_same_release_prob,
                        auto_enrich_safe_prob, auto_enrich_confidence,
                        primary_genre_category, primary_genre_confidence,
                        classical_epoch, classical_epoch_confidence,
                        is_compilation_prob, is_live_recording_prob,
                        swapped_composer_prob, tag_conflict_noise_prob,
                        canonical_date_source, canonical_date_confidence,
                        local_tag_quality_score, local_tag_quality_conf,
                        input_tokens, answers_json, adjudicated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        alb["id"],
                        model,
                        best_cat.get("choice"),
                        best_cat.get("confidence"),
                        json.dumps(best_cat.get("probabilities"), ensure_ascii=False) if best_cat.get("probabilities") else None,
                        (ans.get("is_musicbrainz_same_release") or {}).get("noul"),
                        (ans.get("is_discogs_same_release") or {}).get("noul"),
                        (ans.get("is_deezer_same_release") or {}).get("noul"),
                        (ans.get("is_itunes_same_release") or {}).get("noul"),
                        (ans.get("is_acoustid_same_release") or {}).get("noul"),
                        (ans.get("is_roon_same_release") or {}).get("noul"),
                        auto_safe.get("noul"),
                        auto_safe.get("confidence"),
                        genre.get("choice"),
                        genre.get("confidence"),
                        epoch.get("choice"),
                        epoch.get("confidence"),
                        (ans.get("is_compilation") or {}).get("noul"),
                        (ans.get("is_live_recording") or {}).get("noul"),
                        (ans.get("has_swapped_composer_artist") or {}).get("noul"),
                        (ans.get("has_tag_conflict_or_noise") or {}).get("noul"),
                        date_src.get("choice"),
                        date_src.get("confidence"),
                        qual.get("score"),
                        qual.get("confidence"),
                        resp_obj.get("input_tokens"),
                        json.dumps(ans, ensure_ascii=False),
                        dt.datetime.now(dt.timezone.utc).isoformat(),
                    ),
                )
                if done % 50 == 0 or done == len(albums):
                    conn.commit()
                    print(
                        f"[Gemini Decision] {done}/{len(albums)} albums | "
                        f"api={stats['api_call']} cache={stats['cache_hit']} err={stats['errors']} "
                        f"tokens={stats['total_input_tokens']} ({time.monotonic()-t0:.1f}s)",
                        flush=True,
                    )
        conn.execute("ANALYZE;")
        conn.commit()
    finally:
        cache_conn.close()
        conn.close()

    est_cost = (stats["total_input_tokens"] / 1_000_000.0) * 0.10
    print(
        f"Adjudication complete in {time.monotonic()-t0:.1f}s | "
        f"albums={done}, api_calls={stats['api_call']}, cache_hits={stats['cache_hit']}, "
        f"errors={stats['errors']}, input_tokens={stats['total_input_tokens']} (est ~${est_cost:.4f})",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Gemini Decisions API adjudication pass for music_catalog.db.")
    parser.add_argument("--db", type=Path, default=Path(__file__).resolve().parent / "music_catalog.db")
    parser.add_argument("--cache", type=Path, default=Path(__file__).resolve().parent / "reconcile_cache.db")
    parser.add_argument("--model", type=str, default=DEFAULT_MODEL, help=f"Decision model ID (default: {DEFAULT_MODEL})")
    parser.add_argument("--api-key", type=str, default=os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--limit", type=int, default=None)
    args = parser.parse_args()
    if not args.api_key:
        raise SystemExit("Error: set GEMINI_API_KEY (or GOOGLE_API_KEY) env var or pass --api-key")
    adjudicate_library(args.db, args.cache, args.api_key, model=args.model, workers=args.workers, limit=args.limit)


if __name__ == "__main__":
    main()
