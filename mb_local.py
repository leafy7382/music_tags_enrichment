"""Read-only local album & classical Work:Part tree importer for MB Workbench.

SAFETY GUARANTEES:
  - Opens `music_catalog.db` strictly READ-ONLY (`?mode=ro`).
  - Reads local audio files strictly READ-ONLY via `mutagen.File(..., easy=False)`.
  - Never modifies any audio file, cover art, or catalog database.
"""

from __future__ import annotations

import re
import sqlite3
import urllib.parse
from collections import defaultdict
from pathlib import Path
from typing import Any

from audio_io import clean_unicode_text, split_multivalue_artists
from mb_client import extract_mbid, normalize_barcode, normalize_isrc
from mb_style import format_classical_csg

AUDIO_EXTENSIONS = frozenset({".flac", ".dsf", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".aiff", ".aif"})

# Heuristic Work Type detection from work title
_WORK_TYPE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsymphonic\s+poem\b|\btone\s+poem\b", re.I), "Symphonic poem"),
    (re.compile(r"\bsymphon(?:y|ie|ia)\b", re.I), "Symphony"),
    (re.compile(r"\bconcert(?:o|ino)\b|\bkonzert\b", re.I), "Concerto"),
    (re.compile(r"\bsonat(?:a|e|ina|ine)\b", re.I), "Sonata"),
    (re.compile(r"\b(?:string|piano|flute|oboe|clarinet)?\s*quartet\b|\bquartett\b", re.I), "Quartet"),
    (re.compile(r"\bsuite\b", re.I), "Suite"),
    (re.compile(r"\bpartita\b", re.I), "Partita"),
    (re.compile(r"\bopera\b|\bopéra\b", re.I), "Opera"),
    (re.compile(r"\boratorio\b", re.I), "Oratorio"),
    (re.compile(r"\bcantata\b|\bkantate\b", re.I), "Cantata"),
    (re.compile(r"\bmass\b|\bmesse\b|\brequiem\b", re.I), "Mass"),
    (re.compile(r"\boverture\b|\bouvert[uü]re\b", re.I), "Overture"),
    (re.compile(r"\b[eé]tude\b", re.I), "Etude"),
    (re.compile(r"\bnocturne\b", re.I), "Nocturne"),
    (re.compile(r"\bballet\b", re.I), "Ballet"),
    (re.compile(r"\bmotet\b", re.I), "Motet"),
    (re.compile(r"\bmadrigal\b", re.I), "Madrigal"),
]


def guess_work_type(work_title: str) -> str:
    for pat, wtype in _WORK_TYPE_PATTERNS:
        if pat.search(work_title or ""):
            return wtype
    return ""


def _parse_int_prefix(val: Any) -> int | None:
    if val is None:
        return None
    m = re.match(r"^\s*(\d+)", str(val))
    return int(m.group(1)) if m else None


def _open_ro(db_path: Path) -> sqlite3.Connection:
    uri = f"file:{urllib.parse.quote(str(db_path.resolve()))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def list_catalog_albums(
    catalog_db: Path | str,
    *,
    search: str | None = None,
    classical_only: bool = False,
    limit: int = 120,
) -> list[dict[str, Any]]:
    db_path = Path(catalog_db)
    if not db_path.exists():
        return []
    conn = _open_ro(db_path)
    try:
        clauses = ["is_podcast = 0"]
        params: list[Any] = []
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                "(COALESCE(local_album,'') LIKE ? OR COALESCE(local_albumartist,'') LIKE ? "
                "OR COALESCE(local_composer,'') LIKE ? OR dir_path LIKE ? OR COALESCE(local_catno,'') LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        if classical_only:
            clauses.append(
                "(LOWER(COALESCE(local_genre,'')) LIKE '%classic%' OR COALESCE(local_composer,'') != '')"
            )
        sql = f"""
            SELECT id, dir_path, release_group_key, track_count, group_track_count,
                   local_album, local_albumartist, local_artist, local_composer,
                   local_date, local_genre, local_label, local_catno, local_barcode,
                   embedded_mb_albumid, mb_release_id, mb_release_group_id, embedded_mb_discid
            FROM albums
            WHERE {' AND '.join(clauses)}
            ORDER BY dir_path
            LIMIT ?
        """
        params.append(int(limit))
        rows = conn.execute(sql, params).fetchall()
        return [
            {
                "album_id": r["id"],
                "dir_path": r["dir_path"],
                "release_group_key": r["release_group_key"],
                "track_count": r["track_count"],
                "group_track_count": r["group_track_count"],
                "title": r["local_album"] or Path(r["dir_path"]).name,
                "album_artist": r["local_albumartist"] or r["local_artist"] or "",
                "composer": r["local_composer"] or "",
                "date": r["local_date"] or "",
                "genre": r["local_genre"] or "",
                "label": r["local_label"] or "",
                "catalog_number": r["local_catno"] or "",
                "barcode": r["local_barcode"] or "",
                "mb_release_id": r["mb_release_id"] or r["embedded_mb_albumid"] or "",
                "mb_release_group_id": r["mb_release_group_id"] or "",
                "mb_discid": r["embedded_mb_discid"] or "",
            }
            for r in rows
        ]
    finally:
        conn.close()


def load_album_from_catalog(
    catalog_db: Path | str,
    album_id: int,
    *,
    include_sibling_discs: bool = True,
) -> dict[str, Any]:
    """Load an album (and optionally all sibling disc folders sharing its `release_group_key`)
    strictly read-only from `music_catalog.db`."""
    db_path = Path(catalog_db)
    conn = _open_ro(db_path)
    try:
        alb = conn.execute("SELECT * FROM albums WHERE id = ?", (int(album_id),)).fetchone()
        if not alb:
            raise KeyError(f"Album ID {album_id} not found in {db_path}")

        if include_sibling_discs and alb["release_group_key"]:
            dir_rows = conn.execute(
                "SELECT id, dir_path, embedded_mb_discid FROM albums WHERE release_group_key = ? ORDER BY dir_path",
                (alb["release_group_key"],),
            ).fetchall()
        else:
            dir_rows = [alb]

        dir_paths = [r["dir_path"] for r in dir_rows]
        placeholders = ",".join("?" for _ in dir_paths)
        file_rows = conn.execute(
            f"""
            SELECT id, dir_path, rel_path, filename, audio_format, duration_sec
            FROM files
            WHERE is_audio = 1 AND dir_path IN ({placeholders})
            ORDER BY dir_path, rel_path
            """,
            dir_paths,
        ).fetchall()

        file_ids = [r["id"] for r in file_rows]
        tags_by_file: dict[int, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
        if file_ids:
            f_ph = ",".join("?" for _ in file_ids)
            for trow in conn.execute(
                f"""
                SELECT file_id, normalized_key, value_text
                FROM file_tags
                WHERE file_id IN ({f_ph}) AND is_foreign = 0
                ORDER BY file_id, normalized_key, value_index
                """,
                file_ids,
            ):
                k = (trow["normalized_key"] or "").upper()
                v = clean_unicode_text(trow["value_text"] or "")
                if k and v:
                    tags_by_file[trow["file_id"]][k].append(v)

        tracks_flat: list[dict[str, Any]] = []
        disc_idx_by_dir = {dp: i + 1 for i, dp in enumerate(dir_paths)}
        for f in file_rows:
            tmap = tags_by_file.get(f["id"], {})
            disc_no = _parse_int_prefix((tmap.get("DISCNUMBER") or [None])[0]) or disc_idx_by_dir.get(f["dir_path"], 1)
            tr_no = _parse_int_prefix((tmap.get("TRACKNUMBER") or [None])[0])
            tracks_flat.append(_build_track_record(
                filename=f["filename"],
                rel_path=f["rel_path"],
                disc_no=disc_no,
                track_no=tr_no,
                duration_sec=f["duration_sec"],
                tags=tmap,
            ))

        return _assemble_album_draft(
            source="catalog_db",
            source_ref=f"album:{alb['id']}",
            dir_path=alb["dir_path"],
            fallback_title=alb["local_album"] or Path(alb["dir_path"]).name,
            fallback_albumartist=alb["local_albumartist"] or alb["local_artist"] or "",
            fallback_date=alb["local_date"] or "",
            fallback_label=alb["local_label"] or "",
            fallback_catno=alb["local_catno"] or "",
            fallback_barcode=alb["local_barcode"] or "",
            mb_release_id=alb["mb_release_id"] or alb["embedded_mb_albumid"] or "",
            mb_release_group_id=alb["mb_release_group_id"] or "",
            discids=[r["embedded_mb_discid"] for r in dir_rows if r["embedded_mb_discid"]],
            tracks_flat=tracks_flat,
        )
    finally:
        conn.close()


def _read_mutagen_tags_normalized(audio_path: Path) -> tuple[float | None, dict[str, list[str]]]:
    """Read native tags from an audio file strictly read-only."""
    from mutagen import File as MutagenFile  # lazy import

    mf = MutagenFile(str(audio_path), easy=False)
    if mf is None:
        return None, {}
    dur = float(mf.info.length) if getattr(mf, "info", None) and getattr(mf.info, "length", None) else None
    tags: dict[str, list[str]] = defaultdict(list)

    raw_tags = getattr(mf, "tags", None)
    if not raw_tags:
        return dur, tags

    # Map common ID3 / MP4 / Vorbis keys into canonical Vorbis-style uppercase keys
    id3_map = {
        "TIT2": "TITLE",
        "TALB": "ALBUM",
        "TPE1": "ARTIST",
        "TPE2": "ALBUMARTIST",
        "TPE3": "CONDUCTOR",
        "TCOM": "COMPOSER",
        "TPUB": "LABEL",
        "TRCK": "TRACKNUMBER",
        "TPOS": "DISCNUMBER",
        "TDRC": "DATE",
        "TYER": "DATE",
        "TSRC": "ISRC",
        "TCON": "GENRE",
        "TIT1": "WORK",
        "MVNM": "PART",
        "TSST": "DISCSUBTITLE",
    }
    mp4_map = {
        "\xa9nam": "TITLE",
        "\xa9alb": "ALBUM",
        "\xa9ART": "ARTIST",
        "aART": "ALBUMARTIST",
        "\xa9wrt": "COMPOSER",
        "\xa9day": "DATE",
        "\xa9gen": "GENRE",
        "\xa9wrk": "WORK",
        "\xa9mvn": "PART",
        "\xa9grp": "GROUPING",
    }
    txxx_map = {
        "musicbrainz album id": "MUSICBRAINZ_ALBUMID",
        "musicbrainz release group id": "MUSICBRAINZ_RELEASEGROUPID",
        "musicbrainz track id": "MUSICBRAINZ_TRACKID",
        "musicbrainz release track id": "MUSICBRAINZ_RELEASETRACKID",
        "musicbrainz artist id": "MUSICBRAINZ_ARTISTID",
        "musicbrainz album artist id": "MUSICBRAINZ_ALBUMARTISTID",
        "musicbrainz discid": "MUSICBRAINZ_DISCID",
        "catalognumber": "CATALOGNUMBER",
        "barcode": "BARCODE",
        "work": "WORK",
        "section": "SECTION",
        "part": "PART",
        "recordingdate": "RECORDINGDATE",
        "recordinglocation": "RECORDINGLOCATION",
        "live": "LIVE",
        "discsubtitle": "DISCSUBTITLE",
        "media": "MEDIA",
    }

    for k, v in raw_tags.items():
        ks = str(k)
        # ID3 TXXX frames
        if ks.startswith("TXXX:"):
            desc = ks.split(":", 1)[1].strip().lower()
            canon = txxx_map.get(desc, desc.upper())
            vals = getattr(v, "text", [str(v)])
        elif ks.startswith("UFID:http://musicbrainz.org"):
            canon = "MUSICBRAINZ_TRACKID"
            data = getattr(v, "data", b"")
            vals = [data.decode("utf-8", errors="ignore")] if isinstance(data, (bytes, bytearray)) else [str(data)]
        elif ks in id3_map:
            canon = id3_map[ks]
            vals = getattr(v, "text", [str(v)])
        elif ks in mp4_map:
            canon = mp4_map[ks]
            vals = v if isinstance(v, list) else [v]
        elif ks == "trkn":
            canon = "TRACKNUMBER"
            vals = [str(v[0][0])] if v and isinstance(v[0], tuple) else []
        elif ks == "disk":
            canon = "DISCNUMBER"
            vals = [str(v[0][0])] if v and isinstance(v[0], tuple) else []
        elif ks.startswith("----:com.apple.iTunes:"):
            desc = ks.split(":", 2)[2].strip().lower()
            canon = txxx_map.get(desc, desc.upper())
            vals = [
                item.decode("utf-8", errors="ignore") if isinstance(item, (bytes, bytearray)) else str(item)
                for item in (v if isinstance(v, list) else [v])
            ]
        else:
            canon = ks.upper()
            vals = v if isinstance(v, list) else [v]

        for item in vals:
            s = clean_unicode_text(str(item))
            if s:
                tags[canon].append(s)

    return dur, tags


def load_album_from_folder(folder_path: Path | str) -> dict[str, Any]:
    """Scan a local album directory (including `CD01/`, `CD02/` subfolders) read-only."""
    root = Path(folder_path).expanduser().resolve()
    if not root.exists() or not root.is_dir():
        raise FileNotFoundError(f"Album folder not found: {root}")

    audio_files = sorted(
        p for p in root.rglob("*")
        if p.is_file() and not p.name.startswith("._") and p.suffix.lower() in AUDIO_EXTENSIONS
    )
    if not audio_files:
        raise ValueError(f"No supported audio files found under {root}")

    parent_dirs = sorted({p.parent for p in audio_files})
    disc_idx_by_dir = {d: i + 1 for i, d in enumerate(parent_dirs)}
    tracks_flat: list[dict[str, Any]] = []
    discids: list[str] = []

    for p in audio_files:
        dur, tmap = _read_mutagen_tags_normalized(p)
        disc_no = _parse_int_prefix((tmap.get("DISCNUMBER") or [None])[0]) or disc_idx_by_dir.get(p.parent, 1)
        tr_no = _parse_int_prefix((tmap.get("TRACKNUMBER") or [None])[0])
        for did in tmap.get("MUSICBRAINZ_DISCID") or []:
            if did not in discids:
                discids.append(did)
        tracks_flat.append(_build_track_record(
            filename=p.name,
            rel_path=str(p.relative_to(root)),
            disc_no=disc_no,
            track_no=tr_no,
            duration_sec=dur,
            tags=tmap,
        ))

    first_tags = tracks_flat[0]["raw_tags"]
    return _assemble_album_draft(
        source="folder",
        source_ref=str(root),
        dir_path=str(root),
        fallback_title=(first_tags.get("ALBUM") or [root.name])[0],
        fallback_albumartist=(first_tags.get("ALBUMARTIST") or first_tags.get("ARTIST") or [""])[0],
        fallback_date=(first_tags.get("DATE") or [""])[0],
        fallback_label=(first_tags.get("LABEL") or first_tags.get("ORGANIZATION") or [""])[0],
        fallback_catno=(first_tags.get("CATALOGNUMBER") or [""])[0],
        fallback_barcode=(first_tags.get("BARCODE") or [""])[0],
        mb_release_id=(first_tags.get("MUSICBRAINZ_ALBUMID") or [""])[0],
        mb_release_group_id=(first_tags.get("MUSICBRAINZ_RELEASEGROUPID") or [""])[0],
        discids=discids,
        tracks_flat=tracks_flat,
    )


def _build_track_record(
    *,
    filename: str,
    rel_path: str,
    disc_no: int,
    track_no: int | None,
    duration_sec: float | None,
    tags: dict[str, list[str]],
) -> dict[str, Any]:
    title = (tags.get("TITLE") or [Path(filename).stem])[0]
    work = (tags.get("WORK") or [""])[0]
    section = (tags.get("SECTION") or [""])[0]
    part = (tags.get("PART") or tags.get("MOVEMENTNAME") or [""])[0]
    artists = split_multivalue_artists(tags.get("ARTIST") or [])
    composers = split_multivalue_artists(tags.get("COMPOSER") or [])
    conductors = split_multivalue_artists(tags.get("CONDUCTOR") or [])
    isrcs = [n for raw in (tags.get("ISRC") or []) if (n := normalize_isrc(raw))]
    rec_mbid = extract_mbid((tags.get("MUSICBRAINZ_TRACKID") or [None])[0])
    live_flag = any(v.strip().lower() in ("1", "true", "yes") for v in (tags.get("LIVE") or [])) or "(live)" in title.lower() or "(live)" in work.lower()
    return {
        "disc": disc_no,
        "position": track_no,
        "filename": filename,
        "rel_path": rel_path,
        "title": title,
        "length_ms": int(round(duration_sec * 1000)) if duration_sec else None,
        "artists": artists,
        "artist_credit": "; ".join(artists),
        "composers": composers,
        "conductors": conductors,
        "work": work,
        "section": section,
        "part": part,
        "disc_subtitle": (tags.get("DISCSUBTITLE") or [""])[0],
        "recording_date": (tags.get("RECORDINGDATE") or [""])[0],
        "recording_location": (tags.get("RECORDINGLOCATION") or [""])[0],
        "live": live_flag,
        "isrcs": isrcs,
        "recording_mbid": rec_mbid,
        "raw_tags": dict(tags),
    }


def _assemble_album_draft(
    *,
    source: str,
    source_ref: str,
    dir_path: str,
    fallback_title: str,
    fallback_albumartist: str,
    fallback_date: str,
    fallback_label: str,
    fallback_catno: str,
    fallback_barcode: str,
    mb_release_id: str,
    mb_release_group_id: str,
    discids: list[str],
    tracks_flat: list[dict[str, Any]],
) -> dict[str, Any]:
    # Sort tracks cleanly by disc, track number, filename
    tracks_flat.sort(key=lambda t: (t["disc"], t["position"] if t["position"] is not None else 9999, t["filename"]))

    by_disc: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for t in tracks_flat:
        by_disc[t["disc"]].append(t)

    media: list[dict[str, Any]] = []
    all_composers: list[str] = []
    all_conductors: list[str] = []
    all_artists: list[str] = []
    all_labels: list[str] = []
    all_catnos: list[str] = []
    media_format = "CD"

    for d_num in sorted(by_disc.keys()):
        d_tracks = by_disc[d_num]
        disc_title = next((t["disc_subtitle"] for t in d_tracks if t["disc_subtitle"]), "")
        tracks_out = []
        for idx, t in enumerate(d_tracks, start=1):
            pos = t["position"] if t["position"] is not None else idx
            for c in t["composers"]:
                if c not in all_composers:
                    all_composers.append(c)
            for c in t["conductors"]:
                if c not in all_conductors:
                    all_conductors.append(c)
            for a in t["artists"]:
                if a not in all_artists:
                    all_artists.append(a)
            for lb in t["raw_tags"].get("LABEL") or t["raw_tags"].get("ORGANIZATION") or []:
                if lb not in all_labels:
                    all_labels.append(lb)
            for cn in t["raw_tags"].get("CATALOGNUMBER") or []:
                if cn not in all_catnos:
                    all_catnos.append(cn)
            if t["raw_tags"].get("MEDIA"):
                m_raw = t["raw_tags"]["MEDIA"][0]
                if "sacd" in m_raw.lower():
                    media_format = "SACD"
                elif "digital" in m_raw.lower() or "web" in m_raw.lower():
                    media_format = "Digital Media"
            tracks_out.append({
                "disc": d_num,
                "position": pos,
                "number": str(pos),
                "title": t["title"],
                "length_ms": t["length_ms"],
                "artists": t["artists"],
                "artist_credit": t["artist_credit"],
                "composers": t["composers"],
                "conductors": t["conductors"],
                "work": t["work"],
                "section": t["section"],
                "part": t["part"],
                "recording_date": t["recording_date"],
                "recording_location": t["recording_location"],
                "live": t["live"],
                "isrcs": t["isrcs"],
                "recording_mbid": t["recording_mbid"],
            })
        media.append({
            "position": d_num,
            "title": disc_title,
            "format": media_format,
            "tracks": tracks_out,
        })

    # Artist credits
    aa_list = split_multivalue_artists(fallback_albumartist) if fallback_albumartist else []
    artist_credits = [
        {
            "mbid": None,
            "name": name,
            "artist_name": name,
            "join_phrase": "; " if idx < len(aa_list) - 1 else "",
        }
        for idx, name in enumerate(aa_list)
    ]

    # Labels
    label_name = (all_labels[0] if all_labels else fallback_label).strip()
    catno = (all_catnos[0] if all_catnos else fallback_catno).strip()
    labels = []
    if label_name or catno:
        labels.append({"mbid": None, "name": label_name, "catalog_number": catno})

    norm_bc = normalize_barcode(fallback_barcode) or (fallback_barcode.strip() if fallback_barcode else "")
    draft: dict[str, Any] = {
        "source": source,
        "source_ref": source_ref,
        "dir_path": dir_path,
        "mb_release_id": extract_mbid(mb_release_id) or "",
        "release_group_mbid": extract_mbid(mb_release_group_id) or "",
        "title": fallback_title,
        "disambiguation": "",
        "status": "Official",
        "primary_type": "Album",
        "date": fallback_date,
        "country": "",
        "barcode": norm_bc,
        "no_barcode": False,
        "language": "eng",
        "script": "Latn",
        "artist_credits": artist_credits,
        "labels": labels,
        "discids": discids,
        "media": media,
        "composers": all_composers,
        "conductors": all_conductors,
        "performers": all_artists,
        "edit_note": f"Prepared with Music Tags Enrichment MB Workbench ({source_ref})",
    }
    draft["work_trees"] = extract_work_part_drafts(draft)
    return draft


def extract_work_part_drafts(album_draft: dict[str, Any]) -> list[dict[str, Any]]:
    """Build structured classical `Work -> (optional Section) -> Parts` trees from local tags.

    Consecutive tracks sharing the same `WORK` (or sharing the prefix before `: ` in `TITLE`)
    are grouped under a single parent Work node, preserving movement order, recording dates,
    locations, live flags, composers, and conductors.
    """
    all_tracks: list[dict[str, Any]] = []
    for med in album_draft.get("media") or []:
        d_pos = med.get("position", 1)
        for tr in med.get("tracks") or []:
            tr_copy = dict(tr)
            tr_copy["disc"] = tr.get("disc", d_pos)
            all_tracks.append(tr_copy)

    groups: list[dict[str, Any]] = []
    current_group: dict[str, Any] | None = None

    for tr in all_tracks:
        raw_work = (tr.get("work") or "").strip()
        raw_section = (tr.get("section") or "").strip()
        raw_part = (tr.get("part") or "").strip()
        title = (tr.get("title") or "").strip()

        # Fallback: extract Work & Part from TITLE when WORK tag is empty
        if not raw_work and title:
            body = title
            # Strip leading "<Composer>: " prefix when it matches the track/album composer
            if ": " in body:
                prefix, remainder = body.split(": ", 1)
                comp_candidates = [c.lower() for c in (tr.get("composers") or album_draft.get("composers") or []) if c]
                p_low = prefix.strip().lower()
                if any(p_low == c or p_low in c or c.split()[-1] == p_low.split()[-1] for c in comp_candidates if p_low):
                    body = remainder.strip()

            m_dash = re.search(r"\s+[–—\-]\s+((?:[IVX]{1,5}|\d{1,3})\.\s+.*)$", body)
            if m_dash:
                raw_work = body[: m_dash.start()].strip()
                if not raw_part:
                    raw_part = m_dash.group(1).strip()
            elif ": " in body:
                left, right = body.split(": ", 1)
                raw_work = left.strip()
                if not raw_part:
                    raw_part = right.strip()

        if not raw_work:
            # Standalone track — still allow grouping as standalone work
            raw_work = title
            raw_part = ""

        # Merge consecutive tracks with identical work name (case-insensitive)
        if current_group and current_group["raw_work"].lower() == raw_work.lower():
            grp = current_group
        else:
            grp = {
                "raw_work": raw_work,
                "title": format_classical_csg(raw_work),
                "work_type": guess_work_type(raw_work),
                "mbid": None,
                "disambiguation": "",
                "composer_name": (tr.get("composers") or album_draft.get("composers") or [""])[0],
                "composer_mbid": None,
                "conductor_name": (tr.get("conductors") or album_draft.get("conductors") or [""])[0],
                "conductor_mbid": None,
                "orchestra_name": "",
                "orchestra_mbid": None,
                "place_name": tr.get("recording_location") or "",
                "place_mbid": None,
                "recording_date": tr.get("recording_date") or "",
                "live": bool(tr.get("live")),
                "part_attribute": "movement",
                "tracks": [],
            }
            groups.append(grp)
            current_group = grp

        grp["tracks"].append({
            "disc": tr["disc"],
            "position": tr.get("position"),
            "track_title": title,
            "recording_mbid": tr.get("recording_mbid"),
            "section": raw_section,
            "part_raw": raw_part,
            "recording_date": tr.get("recording_date") or grp["recording_date"],
            "recording_location": tr.get("recording_location") or grp["place_name"],
            "live": bool(tr.get("live")),
            "artists": tr.get("artists") or [],
        })
        if tr.get("live"):
            grp["live"] = True
        if not grp["recording_date"] and tr.get("recording_date"):
            grp["recording_date"] = tr["recording_date"]
        if not grp["place_name"] and tr.get("recording_location"):
            grp["place_name"] = tr["recording_location"]

    trees: list[dict[str, Any]] = []
    for g_idx, grp in enumerate(groups):
        tracks = grp["tracks"]
        # Build child parts only when multiple tracks OR explicit part text exists
        parts: list[dict[str, Any]] = []
        has_parts = len(tracks) > 1 or any(t["part_raw"] for t in tracks)
        if has_parts:
            for p_idx, t in enumerate(tracks, start=1):
                part_suffix = t["part_raw"] or t["track_title"]
                # MusicBrainz Classical Style: child movement work title is "<Parent Work>: <Movement>"
                if t["section"]:
                    full_part_raw = f"{grp['title']}: {t['section']}: {part_suffix}"
                elif part_suffix.lower().startswith(grp["title"].lower() + ":"):
                    full_part_raw = part_suffix
                else:
                    full_part_raw = f"{grp['title']}: {part_suffix}"
                parts.append({
                    "order": p_idx,
                    "title": format_classical_csg(full_part_raw),
                    "short_part": format_classical_csg(part_suffix),
                    "section": t["section"],
                    "mbid": None,
                    "attribute": grp["part_attribute"],
                    "disc": t["disc"],
                    "track_position": t["position"],
                    "recording_mbid": t["recording_mbid"],
                    "recording_date": t["recording_date"],
                    "live": t["live"],
                })
        trees.append({
            "tree_id": f"work_{g_idx + 1}",
            "title": grp["title"],
            "work_type": grp["work_type"],
            "mbid": None,
            "disambiguation": "",
            "composer_name": grp["composer_name"],
            "composer_mbid": None,
            "conductor_name": grp["conductor_name"],
            "conductor_mbid": None,
            "orchestra_name": grp["orchestra_name"],
            "orchestra_mbid": None,
            "place_name": grp["place_name"],
            "place_mbid": None,
            "recording_date": grp["recording_date"],
            "live": grp["live"],
            "part_attribute": grp["part_attribute"],
            "standalone_recording_mbid": tracks[0]["recording_mbid"] if (not has_parts and tracks) else None,
            "standalone_disc": tracks[0]["disc"] if (not has_parts and tracks) else None,
            "standalone_track_position": tracks[0]["position"] if (not has_parts and tracks) else None,
            "parts": parts,
        })
    return trees
