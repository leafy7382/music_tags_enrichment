#!/usr/bin/env python3
"""Calm, focused local Web Review UI for `proposed_enrichment.db`.

SAFETY GUARANTEES:
  - Strictly READ-ONLY toward `$HOME/Music` (only reads local cover art / embedded pictures in `'rb'` mode for display; never modifies any audio or folder file).
  - Opens `music_catalog.db` strictly READ-ONLY (`?mode=ro`).
  - Only writes human review decisions (`review_status`, `reviewer_notes`,
    `review_decision`, `reviewer_override`) into `proposed_enrichment.db`.

Usage:
  .venv/bin/python review_ui.py --bind 0.0.0.0 --port 8780
"""

from __future__ import annotations

import argparse
import datetime as dt
import io
import json
import re
import sqlite3
import threading
import urllib.parse
import urllib.request
from collections import defaultdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3
from mutagen.mp4 import MP4

from build_proposed_enrichment import classify_file_rollout, resolve_target_field

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "review_ui_static"
DEFAULT_ORIG_DB = BASE_DIR / "music_catalog.db"
DEFAULT_PROP_DB = BASE_DIR / "proposed_enrichment.db"
DEFAULT_ROON_URL = "http://127.0.0.1:9335"

ADDITIVE_ID_KEYS = {
    "MUSICBRAINZ_ALBUMID",
    "MUSICBRAINZ_TRACKID",
    "MUSICBRAINZ_RELEASEGROUPID",
    "MUSICBRAINZ_RELEASETRACKID",
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "DISCOGS_RELEASE_ID",
    "ACOUSTID_ID",
    "BARCODE",
    "CATALOGNUMBER",
    "ISRC",
    "ASIN",
    "URL",
    "ITUNES_CDDB_1",
    "ITUNES_CDDB_TRACKNUMBER",
    "RELEASESTATUS",
    "RELEASETYPE",
    "RELEASECOUNTRY",
    "SCRIPT",
}

CLASSICAL_TAG_KEYS = {
    "WORK",
    "SECTION",
    "PART",
    "MOVEMENTNAME",
    "MOVEMENTNUMBER",
    "MOVEMENTTOTAL",
    "GROUPING",
}

ALBUM_PRIMARY_ORDER = [
    "ALBUM",
    "ALBUMARTIST",
    "CONDUCTOR",
    "COMPOSER",
    "DATE",
    "ORIGINALDATE",
    "GENRE",
    "LABEL",
    "CATALOGNUMBER",
    "BARCODE",
    "MEDIA",
    "COUNTRY",
    "COPYRIGHT",
]


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
            (table_name,),
        ).fetchone()
        is not None
    )


class ReviewStore:
    """Thread-safe SQLite access layer: READ-ONLY on music_catalog.db, RW on proposed_enrichment.db."""

    def __init__(self, orig_db: Path, prop_db: Path, roon_url: str = DEFAULT_ROON_URL) -> None:
        self.orig_db = orig_db.expanduser().resolve()
        self.prop_db = prop_db.expanduser().resolve()
        self.roon_url = roon_url.rstrip("/")
        self._write_lock = threading.Lock()
        with self._write_lock:
            c = sqlite3.connect(str(self.prop_db), timeout=30)
            c.execute("PRAGMA journal_mode = WAL;")
            c.execute("PRAGMA synchronous = NORMAL;")
            c.close()

    def _ro_orig(self) -> sqlite3.Connection:
        c = sqlite3.connect(f"file:{self.orig_db}?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _ro_prop(self) -> sqlite3.Connection:
        c = sqlite3.connect(f"file:{self.prop_db}?mode=ro", uri=True, timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def _rw_prop(self) -> sqlite3.Connection:
        c = sqlite3.connect(str(self.prop_db), timeout=30)
        c.row_factory = sqlite3.Row
        return c

    def get_stats(self) -> dict[str, Any]:
        p = self._ro_prop()
        try:
            meta = dict(p.execute("SELECT * FROM source_db_metadata WHERE id = 1").fetchone() or {})
            alb_status = {r["review_status"]: r["c"] for r in p.execute("SELECT review_status, COUNT(*) AS c FROM proposed_albums GROUP BY 1")}
            tag_dec = {r["review_decision"]: r["c"] for r in p.execute("SELECT review_decision, COUNT(*) AS c FROM proposed_file_tags GROUP BY 1")}
            phases = {r["rollout_phase"]: r["c"] for r in p.execute("SELECT rollout_phase, COUNT(*) AS c FROM proposed_albums GROUP BY 1")}
            safe_p1 = dict(
                p.execute("""
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN review_decision = 'approved' THEN 1 ELSE 0 END) AS approved,
                           SUM(CASE WHEN review_decision = 'pending' THEN 1 ELSE 0 END) AS pending
                    FROM proposed_file_tags
                    WHERE rollout_phase = 'phase1_flac' AND requires_review = 0
                """).fetchone()
            )
            counts = {
                "total_albums": p.execute("SELECT COUNT(*) FROM proposed_albums").fetchone()[0],
                "phase1_albums": phases.get("phase1_flac", 0),
                "phase2_albums": sum(v for k, v in phases.items() if k != "phase1_flac"),
                "total_tags": p.execute("SELECT COUNT(*) FROM proposed_file_tags").fetchone()[0],
                "approved_tags": tag_dec.get("approved", 0),
                "pending_tags": tag_dec.get("pending", 0),
                "rejected_tags": tag_dec.get("rejected", 0),
                "total_artwork_promotions": p.execute("SELECT COUNT(*) FROM proposed_artwork_promotions").fetchone()[0],
                "total_foreign_block_strips": p.execute("SELECT COUNT(*) FROM proposed_foreign_block_strips").fetchone()[0],
                "total_alac_to_flac_conversions": p.execute("SELECT COUNT(*) FROM proposed_alac_to_flac_conversions").fetchone()[0],
                "focus_unmatched": p.execute("SELECT COUNT(*) FROM proposed_albums WHERE enrichment_gate = 'manual_or_unmatched'").fetchone()[0],
                "focus_foreign": p.execute("SELECT COUNT(*) FROM foreign_flac_profile").fetchone()[0],
                "focus_untagged": p.execute("SELECT COUNT(*) FROM proposed_albums WHERE tag_origin = 'untagged'").fetchone()[0],
                "focus_dates": p.execute("SELECT COUNT(*) FROM v_review_date_changes").fetchone()[0],
                "focus_classical": p.execute("SELECT COUNT(*) FROM classical_work_part_album_summary").fetchone()[0],
                "focus_mixed_composer": p.execute("SELECT COUNT(*) FROM proposed_albums WHERE proposed_composer LIKE '%;%'").fetchone()[0],
            }
            return {
                "meta": meta,
                "counts": counts,
                "album_status": alb_status,
                "tag_decisions": tag_dec,
                "phases": phases,
                "safe_additive_phase1": safe_p1,
            }
        finally:
            p.close()

    def list_albums(self, params: dict[str, str]) -> dict[str, Any]:
        p = self._ro_prop()
        o = self._ro_orig()
        try:
            where = ["1=1"]
            args: list[Any] = []

            phase = params.get("phase", "all")
            if phase == "phase1":
                where.append("rollout_phase = 'phase1_flac'")
            elif phase == "phase2":
                where.append("rollout_phase != 'phase1_flac'")

            focus = params.get("focus", "pending")
            if focus == "pending":
                where.append("review_status = 'pending_review'")
            elif focus == "has_pending_tags":
                where.append("EXISTS (SELECT 1 FROM proposed_file_tags t WHERE t.source_album_id = proposed_albums.source_album_id AND t.review_decision = 'pending')")
            elif focus == "unmatched":
                where.append("enrichment_gate = 'manual_or_unmatched'")
            elif focus == "foreign":
                where.append("source_album_id IN (SELECT source_album_id FROM foreign_flac_profile)")
            elif focus == "untagged":
                where.append("tag_origin = 'untagged'")
            elif focus == "dates":
                where.append("(COALESCE(local_date,'') != COALESCE(proposed_date,'') OR COALESCE(local_originaldate,'') != COALESCE(proposed_originaldate,''))")
            elif focus == "classical":
                where.append("source_album_id IN (SELECT source_album_id FROM classical_work_part_album_summary)")
            elif focus == "mixed_composer":
                where.append("proposed_composer LIKE '%;%'")
            elif focus == "approved":
                where.append("review_status = 'approved'")
            elif focus == "needs_edit":
                where.append("review_status IN ('needs_edit', 'rejected')")

            if params.get("q"):
                q_raw = params["q"].strip()
                q_id = q_raw.lstrip("#").strip()
                q = f"%{q_raw}%"
                if q_id.isdigit():
                    where.append(
                        "(source_album_id = ? OR dir_path LIKE ? OR COALESCE(local_album,'') LIKE ? OR COALESCE(proposed_album,'') LIKE ? "
                        "OR COALESCE(local_albumartist,'') LIKE ? OR COALESCE(proposed_albumartist,'') LIKE ? "
                        "OR COALESCE(roon_title,'') LIKE ? OR COALESCE(local_composer,'') LIKE ? "
                        "OR COALESCE(proposed_composer,'') LIKE ?)"
                    )
                    args.append(int(q_id))
                    args.extend([q] * 8)
                else:
                    where.append(
                        "(dir_path LIKE ? OR COALESCE(local_album,'') LIKE ? OR COALESCE(proposed_album,'') LIKE ? "
                        "OR COALESCE(local_albumartist,'') LIKE ? OR COALESCE(proposed_albumartist,'') LIKE ? "
                        "OR COALESCE(roon_title,'') LIKE ? OR COALESCE(local_composer,'') LIKE ? "
                        "OR COALESCE(proposed_composer,'') LIKE ?)"
                    )
                    args.extend([q] * 8)

            sql = f"""
                SELECT
                    source_album_id, dir_path, track_count, formats, rollout_phase, tag_origin,
                    primary_genre_category, enrichment_gate, adjudicated_source,
                    review_priority, review_status, reviewer_notes,
                    local_album, proposed_album, local_albumartist, proposed_albumartist,
                    roon_title, roon_artist, proposed_tag_change_count, proposed_artwork_count,
                    (SELECT COUNT(*) FROM proposed_file_tags t WHERE t.source_album_id = proposed_albums.source_album_id AND t.review_decision = 'pending') AS pending_tags,
                    (SELECT COUNT(*) FROM proposed_file_tags t WHERE t.source_album_id = proposed_albums.source_album_id AND t.review_decision = 'approved') AS approved_tags,
                    (SELECT COUNT(*) FROM proposed_file_tags t WHERE t.source_album_id = proposed_albums.source_album_id AND t.requires_review = 1 AND t.review_decision = 'pending') AS pending_review_tags
                FROM proposed_albums
                WHERE {' AND '.join(where)}
                ORDER BY
                    CASE review_status WHEN 'pending_review' THEN 0 WHEN 'needs_edit' THEN 1 WHEN 'approved' THEN 2 ELSE 3 END,
                    CASE review_priority WHEN 'P0_critical' THEN 0 WHEN 'P1_high' THEN 1 WHEN 'P2_medium' THEN 2 ELSE 3 END,
                    pending_review_tags DESC,
                    dir_path
            """
            rows = [dict(r) for r in p.execute(sql, args)]

            img_map: dict[int, str] = {}
            if _has_table(o, "catalog_matches"):
                img_map = {
                    r["album_id"]: r["remote_secondary_id"]
                    for r in o.execute("SELECT album_id, remote_secondary_id FROM catalog_matches WHERE source = 'roon' AND remote_secondary_id IS NOT NULL")
                }
            prob_map = {
                r["source_album_id"]: (r["roon_same_release_prob"] or 0.0)
                for r in p.execute("SELECT source_album_id, roon_same_release_prob FROM proposed_albums")
            }
            for r in rows:
                aid = r["source_album_id"]
                r["roon_image_key"] = img_map.get(aid) if prob_map.get(aid, 0.0) >= 0.70 else None
            return {"total": len(rows), "items": rows}
        finally:
            p.close()
            o.close()

    def get_album_detail(self, source_album_id: int) -> dict[str, Any] | None:
        p = self._ro_prop()
        o = self._ro_orig()
        try:
            alb_row = p.execute("SELECT * FROM proposed_albums WHERE source_album_id = ?", (source_album_id,)).fetchone()
            if alb_row is None:
                return None
            alb = dict(alb_row)
            alb["issues"] = json.loads(alb.pop("issues_json") or "[]")

            adj: dict[str, Any] = {}
            if _has_table(o, "gemini_adjudications"):
                adj = dict(o.execute("SELECT * FROM gemini_adjudications WHERE album_id = ?", (source_album_id,)).fetchone() or {})
            matches = []
            roon_image_key = None
            roon_confirmed = (alb.get("roon_same_release_prob") or 0.0) >= 0.70
            if _has_table(o, "catalog_matches"):
                for mr in o.execute("SELECT * FROM catalog_matches WHERE album_id = ? ORDER BY confidence_score DESC", (source_album_id,)):
                    md = dict(mr)
                    md.pop("tracks_json", None)
                    md["urls"] = json.loads(md.pop("urls_json") or "[]")
                    if roon_confirmed and md["source"] == "roon" and md.get("remote_secondary_id"):
                        roon_image_key = md["remote_secondary_id"]
                    matches.append(md)
            alb["roon_image_key"] = roon_image_key

            # All staged tags for this album
            all_tags = [
                dict(r)
                for r in p.execute("""
                    SELECT id, source_file_id, rel_path, audio_format, rollout_phase,
                           target_container, target_field, tag_key, action,
                           current_value, proposed_value, change_reason, source_provenance,
                           confidence, requires_review, review_decision, reviewer_override
                    FROM proposed_file_tags
                    WHERE source_album_id = ?
                    ORDER BY rel_path, tag_key
                """, (source_album_id,))
            ]

            # Group album-wide identical field changes vs per-track differences!
            # A tag_key is "album-wide" if it's NOT classical/title/tracknumber/sort/trackid and all staged rows share 1 proposed value (or 1 uniform album rule).
            by_key: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for t in all_tags:
                by_key[t["tag_key"]].append(t)

            album_wide_primary: list[dict[str, Any]] = []
            additive_ids_group: list[dict[str, Any]] = []
            per_track_map: dict[int, dict[str, Any]] = {}

            # Preload track metadata from orig DB
            if _has_table(o, "roon_track_reconciliation"):
                orig_tracks = [
                    dict(r)
                    for r in o.execute("""
                        SELECT f.id AS file_id, f.rel_path, f.filename, f.audio_format, f.duration_sec,
                               s.title, s.artist, s.composer, s.tracknumber, s.discnumber,
                               rt.roon_clean_title, rt.roon_work, rt.roon_movement
                        FROM files f
                        JOIN v_audio_summary s ON s.file_id = f.id
                        LEFT JOIN roon_track_reconciliation rt ON rt.file_id = f.id
                        WHERE f.is_audio = 1 AND f.dir_path = ?
                        ORDER BY f.filename
                    """, (alb["dir_path"],))
                ]
            else:
                orig_tracks = [
                    dict(r)
                    for r in o.execute("""
                        SELECT f.id AS file_id, f.rel_path, f.filename, f.audio_format, f.duration_sec,
                               s.title, s.artist, s.composer, s.tracknumber, s.discnumber,
                               NULL AS roon_clean_title, NULL AS roon_work, NULL AS roon_movement
                        FROM files f
                        JOIN v_audio_summary s ON s.file_id = f.id
                        WHERE f.is_audio = 1 AND f.dir_path = ?
                        ORDER BY f.filename
                    """, (alb["dir_path"],))
                ]
            for tr in orig_tracks:
                per_track_map[tr["file_id"]] = {
                    "file_id": tr["file_id"],
                    "filename": tr["filename"],
                    "rel_path": tr["rel_path"],
                    "discnumber": tr["discnumber"],
                    "tracknumber": tr["tracknumber"],
                    "current_title": tr["title"],
                    "current_artist": tr["artist"],
                    "current_composer": tr["composer"],
                    "effective_composer": tr["composer"],
                    "composer_change": None,
                    "roon_work": tr["roon_work"],
                    "roon_movement": tr["roon_movement"],
                    "title_change": None,
                    "classical": {},
                    "other_changes": [],
                }

            for key, rows in by_key.items():
                eff_vals = {(r["reviewer_override"] if r["reviewer_override"] is not None else (r["proposed_value"] or "")) for r in rows}
                cur_vals = {(r["current_value"] or "") for r in rows}
                decs = {r["review_decision"] for r in rows}
                all_approved = decs == {"approved"}
                all_rejected = decs == {"rejected"}
                status_summary = "approved" if all_approved else ("rejected" if all_rejected else ("mixed" if len(decs) > 1 else "pending"))

                # Additive IDs (keep collapsed cleanly out of the user's primary visual path)
                if key in ADDITIVE_ID_KEYS:
                    additive_ids_group.append({
                        "tag_key": key,
                        "target_field": rows[0]["target_field"],
                        "action": rows[0]["action"],
                        "file_count": len(rows),
                        "sample_value": rows[0]["reviewer_override"] or rows[0]["proposed_value"],
                        "distinct_values": len(eff_vals),
                        "requires_review_count": sum(r["requires_review"] for r in rows),
                        "approved_count": sum(1 for r in rows if r["review_decision"] == "approved"),
                        "pending_count": sum(1 for r in rows if r["review_decision"] == "pending"),
                        "status": status_summary,
                        "provenance": rows[0]["source_provenance"],
                    })
                    continue

                # Classical tags always belong grouped by track!
                if key in CLASSICAL_TAG_KEYS:
                    for r in rows:
                        if r["source_file_id"] in per_track_map:
                            per_track_map[r["source_file_id"]]["classical"][key] = r
                    continue

                # TITLE belongs in per-track view!
                if key == "TITLE":
                    for r in rows:
                        if r["source_file_id"] in per_track_map:
                            per_track_map[r["source_file_id"]]["title_change"] = r
                    continue

                # COMPOSER: always attach per-track so every track displays & edits its exact composer;
                # ALSO show 1-click album-wide card ONLY when uniform across ALL tracks of the album!
                if key == "COMPOSER":
                    for r in rows:
                        fid = r["source_file_id"]
                        if fid in per_track_map:
                            per_track_map[fid]["composer_change"] = r
                            eff_c = r["reviewer_override"] if r["reviewer_override"] is not None else r["proposed_value"]
                            per_track_map[fid]["effective_composer"] = eff_c
                    if len(eff_vals) == 1 and len(rows) == len(orig_tracks):
                        cur_display = next(iter(cur_vals)) if len(cur_vals) == 1 else f"({len(cur_vals)} varying local values)"
                        album_wide_primary.append({
                            "tag_key": key,
                            "target_field": rows[0]["target_field"],
                            "action": rows[0]["action"],
                            "file_count": len(rows),
                            "current_value": cur_display or None,
                            "proposed_value": rows[0]["proposed_value"],
                            "effective_value": rows[0]["reviewer_override"] if rows[0]["reviewer_override"] is not None else rows[0]["proposed_value"],
                            "overridden": any(r["reviewer_override"] is not None for r in rows),
                            "change_reason": rows[0]["change_reason"],
                            "provenance": rows[0]["source_provenance"],
                            "approved_count": sum(1 for r in rows if r["review_decision"] == "approved"),
                            "pending_count": sum(1 for r in rows if r["review_decision"] == "pending"),
                            "status": status_summary,
                        })
                    continue

                # Uniform album-wide field (e.g. ALBUM, ALBUMARTIST, CONDUCTOR when all tracks share 1 conductor, DATE, ORIGINALDATE, LABEL, GENRE)
                if len(eff_vals) == 1 and key not in ("TRACKNUMBER", "TITLESORT") and not (key == "CONDUCTOR" and len(rows) < len(orig_tracks)):
                    cur_display = next(iter(cur_vals)) if len(cur_vals) == 1 else f"({len(cur_vals)} varying local values)"
                    album_wide_primary.append({
                        "tag_key": key,
                        "target_field": rows[0]["target_field"],
                        "action": rows[0]["action"],
                        "file_count": len(rows),
                        "current_value": cur_display or None,
                        "proposed_value": rows[0]["proposed_value"],
                        "effective_value": rows[0]["reviewer_override"] or rows[0]["proposed_value"],
                        "overridden": any(r["reviewer_override"] for r in rows),
                        "change_reason": rows[0]["change_reason"],
                        "provenance": rows[0]["source_provenance"],
                        "approved_count": sum(1 for r in rows if r["review_decision"] == "approved"),
                        "pending_count": sum(1 for r in rows if r["review_decision"] == "pending"),
                        "status": status_summary,
                    })
                else:
                    for r in rows:
                        if r["source_file_id"] in per_track_map:
                            per_track_map[r["source_file_id"]]["other_changes"].append(r)

            def _order_key(item: dict[str, Any]) -> tuple[int, str]:
                try:
                    return (ALBUM_PRIMARY_ORDER.index(item["tag_key"]), item["tag_key"])
                except ValueError:
                    return (99, item["tag_key"])

            album_wide_primary.sort(key=_order_key)
            additive_ids_group.sort(key=lambda x: x["tag_key"])

            all_tracks_list = list(per_track_map.values())
            distinct_composers: list[str] = []
            for tr in all_tracks_list:
                tr["has_changes"] = bool(tr["title_change"] or tr["composer_change"] or tr["classical"] or tr["other_changes"])
                ec = (tr["effective_composer"] or "").strip()
                if ec:
                    for part in re.split(r"[;\n]+", ec):
                        pt = part.strip()
                        if pt and pt not in distinct_composers:
                            distinct_composers.append(pt)
            is_mixed_composer = len(distinct_composers) > 1
            per_track_list = [tr for tr in all_tracks_list if tr["has_changes"]]
            show_tracks_expanded = bool(
                is_mixed_composer
                or per_track_list
                or alb.get("primary_genre_category") in ("classical", "chinese_traditional_orchestral")
                or distinct_composers
            )

            foreign_prof_row = p.execute("SELECT * FROM foreign_flac_profile WHERE source_album_id = ?", (source_album_id,)).fetchone()
            foreign_prof = dict(foreign_prof_row) if foreign_prof_row else None

            artwork_summary = dict(
                p.execute("""
                    SELECT COUNT(*) AS total,
                           SUM(CASE WHEN review_decision = 'approved' THEN 1 ELSE 0 END) AS approved,
                           SUM(CASE WHEN review_decision = 'rejected' THEN 1 ELSE 0 END) AS rejected
                    FROM proposed_artwork_promotions WHERE source_album_id = ?
                """, (source_album_id,)).fetchone()
            )
            strip_summary = dict(
                p.execute("""
                    SELECT COUNT(*) AS files,
                           COALESCE(SUM(block_count), 0) AS blocks,
                           COALESCE(SUM(reclaimable_bytes), 0) AS bytes,
                           SUM(CASE WHEN review_decision = 'approved' THEN 1 ELSE 0 END) AS approved
                    FROM proposed_foreign_block_strips WHERE source_album_id = ?
                """, (source_album_id,)).fetchone()
            )
            alac_summary = dict(
                p.execute("""
                    SELECT COUNT(*) AS files,
                           SUM(CASE WHEN review_decision = 'approved' THEN 1 ELSE 0 END) AS approved
                    FROM proposed_alac_to_flac_conversions WHERE source_album_id = ?
                """, (source_album_id,)).fetchone()
            )
            classical_summary_row = p.execute("SELECT * FROM classical_work_part_album_summary WHERE source_album_id = ?", (source_album_id,)).fetchone()

            return {
                "album": alb,
                "adjudication": adj,
                "matches": matches,
                "album_wide_changes": album_wide_primary,
                "additive_ids": additive_ids_group,
                "per_track_changes": per_track_list,
                "all_tracks": all_tracks_list,
                "distinct_composers": distinct_composers,
                "is_mixed_composer": is_mixed_composer,
                "show_tracks_expanded": show_tracks_expanded,
                "total_tracks": len(orig_tracks),
                "foreign_flac_profile": foreign_prof,
                "artwork_summary": artwork_summary,
                "strip_summary": strip_summary,
                "alac_summary": alac_summary,
                "classical_summary": dict(classical_summary_row) if classical_summary_row else None,
            }
        finally:
            p.close()
            o.close()

    def get_album_cover(self, source_album_id: int) -> tuple[bytes, str, str] | None:
        """Return (image_bytes, mime_type, source_label) strictly read-only:
        1. Embedded picture inside the album's own audio file (native FLAC, foreign FLAC ID3 APIC, DSF ID3 APIC, MP4 covr)
        2. Local folder artwork (folder.jpg / cover.jpg / front.jpg / folder.png / cover.png)
        3. Verified Roon artwork ONLY when roon_same_release_prob >= 0.70 (never wrong mismatched editions!).
        """
        p = self._ro_prop()
        o = self._ro_orig()
        try:
            alb = p.execute(
                "SELECT dir_path, roon_same_release_prob FROM proposed_albums WHERE source_album_id = ?",
                (source_album_id,),
            ).fetchone()
            if alb is None:
                return None
            dir_path = alb["dir_path"]
            roon_confirmed = (alb["roon_same_release_prob"] or 0.0) >= 0.70

            # 1. Embedded artwork in the album's own audio files (read-only)
            ep = o.execute(
                """
                SELECT f.abs_path, ep.source, ep.mime_type
                FROM embedded_pictures ep
                JOIN files f ON f.id = ep.file_id
                WHERE f.dir_path = ?
                ORDER BY CASE ep.picture_type_name WHEN 'COVER_FRONT' THEN 0 ELSE 1 END, ep.width DESC, f.filename
                LIMIT 1
                """,
                (dir_path,),
            ).fetchone()
            if ep:
                fpath = Path(ep["abs_path"])
                src = ep["source"]
                mime = ep["mime_type"] or "image/jpeg"
                if fpath.is_file():
                    try:
                        if src == "flac_picture":
                            fl = FLAC(str(fpath))
                            if fl.pictures:
                                pic = next((x for x in fl.pictures if x.type == 3), fl.pictures[0])
                                return bytes(pic.data), pic.mime or mime, "embedded_flac"
                        elif src in ("flac_foreign_aiff_id3_apic", "flac_foreign_riff_id3_apic", "flac_foreign_aiff_id3", "flac_foreign_riff_id3"):
                            fl = FLAC(str(fpath))
                            for blk in fl.metadata_blocks:
                                if blk.code == 2:
                                    bdata = bytes(blk.data)
                                    if bdata[:4] in (b"aiff", b"riff") and bdata[4:8] in (b"ID3 ", b"id3 ") and len(bdata) > 12:
                                        fid3 = ID3(io.BytesIO(bdata[12:]))
                                        apics = [fr for fr in fid3.values() if type(fr).__name__ == "APIC"]
                                        if apics:
                                            ap = next((x for x in apics if getattr(x, "type", 0) == 3), apics[0])
                                            return bytes(ap.data), getattr(ap, "mime", None) or mime, "embedded_foreign_id3"
                        elif src in ("dsf_id3_apic", "id3_apic"):
                            mf = MutagenFile(str(fpath))
                            if mf and mf.tags:
                                apics = [fr for fr in mf.tags.values() if type(fr).__name__ == "APIC"]
                                if apics:
                                    ap = next((x for x in apics if getattr(x, "type", 0) == 3), apics[0])
                                    return bytes(ap.data), getattr(ap, "mime", None) or mime, "embedded_id3"
                        elif src == "mp4_covr":
                            mp = MP4(str(fpath))
                            if mp.tags and "covr" in mp.tags and mp.tags["covr"]:
                                cov = mp.tags["covr"][0]
                                c_mime = "image/png" if getattr(cov, "imageformat", 0) == 14 else "image/jpeg"
                                return bytes(cov), c_mime, "embedded_mp4"
                    except Exception:
                        pass

            # 2. Local folder cover image (read-only)
            img_row = o.execute(
                """
                SELECT abs_path, filename FROM files
                WHERE dir_path = ? AND is_audio = 0
                  AND LOWER(filename) IN ('folder.jpg', 'cover.jpg', 'front.jpg', 'folder.png', 'cover.png', 'front.png')
                ORDER BY CASE LOWER(filename) WHEN 'folder.jpg' THEN 0 WHEN 'cover.jpg' THEN 1 ELSE 2 END
                LIMIT 1
                """,
                (dir_path,),
            ).fetchone()
            if img_row:
                ipath = Path(img_row["abs_path"])
                if ipath.is_file():
                    ctype = "image/png" if ipath.suffix.lower() == ".png" else "image/jpeg"
                    return ipath.read_bytes(), ctype, "folder_image"

            # 3. Verified Roon artwork fallback ONLY when roon_same_release_prob >= 0.70
            if roon_confirmed and _has_table(o, "catalog_matches"):
                rm = o.execute(
                    "SELECT remote_secondary_id FROM catalog_matches WHERE album_id = ? AND source = 'roon' AND remote_secondary_id IS NOT NULL",
                    (source_album_id,),
                ).fetchone()
                if rm and rm["remote_secondary_id"]:
                    key = rm["remote_secondary_id"]
                    try:
                        url = f"{self.roon_url}/api/image/{key}?scale=fit&w=240&h=240"
                        with urllib.request.urlopen(url, timeout=5) as resp:
                            return resp.read(), resp.headers.get("Content-Type", "image/jpeg"), "roon_verified"
                    except Exception:
                        pass
            return None
        finally:
            p.close()
            o.close()

    # ---------- Mutations (STRICTLY ONLY on proposed_enrichment.db!) ----------

    def update_album_review(self, source_album_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        status = payload.get("review_status")
        notes = payload.get("reviewer_notes")
        cascade = payload.get("cascade_tags")
        with self._write_lock:
            c = self._rw_prop()
            try:
                if status in ("pending_review", "approved", "rejected", "needs_edit"):
                    c.execute("UPDATE proposed_albums SET review_status = ? WHERE source_album_id = ?", (status, source_album_id))
                if notes is not None:
                    c.execute("UPDATE proposed_albums SET reviewer_notes = ? WHERE source_album_id = ?", (str(notes), source_album_id))
                if cascade == "all":
                    c.execute("UPDATE proposed_file_tags SET review_decision = 'approved' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = 'approved' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_foreign_block_strips SET review_decision = 'approved' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_alac_to_flac_conversions SET review_decision = 'approved' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE classical_work_part_issues SET review_decision = 'approved' WHERE source_album_id = ?", (source_album_id,))
                elif cascade == "pending_only":
                    c.execute("UPDATE proposed_file_tags SET review_decision = 'approved' WHERE source_album_id = ? AND review_decision = 'pending'", (source_album_id,))
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = 'approved' WHERE source_album_id = ? AND review_decision = 'pending'", (source_album_id,))
                    c.execute("UPDATE proposed_foreign_block_strips SET review_decision = 'approved' WHERE source_album_id = ? AND review_decision = 'pending'", (source_album_id,))
                    c.execute("UPDATE proposed_alac_to_flac_conversions SET review_decision = 'approved' WHERE source_album_id = ? AND review_decision = 'pending'", (source_album_id,))
                    c.execute("UPDATE classical_work_part_issues SET review_decision = 'approved' WHERE source_album_id = ? AND review_decision = 'pending'", (source_album_id,))
                elif cascade == "reject_all":
                    c.execute("UPDATE proposed_file_tags SET review_decision = 'rejected' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = 'rejected' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_foreign_block_strips SET review_decision = 'rejected' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_alac_to_flac_conversions SET review_decision = 'rejected' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE classical_work_part_issues SET review_decision = 'rejected' WHERE source_album_id = ?", (source_album_id,))
                elif cascade == "reset_all":
                    c.execute("DELETE FROM proposed_file_tags WHERE source_album_id = ? AND source_provenance = 'human_override'", (source_album_id,))
                    c.execute("UPDATE proposed_file_tags SET review_decision = 'pending', reviewer_override = NULL WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = 'pending' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_foreign_block_strips SET review_decision = 'pending' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE proposed_alac_to_flac_conversions SET review_decision = 'pending' WHERE source_album_id = ?", (source_album_id,))
                    c.execute("UPDATE classical_work_part_issues SET review_decision = 'pending' WHERE source_album_id = ?", (source_album_id,))
                    self._recompute_album_composer_summary(c, source_album_id)
                c.commit()
                return {"ok": True, "source_album_id": source_album_id}
            finally:
                c.close()

    def _recompute_album_composer_summary(self, prop_conn: sqlite3.Connection, source_album_id: int) -> None:
        """Keep proposed_albums.proposed_composer & proposed_tag_change_count aligned with per-track COMPOSER edits."""
        alb_row = prop_conn.execute("SELECT dir_path FROM proposed_albums WHERE source_album_id = ?", (source_album_id,)).fetchone()
        if not alb_row:
            return
        o = self._ro_orig()
        try:
            orig_rows = o.execute(
                """
                SELECT f.id AS file_id, s.composer
                FROM files f JOIN v_audio_summary s ON s.file_id = f.id
                WHERE f.is_audio = 1 AND f.dir_path = ?
                ORDER BY f.filename
                """,
                (alb_row["dir_path"],),
            ).fetchall()
        finally:
            o.close()
        staged_map = {
            r["source_file_id"]: (r["reviewer_override"] if r["reviewer_override"] is not None else r["proposed_value"])
            for r in prop_conn.execute(
                "SELECT source_file_id, proposed_value, reviewer_override FROM proposed_file_tags WHERE source_album_id = ? AND tag_key = 'COMPOSER' AND review_decision != 'rejected'",
                (source_album_id,),
            )
        }
        distinct_c: list[str] = []
        for row in orig_rows:
            fid = row["file_id"]
            eff = staged_map[fid] if fid in staged_map else row["composer"]
            if eff:
                for part in re.split(r"[;\n]+", str(eff)):
                    pt = part.strip()
                    if pt and pt not in distinct_c:
                        distinct_c.append(pt)
        tag_cnt = prop_conn.execute(
            "SELECT COUNT(*) FROM proposed_file_tags WHERE source_album_id = ?",
            (source_album_id,),
        ).fetchone()[0]
        prop_conn.execute(
            "UPDATE proposed_albums SET proposed_composer = ?, proposed_tag_change_count = ? WHERE source_album_id = ?",
            ("; ".join(distinct_c) if distinct_c else None, tag_cnt, source_album_id),
        )

    def update_track_composer(self, file_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        """Upsert or edit per-track COMPOSER strictly inside proposed_enrichment.db (never touches audio files)."""
        dec = payload.get("review_decision", "approved")
        if dec not in ("pending", "approved", "rejected"):
            return {"ok": False, "error": "Invalid review_decision"}
        raw_comp = payload.get("composer")
        new_val = str(raw_comp).strip() if raw_comp is not None and str(raw_comp).strip() != "" else None

        o = self._ro_orig()
        try:
            f = o.execute(
                """
                SELECT f.id, f.rel_path, f.abs_path, f.dir_path, f.file_size, f.mtime_ns,
                       f.audio_format, f.codec, s.composer
                FROM files f
                JOIN v_audio_summary s ON s.file_id = f.id
                WHERE f.id = ? AND f.is_audio = 1
                """,
                (file_id,),
            ).fetchone()
        finally:
            o.close()
        if f is None:
            return {"ok": False, "error": "Track not found"}
        f = dict(f)
        cur_comp = (f["composer"] or "").strip() or None

        with self._write_lock:
            c = self._rw_prop()
            try:
                alb = c.execute("SELECT source_album_id FROM proposed_albums WHERE dir_path = ?", (f["dir_path"],)).fetchone()
                if alb is None:
                    return {"ok": False, "error": "Album not found in staging DB"}
                source_album_id = alb["source_album_id"]

                existing = c.execute(
                    "SELECT id, action, current_value, proposed_value, source_provenance FROM proposed_file_tags WHERE source_file_id = ? AND tag_key = 'COMPOSER'",
                    (file_id,),
                ).fetchone()

                if existing is not None:
                    if new_val == cur_comp and existing["source_provenance"] == "human_override":
                        c.execute("DELETE FROM proposed_file_tags WHERE id = ?", (existing["id"],))
                    elif new_val is None and cur_comp is not None:
                        c.execute(
                            "UPDATE proposed_file_tags SET action = 'remove_noise', proposed_value = NULL, reviewer_override = NULL, review_decision = ? WHERE id = ?",
                            (dec, existing["id"]),
                        )
                    elif new_val is None and cur_comp is None:
                        if existing["source_provenance"] == "human_override":
                            c.execute("DELETE FROM proposed_file_tags WHERE id = ?", (existing["id"],))
                        else:
                            c.execute(
                                "UPDATE proposed_file_tags SET review_decision = 'rejected', reviewer_override = NULL WHERE id = ?",
                                (existing["id"],),
                            )
                    else:
                        c.execute(
                            "UPDATE proposed_file_tags SET reviewer_override = ?, review_decision = ? WHERE id = ?",
                            (new_val, dec, existing["id"]),
                        )
                else:
                    if new_val == cur_comp:
                        return {"ok": True, "file_id": file_id, "noop": True}
                    phase, container = classify_file_rollout(f["audio_format"], f["codec"])
                    tfield = resolve_target_field("COMPOSER", container)
                    action = "add" if cur_comp is None else ("remove_noise" if new_val is None else "update")
                    c.execute(
                        """
                        INSERT INTO proposed_file_tags (
                            source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                            audio_format, rollout_phase, target_container, target_field,
                            tag_key, action, current_value, proposed_value,
                            change_reason, source_provenance, confidence,
                            requires_review, review_decision, reviewer_override
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'COMPOSER', ?, ?, ?, ?, 'human_override', 1.0, 1, ?, ?)
                        """,
                        (
                            file_id, source_album_id, f["rel_path"], f["abs_path"], f["file_size"], f["mtime_ns"],
                            f["audio_format"], phase, container, tfield,
                            action, cur_comp, new_val,
                            "Manual per-track COMPOSER edit in Review UI",
                            dec, new_val,
                        ),
                    )
                self._recompute_album_composer_summary(c, source_album_id)
                c.commit()
                return {"ok": True, "file_id": file_id, "source_album_id": source_album_id, "composer": new_val}
            finally:
                c.close()

    def update_tag_decision(self, tag_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        dec = payload.get("review_decision")
        override = payload.get("reviewer_override")
        with self._write_lock:
            c = self._rw_prop()
            try:
                row = c.execute("SELECT source_album_id, tag_key FROM proposed_file_tags WHERE id = ?", (tag_id,)).fetchone()
                if dec in ("pending", "approved", "rejected"):
                    c.execute("UPDATE proposed_file_tags SET review_decision = ? WHERE id = ?", (dec, tag_id))
                if "reviewer_override" in payload:
                    ov = str(override).strip() if override is not None and str(override).strip() != "" else None
                    c.execute("UPDATE proposed_file_tags SET reviewer_override = ? WHERE id = ?", (ov, tag_id))
                if row and row["tag_key"] == "COMPOSER":
                    self._recompute_album_composer_summary(c, row["source_album_id"])
                c.commit()
                return {"ok": True, "id": tag_id}
            finally:
                c.close()

    def bulk_update_album_tag_key(self, source_album_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        tag_key = payload.get("tag_key")
        dec = payload.get("review_decision")
        override = payload.get("reviewer_override")
        if not tag_key or dec not in ("pending", "approved", "rejected"):
            return {"ok": False, "error": "Invalid tag_key or review_decision"}
        with self._write_lock:
            c = self._rw_prop()
            try:
                if "reviewer_override" in payload:
                    ov = str(override).strip() if override is not None and str(override).strip() != "" else None
                    c.execute(
                        "UPDATE proposed_file_tags SET review_decision = ?, reviewer_override = ? WHERE source_album_id = ? AND tag_key = ?",
                        (dec, ov, source_album_id, tag_key),
                    )
                else:
                    c.execute(
                        "UPDATE proposed_file_tags SET review_decision = ? WHERE source_album_id = ? AND tag_key = ?",
                        (dec, source_album_id, tag_key),
                    )
                if tag_key == "COMPOSER":
                    self._recompute_album_composer_summary(c, source_album_id)
                c.commit()
                return {"ok": True}
            finally:
                c.close()

    def update_album_special_action(self, source_album_id: int, action_kind: str, dec: str) -> dict[str, Any]:
        if dec not in ("pending", "approved", "rejected"):
            return {"ok": False, "error": "Invalid decision"}
        with self._write_lock:
            c = self._rw_prop()
            try:
                if action_kind == "foreign_bundle":
                    c.execute("UPDATE proposed_file_tags SET review_decision = ? WHERE source_album_id = ? AND action = 'promote_from_foreign'", (dec, source_album_id))
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = ? WHERE source_album_id = ?", (dec, source_album_id))
                    c.execute("UPDATE proposed_foreign_block_strips SET review_decision = ? WHERE source_album_id = ?", (dec, source_album_id))
                elif action_kind == "artwork":
                    c.execute("UPDATE proposed_artwork_promotions SET review_decision = ? WHERE source_album_id = ?", (dec, source_album_id))
                elif action_kind == "alac":
                    c.execute("UPDATE proposed_alac_to_flac_conversions SET review_decision = ? WHERE source_album_id = ?", (dec, source_album_id))
                else:
                    return {"ok": False, "error": "Unknown action kind"}
                c.commit()
                return {"ok": True}
            finally:
                c.close()

    def bulk_safe_additive_phase1(self, dec: str) -> dict[str, Any]:
        if dec not in ("approved", "pending"):
            return {"ok": False, "error": "Invalid decision"}
        with self._write_lock:
            c = self._rw_prop()
            try:
                cur = c.execute(
                    "UPDATE proposed_file_tags SET review_decision = ? WHERE rollout_phase = 'phase1_flac' AND requires_review = 0 AND action = 'add'",
                    (dec,),
                )
                c.commit()
                return {"ok": True, "updated_rows": cur.rowcount}
            finally:
                c.close()

    def export_approved(self) -> dict[str, Any]:
        p = self._ro_prop()
        try:
            tags = [
                dict(r)
                for r in p.execute("""
                    SELECT source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                           audio_format, rollout_phase, target_container, target_field,
                           tag_key, action, current_value,
                           COALESCE(reviewer_override, proposed_value) AS final_value,
                           change_reason, source_provenance
                    FROM proposed_file_tags
                    WHERE review_decision = 'approved'
                    ORDER BY rollout_phase, abs_path, tag_key
                """)
            ]
            art = [
                dict(r)
                for r in p.execute("""
                    SELECT source_file_id, source_album_id, rel_path, file_size, mtime_ns,
                           foreign_source, mime_type, picture_type_name, width, height, byte_size, sha256, action
                    FROM proposed_artwork_promotions
                    WHERE review_decision = 'approved'
                    ORDER BY rel_path
                """)
            ]
            fstrips = [
                dict(r)
                for r in p.execute("""
                    SELECT source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                           mode, app_ids_json, block_count, reclaimable_bytes, prerequisite, action
                    FROM proposed_foreign_block_strips
                    WHERE review_decision = 'approved'
                    ORDER BY abs_path
                """)
            ]
            alac_convs = [
                dict(r)
                for r in p.execute("""
                    SELECT source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
                           codec, sample_rate, bits_per_sample, target_rel_path, verification_rule, action
                    FROM proposed_alac_to_flac_conversions
                    WHERE review_decision = 'approved'
                    ORDER BY abs_path
                """)
            ]
            return {
                "exported_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "note": "Read-only export of human-approved staging entries from proposed_enrichment.db. No audio files have been modified.",
                "approved_tag_changes_count": len(tags),
                "approved_artwork_promotions_count": len(art),
                "approved_foreign_block_strips_count": len(fstrips),
                "approved_alac_to_flac_conversions_count": len(alac_convs),
                "approved_tag_changes": tags,
                "approved_artwork_promotions": art,
                "approved_foreign_block_strips": fstrips,
                "approved_alac_to_flac_conversions": alac_convs,
            }
        finally:
            p.close()


def make_handler(store: ReviewStore) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            pass

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, data: bytes, ctype: str, status: int = 200, cache: str = "no-store") -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache)
            self.end_headers()
            self.wfile.write(data)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            return json.loads(raw.decode("utf-8"))

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

            if path in ("/", "/index.html"):
                html_path = STATIC_DIR / "index.html"
                if not html_path.exists():
                    self._send_json({"error": "index.html missing"}, 500)
                    return
                self._send_bytes(html_path.read_bytes(), "text/html; charset=utf-8")
                return

            if path == "/api/health":
                self._send_json({"ok": True, "mode": "read_only_to_music_folder"})
                return

            if path == "/api/stats":
                self._send_json(store.get_stats())
                return

            if path == "/api/albums":
                self._send_json(store.list_albums(qs))
                return

            if path.startswith("/api/albums/"):
                rest = path[len("/api/albums/"):].strip("/")
                if rest.isdigit():
                    detail = store.get_album_detail(int(rest))
                    if detail is None:
                        self._send_json({"error": "Album not found"}, 404)
                    else:
                        self._send_json(detail)
                    return

            if path == "/api/export/approved":
                data = store.export_approved()
                body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="approved_enrichment_plan.json"')
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            if path.startswith("/api/album-cover/"):
                rest = path[len("/api/album-cover/"):].strip("/")
                if rest.isdigit():
                    res = store.get_album_cover(int(rest))
                    if res is not None:
                        data, ctype, src_label = res
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(len(data)))
                        self.send_header("X-Cover-Source", src_label)
                        self.send_header("Cache-Control", "public, max-age=86400")
                        self.end_headers()
                        self.wfile.write(data)
                        return
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()
                return

            if path.startswith("/api/roon-image/"):
                key = path[len("/api/roon-image/"):].strip("/")
                if key and all(ch.isalnum() or ch in "-_" for ch in key):
                    try:
                        url = f"{store.roon_url}/api/image/{key}?scale=fit&w=240&h=240"
                        with urllib.request.urlopen(url, timeout=5) as resp:
                            ctype = resp.headers.get("Content-Type", "image/jpeg")
                            self._send_bytes(resp.read(), ctype, 200, cache="public, max-age=86400")
                            return
                    except Exception:
                        pass
                self.send_response(HTTPStatus.NOT_FOUND)
                self.end_headers()
                return

            self._send_json({"error": "Not found"}, 404)

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            try:
                body = self._read_json()
            except Exception as exc:
                self._send_json({"ok": False, "error": f"Invalid JSON: {exc}"}, 400)
                return

            parts = [x for x in path.split("/") if x]
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "albums" and parts[2].isdigit():
                aid = int(parts[2])
                if parts[3] == "review":
                    self._send_json(store.update_album_review(aid, body))
                    return
                if parts[3] == "bulk-tag-key":
                    self._send_json(store.bulk_update_album_tag_key(aid, body))
                    return
                if parts[3] == "special":
                    self._send_json(store.update_album_special_action(aid, str(body.get("kind", "")), str(body.get("review_decision", ""))))
                    return
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "tags" and parts[2].isdigit():
                self._send_json(store.update_tag_decision(int(parts[2]), body))
                return
            if len(parts) == 4 and parts[0] == "api" and parts[1] == "tracks" and parts[2].isdigit() and parts[3] == "composer":
                self._send_json(store.update_track_composer(int(parts[2]), body))
                return
            if path == "/api/bulk/safe-additive-phase1":
                self._send_json(store.bulk_safe_additive_phase1(str(body.get("review_decision", "approved"))))
                return

            self._send_json({"ok": False, "error": "Not found"}, 404)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Calm local Web Review UI for proposed_enrichment.db")
    parser.add_argument("--bind", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, default=8780, help="HTTP port (default: 8780)")
    parser.add_argument("--orig-db", type=Path, default=DEFAULT_ORIG_DB)
    parser.add_argument("--prop-db", type=Path, default=DEFAULT_PROP_DB)
    parser.add_argument("--roon-url", default=DEFAULT_ROON_URL)
    args = parser.parse_args()

    store = ReviewStore(args.orig_db, args.prop_db, roon_url=args.roon_url)
    server = ThreadingHTTPServer((args.bind, args.port), make_handler(store))
    print(f"Music Tag Review UI running at http://{args.bind}:{args.port} (READ-ONLY toward $HOME/Music & music_catalog.db)", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
