#!/usr/bin/env python3
"""Generic spec-driven Roon box-set organizer supporting FLAC, DSF, and MP4/M4A.

Consolidates box-set folder splitting, multi-directory consolidation, in-place
retagging, MusicBrainz track alignment, cover art installation/embedding,
non-audio archiving, AppleDouble cleanup, pre-write JSON tag+hash backups,
and post-write bit-exact verification on top of `audio_io.py`.

Default mode is strictly read-only (`--dry-run`).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import audio_io

AUDIO_EXTENSIONS: dict[str, tuple[str, ...]] = {
    "flac": (".flac",),
    "dsf": (".dsf",),
    "mp4": (".m4a", ".mp4", ".m4b"),
}

ALL_AUDIO_SUFFIXES: frozenset[str] = frozenset(
    ext for exts in AUDIO_EXTENSIONS.values() for ext in exts
)

_APPLEDOUBLE_PREFIX = "._"
_DS_STORE = ".DS_Store"

_DSF_DIRECT_FRAMES: dict[str, str] = {
    "ALBUM": "TALB",
    "ALBUMSORT": "TSOA",
    "TITLE": "TIT2",
    "TITLESORT": "TSOT",
    "ARTIST": "TPE1",
    "ARTISTSORT": "TSOP",
    "ALBUMARTIST": "TPE2",
    "ALBUMARTISTSORT": "TSO2",
    "COMPOSER": "TCOM",
    "CONDUCTOR": "TPE3",
    "GENRE": "TCON",
    "DATE": "TDRC",
    "ORIGINALDATE": "TDOR",
    "LABEL": "TPUB",
    "MEDIA": "TMED",
    "DISCSUBTITLE": "TSST",
    "ISRC": "TSRC",
}

_DSF_TXXX_ALIASES: dict[str, str] = {
    "MUSICBRAINZ_ALBUMID": "MusicBrainz Album Id",
    "MUSICBRAINZ_RELEASEGROUPID": "MusicBrainz Release Group Id",
    "MUSICBRAINZ_ALBUMARTISTID": "MusicBrainz Album Artist Id",
    "MUSICBRAINZ_ARTISTID": "MusicBrainz Artist Id",
    "MUSICBRAINZ_TRACKID": "MusicBrainz Track Id",
    "MUSICBRAINZ_RELEASETRACKID": "MusicBrainz Release Track Id",
}

_MP4_DIRECT_ATOMS: dict[str, str] = {
    "ALBUM": "\xa9alb",
    "ALBUMSORT": "soal",
    "TITLE": "\xa9nam",
    "TITLESORT": "sonm",
    "ARTIST": "\xa9ART",
    "ARTISTSORT": "soar",
    "ALBUMARTIST": "aART",
    "ALBUMARTISTSORT": "soaa",
    "COMPOSER": "\xa9wrt",
    "GENRE": "\xa9gen",
    "DATE": "\xa9day",
    "WORK": "\xa9wrk",
}

EXAMPLE_SPEC: dict[str, Any] = {
    "backup_dir": "backups/boxset_run",
    "archive_dir": "backups/boxset_run/archived_non_audio",
    "boxsets": {
        "example_box": {
            "name": "Artist — Complete Recordings (2 CDs)",
            "format": "flac",
            "mode": "flat_split",
            "root": "/path/to/box/root",
            "legacy_dirs": [],
            "mb_json": None,
            "caa_json": None,
            "cover": {
                "src": "cover.jpg",
                "embed": "missing",
                "folder_jpg": True,
            },
            "box_tags": {
                "ALBUM": "Complete Recordings",
                "ALBUMSORT": "Complete Recordings",
                "ALBUMARTIST": ["Artist"],
                "TOTALDISCS": "2",
                "MEDIA": "CD",
                "LABEL": "Deutsche Grammophon",
                "CATALOGNUMBER": "486 7405",
                "BARCODE": "028948674050",
                "DATE": "2025-10-10",
            },
            "delete_keys": ["DISCTOTAL", "TRACKTOTAL", "YEAR"],
            "move_year_to_originaldate": True,
            "discs": [
                {
                    "disc": 1,
                    "folder": "CD01 - Disc One",
                    "subtitle": "Disc One Subtitle",
                    "originaldate": None,
                    "cover_src": None,
                    "tracks": 8,
                    "src_dir": None,
                    "src_slice": None,
                },
                {
                    "disc": 2,
                    "folder": "CD02 - Disc Two",
                    "subtitle": "Disc Two Subtitle",
                    "originaldate": None,
                    "cover_src": None,
                    "tracks": 8,
                    "src_dir": None,
                    "src_slice": None,
                },
            ],
            "track_overrides": [],
        }
    },
}


def parse_disc_selection(expr: str) -> set[int]:
    """Parse a disc selection expression like `'1-3,8,9'` into a set of disc ints."""
    raw = expr.strip()
    if not raw:
        raise ValueError("Disc selection expression cannot be empty")
    out: set[int] = set()
    for token in raw.split(","):
        part = token.strip()
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) != 2 or not bounds[0].strip().isdigit() or not bounds[1].strip().isdigit():
                raise ValueError(f"Invalid disc range: {part!r}")
            start, end = int(bounds[0].strip()), int(bounds[1].strip())
            if start < 1 or end < start:
                raise ValueError(f"Invalid disc range bounds: {part!r}")
            out.update(range(start, end + 1))
        else:
            if not part.isdigit():
                raise ValueError(f"Invalid disc number: {part!r}")
            num = int(part)
            if num < 1:
                raise ValueError(f"Disc number must be >= 1: {part!r}")
            out.add(num)
    if not out:
        raise ValueError(f"No disc numbers parsed from {expr!r}")
    return out


def extract_track_sort_key(path: Path) -> tuple[int, int, str]:
    """Return `(disc_num, track_num, filename)` for deterministic track ordering."""
    name = path.name
    m_dt = re.match(r"^(\d{1,3})-(\d{1,4})(?=\D|$)", name)
    if m_dt:
        return (int(m_dt.group(1)), int(m_dt.group(2)), name)
    m_cd = re.match(r"^(?:cd|disc)\s*(\d{1,3})[\s._-]+(\d{1,4})(?=\D|$)", name, re.IGNORECASE)
    if m_cd:
        return (int(m_cd.group(1)), int(m_cd.group(2)), name)
    m_tr = re.match(r"^(\d{1,4})(?=\D|$)", name)
    if m_tr:
        return (0, int(m_tr.group(1)), name)
    return (999999, 999999, name)


def discover_audio_files(folder: Path, audio_format: str) -> list[Path]:
    """Discover non-AppleDouble audio files in `folder` sorted by `extract_track_sort_key`."""
    fmt = audio_format.strip().lower()
    if fmt not in AUDIO_EXTENSIONS:
        raise ValueError(f"Unsupported audio format: {audio_format!r}")
    if not folder.is_dir():
        raise FileNotFoundError(f"Audio directory does not exist: {folder}")
    exts = AUDIO_EXTENSIONS[fmt]
    files = [
        p
        for p in folder.iterdir()
        if p.is_file()
        and not p.name.startswith(_APPLEDOUBLE_PREFIX)
        and p.suffix.lower() in exts
    ]
    return sorted(files, key=extract_track_sort_key)


def load_mb_tracks(mb_json_path: Path) -> dict[int, list[dict[str, Any]]]:
    """Load MusicBrainz release JSON and return `{disc_num: [track_dict, ...]}`."""
    data = json.loads(mb_json_path.read_text(encoding="utf-8"))
    media = data.get("media", [])
    out: dict[int, list[dict[str, Any]]] = {}
    for idx, med in enumerate(media, start=1):
        pos = int(med.get("position") or idx)
        out[pos] = list(med.get("tracks", []))
    return out


def _as_str_list(val: Any) -> list[str]:
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        return [str(x) for x in val if x is not None and str(x) != ""]
    s = str(val)
    return [s] if s != "" else []


def _is_appledouble_name(name: str) -> bool:
    return name.startswith(_APPLEDOUBLE_PREFIX) or name == _DS_STORE


def _find_disc_dir(root: Path, disc_num: int, total_expected: int) -> Path | None:
    pat = re.compile(rf"^CD0*{disc_num}(?:\s*-|_|$)", re.IGNORECASE)
    matches = sorted(p for p in root.iterdir() if p.is_dir() and pat.match(p.name))
    if matches:
        return matches[0]
    if total_expected == 1 and disc_num == 1:
        return root
    return None


def _file_matches_box_tags(path: Path, disc_num: int, total_discs: int, box_tags: dict[str, Any]) -> bool:
    suffix = path.suffix.lower()
    exp_total_str = _as_str_list(box_tags.get("TOTALDISCS")) or [str(total_discs)]
    check_keys = ("ALBUM", "ALBUMARTIST", "MUSICBRAINZ_ALBUMID", "CATALOGNUMBER")

    if suffix == ".flac":
        from mutagen.flac import FLAC

        fl = FLAC(str(path))
        if fl.get("discnumber") != [str(disc_num)]:
            return False
        if fl.get("totaldiscs") != exp_total_str:
            return False
        for k in check_keys:
            if k in box_tags and fl.get(k.lower()) != _as_str_list(box_tags[k]):
                return False
        return True

    if suffix == ".dsf":
        from mutagen.dsf import DSF

        dsf = DSF(str(path))
        if dsf.tags is None:
            return False
        if audio_io.id3_text(dsf.tags, "TPOS") != [f"{disc_num}/{exp_total_str[0]}"]:
            return False
        for k in check_keys:
            if k not in box_tags:
                continue
            exp = _as_str_list(box_tags[k])
            frame_id = _dsf_frame_id_for_key(k)
            if audio_io.id3_text(dsf.tags, frame_id) != exp:
                return False
        return True

    if suffix in (".m4a", ".mp4", ".m4b"):
        from mutagen.mp4 import MP4

        mp4 = MP4(str(path))
        if not mp4.tags:
            return False
        if mp4.tags.get("disk") != [(disc_num, int(exp_total_str[0]))]:
            return False
        for k in check_keys:
            if k not in box_tags:
                continue
            exp = _as_str_list(box_tags[k])
            if k in _MP4_DIRECT_ATOMS:
                if list(mp4.tags.get(_MP4_DIRECT_ATOMS[k], [])) != exp:
                    return False
            else:
                atom = f"----:com.apple.iTunes:{k}"
                actual = [bytes(x).decode("utf-8", errors="replace") for x in mp4.tags.get(atom, [])]
                if actual != exp:
                    return False
        return True

    return False


def is_already_converted(root: Path, expected_discs: list[int], box_tags: dict[str, Any]) -> bool:
    """Return `True` if `root` already has expected `CD##` layout, audio files, and matching tags."""
    if not root.is_dir() or not expected_discs:
        return False
    total_discs = len(expected_discs)
    disc_dirs: list[Path] = []
    for d in expected_discs:
        dpath = _find_disc_dir(root, d, total_discs)
        if dpath is None or not dpath.is_dir():
            return False
        disc_dirs.append(dpath)
        audio_files = sorted(
            (
                p
                for p in dpath.iterdir()
                if p.is_file() and not p.name.startswith(_APPLEDOUBLE_PREFIX) and p.suffix.lower() in ALL_AUDIO_SUFFIXES
            ),
            key=extract_track_sort_key,
        )
        if not audio_files:
            return False
        if not _file_matches_box_tags(audio_files[0], d, total_discs, box_tags):
            return False
    if any(dpath != root for dpath in disc_dirs):
        stray_root_audio = any(
            p.is_file() and not p.name.startswith(_APPLEDOUBLE_PREFIX) and p.suffix.lower() in ALL_AUDIO_SUFFIXES
            for p in root.iterdir()
        )
        if stray_root_audio:
            return False
    return True


def _is_valid_jpeg_bytes(data: bytes) -> bool:
    return len(data) >= 4 and data[:2] == b"\xff\xd8" and audio_io.get_jpeg_dimensions(data) != (0, 0)


def ensure_jpeg_cover(src_path: Path, out_jpg_path: Path) -> bytes:
    """Ensure `out_jpg_path` contains a valid JPEG image converted from `src_path` (via ffmpeg if PNG/other)."""
    if not src_path.is_file():
        raise FileNotFoundError(f"Cover source file does not exist: {src_path}")
    raw = src_path.read_bytes()
    out_jpg_path.parent.mkdir(parents=True, exist_ok=True)

    if _is_valid_jpeg_bytes(raw):
        if src_path.resolve() != out_jpg_path.resolve():
            out_jpg_path.write_bytes(raw)
        return raw

    with tempfile.NamedTemporaryFile(
        dir=out_jpg_path.parent,
        prefix=".cover_conv_",
        suffix=".jpg",
        delete=False,
    ) as tmp_fh:
        tmp_path = Path(tmp_fh.name)
    try:
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-y",
                "-i",
                str(src_path),
                "-frames:v",
                "1",
                "-q:v",
                "2",
                str(tmp_path),
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        jpeg_bytes = tmp_path.read_bytes()
        if not _is_valid_jpeg_bytes(jpeg_bytes):
            raise RuntimeError(f"Converted cover is not a valid JPEG: {src_path}")
        shutil.move(str(tmp_path), str(out_jpg_path))
        return jpeg_bytes
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _dsf_frame_id_for_key(upper_key: str) -> str:
    if upper_key in _DSF_DIRECT_FRAMES:
        return _DSF_DIRECT_FRAMES[upper_key]
    if upper_key in _DSF_TXXX_ALIASES:
        return f"TXXX:{_DSF_TXXX_ALIASES[upper_key]}"
    return f"TXXX:{upper_key}"


def _resolve_optional_path(raw: str | Path | None, base: Path) -> Path | None:
    if raw is None or raw == "":
        return None
    p = Path(raw)
    return p if p.is_absolute() else (base / p)


def _collect_track_overrides(spec: dict[str, Any]) -> dict[tuple[int, int], dict[str, Any]]:
    overrides: dict[tuple[int, int], dict[str, Any]] = {}
    for entry in spec.get("track_overrides") or []:
        disc = int(entry.get("disc", 1))
        track = int(entry["track"])
        overrides[(disc, track)] = dict(entry)
    return overrides


def _build_track_updates(
    box_tags: dict[str, Any],
    disc_entry: dict[str, Any],
    track_idx: int,
    total_tracks: int,
    total_discs: int,
    mb_track: dict[str, Any] | None,
    override: dict[str, Any] | None,
    base_delete_keys: set[str],
) -> tuple[dict[str, list[str]], set[str]]:
    updates: dict[str, list[str]] = {}
    for k, v in box_tags.items():
        vals = _as_str_list(v)
        if vals:
            updates[k.upper()] = vals

    disc_num = int(disc_entry["disc"])
    updates["DISCNUMBER"] = [str(disc_num)]
    updates.setdefault("TOTALDISCS", [str(total_discs)])
    updates["TRACKNUMBER"] = [f"{track_idx:02d}"]
    updates["TOTALTRACKS"] = [str(total_tracks)]

    if disc_entry.get("subtitle"):
        updates["DISCSUBTITLE"] = [str(disc_entry["subtitle"])]
    if disc_entry.get("originaldate"):
        updates["ORIGINALDATE"] = [str(disc_entry["originaldate"])]

    if mb_track is not None:
        rec = mb_track.get("recording") or {}
        if rec.get("id"):
            updates["MUSICBRAINZ_TRACKID"] = [str(rec["id"])]
        if mb_track.get("id"):
            updates["MUSICBRAINZ_RELEASETRACKID"] = [str(mb_track["id"])]

    del_keys = set(base_delete_keys)
    if override:
        ov_tags = override.get("tags") or {}
        for k, v in ov_tags.items():
            vals = _as_str_list(v)
            if vals:
                updates[k.upper()] = vals
            else:
                updates.pop(k.upper(), None)
                del_keys.add(k.upper())
        for dk in override.get("delete_keys") or []:
            del_keys.add(str(dk).upper())

    return updates, del_keys


def _inspect_track_read_only(
    src: Path,
    audio_format: str,
    disc_num: int,
    track_idx: int,
    total_tracks: int,
    total_discs: int,
    updates: dict[str, list[str]],
    delete_keys: set[str],
    move_year_to_originaldate: bool,
    embed_mode: str,
) -> tuple[bool, int, float | None, bool]:
    """Return `(needs_tag_update, diff_count, duration_sec, needs_embed)` strictly read-only."""
    if audio_format == "flac":
        from mutagen.flac import FLAC

        fl = FLAC(str(src))
        _, chg = audio_io.canonicalize_and_update_flac(
            fl,
            updates=updates,
            delete_keys=delete_keys,
            move_year_to_originaldate=move_year_to_originaldate,
        )
        has_pic = len(fl.pictures) > 0
        needs_embed = (embed_mode == "replace") or (embed_mode == "missing" and not has_pic)
        dur = float(getattr(fl.info, "length", 0.0) or 0.0)
        return (chg > 0 or needs_embed), chg, dur, needs_embed

    if audio_format == "dsf":
        from mutagen.dsf import DSF

        dsf = DSF(str(src))
        dur = float(getattr(dsf.info, "length", 0.0) or 0.0)
        if dsf.tags is None:
            return True, len(updates) + 2, dur, embed_mode in ("missing", "replace")
        desired = _compute_dsf_desired_frames(
            dsf.tags,
            disc_num,
            track_idx,
            total_tracks,
            total_discs,
            updates,
            delete_keys,
            move_year_to_originaldate,
        )
        chg = 0
        if tuple(dsf.tags.version) != (2, 4, 0):
            chg += 1
        for fid, exp_vals in desired.items():
            if audio_io.id3_text(dsf.tags, fid) != exp_vals:
                chg += 1
        for dk in delete_keys:
            fid = _dsf_frame_id_for_key(dk)
            if fid not in desired and dsf.tags.get(fid) is not None:
                chg += 1
        if move_year_to_originaldate and dsf.tags.get("TYER") is not None:
            chg += 1
        has_apic = len(dsf.tags.getall("APIC")) > 0
        needs_embed = (embed_mode == "replace") or (embed_mode == "missing" and not has_apic)
        return (chg > 0 or needs_embed), chg, dur, needs_embed

    if audio_format == "mp4":
        from mutagen.mp4 import MP4

        mp4 = MP4(str(src))
        dur = float(getattr(mp4.info, "length", 0.0) or 0.0)
        if not mp4.tags:
            return True, len(updates) + 2, dur, embed_mode in ("missing", "replace")
        desired_atoms, delete_atoms = _compute_mp4_desired_atoms(
            mp4.tags,
            disc_num,
            track_idx,
            total_tracks,
            total_discs,
            updates,
            delete_keys,
            move_year_to_originaldate,
        )
        chg = 0
        for atom, exp_val in desired_atoms.items():
            if atom in ("disk", "trkn"):
                if mp4.tags.get(atom) != exp_val:
                    chg += 1
            elif atom.startswith("----:"):
                cur = [bytes(x).decode("utf-8", errors="replace") for x in mp4.tags.get(atom, [])]
                if cur != exp_val:
                    chg += 1
            else:
                if list(mp4.tags.get(atom, [])) != exp_val:
                    chg += 1
        for atom in delete_atoms:
            if atom in mp4.tags:
                chg += 1
        has_covr = bool(mp4.tags.get("covr"))
        needs_embed = (embed_mode == "replace") or (embed_mode == "missing" and not has_covr)
        return (chg > 0 or needs_embed), chg, dur, needs_embed

    raise ValueError(f"Unsupported audio format: {audio_format!r}")


def _compute_dsf_desired_frames(
    current_tags: Any,
    disc_num: int,
    track_idx: int,
    total_tracks: int,
    total_discs: int,
    updates: dict[str, list[str]],
    delete_keys: set[str],
    move_year_to_originaldate: bool,
) -> dict[str, list[str]]:
    desired: dict[str, list[str]] = {}
    if move_year_to_originaldate and "ORIGINALDATE" not in updates:
        existing_tdor = audio_io.id3_text(current_tags, "TDOR") if current_tags else []
        if not existing_tdor and current_tags:
            yr_vals = audio_io.id3_text(current_tags, "TXXX:YEAR") or audio_io.id3_text(current_tags, "TYER")
            if yr_vals and re.match(r"^\d{4}", yr_vals[0].strip()):
                desired["TDOR"] = [yr_vals[0].strip()]

    effective_total_discs = int((updates.get("TOTALDISCS") or [str(total_discs)])[0])
    for uk, vals in updates.items():
        if uk in ("DISCNUMBER", "TOTALDISCS", "TRACKNUMBER", "TOTALTRACKS"):
            continue
        if uk in delete_keys and uk not in updates:
            continue
        fid = _dsf_frame_id_for_key(uk)
        desired[fid] = list(vals)

    desired["TPOS"] = [f"{disc_num}/{effective_total_discs}"]
    desired["TRCK"] = [f"{track_idx}/{total_tracks}"]
    return desired


def _compute_mp4_desired_atoms(
    current_tags: Any,
    disc_num: int,
    track_idx: int,
    total_tracks: int,
    total_discs: int,
    updates: dict[str, list[str]],
    delete_keys: set[str],
    move_year_to_originaldate: bool,
) -> tuple[dict[str, Any], set[str]]:
    desired: dict[str, Any] = {}
    if move_year_to_originaldate and "ORIGINALDATE" not in updates and current_tags:
        cur_orig = current_tags.get("----:com.apple.iTunes:ORIGINALDATE")
        cur_yr = current_tags.get("----:com.apple.iTunes:YEAR")
        if not cur_orig and cur_yr:
            yr = bytes(cur_yr[0]).decode("utf-8", errors="replace").strip()
            if yr and re.match(r"^\d{4}", yr):
                desired["----:com.apple.iTunes:ORIGINALDATE"] = [yr]

    effective_total_discs = int((updates.get("TOTALDISCS") or [str(total_discs)])[0])
    for uk, vals in updates.items():
        if uk in ("DISCNUMBER", "TOTALDISCS", "TRACKNUMBER", "TOTALTRACKS"):
            continue
        if uk in _MP4_DIRECT_ATOMS:
            desired[_MP4_DIRECT_ATOMS[uk]] = list(vals)
        else:
            desired[f"----:com.apple.iTunes:{uk}"] = list(vals)

    desired["disk"] = [(disc_num, effective_total_discs)]
    desired["trkn"] = [(track_idx, total_tracks)]

    delete_atoms: set[str] = set()
    for dk in delete_keys:
        if dk in _MP4_DIRECT_ATOMS:
            atom = _MP4_DIRECT_ATOMS[dk]
        else:
            atom = f"----:com.apple.iTunes:{dk}"
        if atom not in desired:
            delete_atoms.add(atom)
    return desired, delete_atoms


def _discover_plan_disc_sources(
    spec: dict[str, Any],
    root: Path,
    audio_format: str,
    mode: str,
    discs: list[dict[str, Any]],
) -> tuple[dict[int, list[Path]], list[Path]]:
    """Resolve source audio files per disc number across `flat_split`, `consolidate`, or `in_place`."""
    disc_files: dict[int, list[Path]] = {}
    legacy_dirs: list[Path] = []

    if mode == "flat_split":
        flat_files = discover_audio_files(root, audio_format) if root.is_dir() else []
        if flat_files:
            has_slices = any(d.get("src_slice") is not None for d in discs)
            cursor = 0
            for d in discs:
                dnum = int(d["disc"])
                sl = d.get("src_slice")
                if sl is not None:
                    start, end = int(sl[0]), int(sl[1])
                    chunk = flat_files[start:end]
                else:
                    cnt = d.get("tracks")
                    if cnt is None:
                        raise ValueError(f"flat_split disc {dnum} requires 'tracks' or 'src_slice'")
                    cnt_int = int(cnt)
                    chunk = flat_files[cursor : cursor + cnt_int]
                    cursor += cnt_int
                if d.get("tracks") is not None and len(chunk) != int(d["tracks"]):
                    raise ValueError(
                        f"Disc {dnum} expected {d['tracks']} files in {root}, found {len(chunk)}"
                    )
                disc_files[dnum] = chunk
            if not has_slices and cursor != len(flat_files):
                raise ValueError(
                    f"flat_split track total mismatch in {root}: expected {cursor}, found {len(flat_files)}"
                )
        else:
            for d in discs:
                dnum = int(d["disc"])
                folder = d.get("folder") or ""
                dpath = (root / folder) if folder else root
                chunk = discover_audio_files(dpath, audio_format)
                if d.get("tracks") is not None and len(chunk) != int(d["tracks"]):
                    raise ValueError(
                        f"Disc {dnum} expected {d['tracks']} files in {dpath}, found {len(chunk)}"
                    )
                disc_files[dnum] = chunk
        return disc_files, legacy_dirs

    if mode == "consolidate":
        raw_legacy = [_resolve_optional_path(p, root) for p in (spec.get("legacy_dirs") or [])]
        explicit_legacy = [p for p in raw_legacy if p is not None]
        for ld in explicit_legacy:
            if ld.is_dir():
                legacy_dirs.append(ld)

        uses_legacy_pool = all(d.get("src_dir") is None for d in discs)
        if uses_legacy_pool and explicit_legacy:
            pool: list[Path] = []
            for ld in explicit_legacy:
                if ld.is_dir():
                    pool.extend(discover_audio_files(ld, audio_format))
            if pool:
                cursor = 0
                for d in discs:
                    dnum = int(d["disc"])
                    sl = d.get("src_slice")
                    if sl is not None:
                        chunk = pool[int(sl[0]) : int(sl[1])]
                    else:
                        cnt = d.get("tracks")
                        if cnt is None:
                            raise ValueError(f"consolidate disc {dnum} requires 'tracks' or 'src_slice'")
                        chunk = pool[cursor : cursor + int(cnt)]
                        cursor += int(cnt)
                    if d.get("tracks") is not None and len(chunk) != int(d["tracks"]):
                        raise ValueError(f"Disc {dnum} expected {d['tracks']} files, found {len(chunk)}")
                    disc_files[dnum] = chunk
                return disc_files, legacy_dirs

        for d in discs:
            dnum = int(d["disc"])
            folder = d.get("folder") or ""
            dst_dir = (root / folder) if folder else root
            src_dir = _resolve_optional_path(d.get("src_dir"), root)
            if src_dir is not None and src_dir.is_dir():
                if src_dir.resolve() != dst_dir.resolve() and src_dir not in legacy_dirs:
                    legacy_dirs.append(src_dir)
                chunk = discover_audio_files(src_dir, audio_format)
            elif dst_dir.is_dir():
                chunk = discover_audio_files(dst_dir, audio_format)
            else:
                raise FileNotFoundError(f"Missing source directory for disc {dnum}: {src_dir or dst_dir}")
            if d.get("tracks") is not None and len(chunk) != int(d["tracks"]):
                raise ValueError(f"Disc {dnum} expected {d['tracks']} files, found {len(chunk)}")
            disc_files[dnum] = chunk
        return disc_files, legacy_dirs

    if mode == "in_place":
        for d in discs:
            dnum = int(d["disc"])
            folder = d.get("folder") or ""
            dpath = (root / folder) if folder else root
            chunk = discover_audio_files(dpath, audio_format)
            if d.get("tracks") is not None and len(chunk) != int(d["tracks"]):
                raise ValueError(f"Disc {dnum} expected {d['tracks']} files in {dpath}, found {len(chunk)}")
            disc_files[dnum] = chunk
        return disc_files, legacy_dirs

    raise ValueError(f"Unsupported mode: {mode!r}")


def _resolve_cover_source(
    root: Path,
    cover_cfg: dict[str, Any],
    disc_entry: dict[str, Any],
) -> Path | None:
    if disc_entry.get("cover_src"):
        p = _resolve_optional_path(disc_entry["cover_src"], root)
        if p is not None and p.is_file():
            return p
    if cover_cfg.get("src"):
        p = _resolve_optional_path(cover_cfg["src"], root)
        if p is not None and p.is_file():
            return p
    folder_jpg = root / "folder.jpg"
    if folder_jpg.is_file():
        return folder_jpg
    return None


def _collect_non_audio_and_appledouble(
    mode: str,
    root: Path,
    legacy_dirs: list[Path],
    disc_dirs: list[Path],
) -> tuple[list[tuple[Path, str]], list[Path]]:
    non_audio: list[tuple[Path, str]] = []
    appledouble: list[Path] = []
    seen_ad: set[Path] = set()

    def _scan_dir(dpath: Path, rel_prefix: str, archive_non_audio_here: bool) -> None:
        if not dpath.is_dir():
            return
        for entry in sorted(dpath.iterdir()):
            if not entry.is_file():
                continue
            if _is_appledouble_name(entry.name):
                if entry not in seen_ad:
                    seen_ad.add(entry)
                    appledouble.append(entry)
            elif archive_non_audio_here and entry.suffix.lower() not in ALL_AUDIO_SUFFIXES:
                if entry.name == "folder.jpg":
                    continue
                rel = f"{rel_prefix}/{entry.name}" if rel_prefix else entry.name
                non_audio.append((entry, rel))

    if mode == "flat_split":
        _scan_dir(root, "", archive_non_audio_here=True)
    elif mode == "consolidate":
        for ld in legacy_dirs:
            _scan_dir(ld, ld.name, archive_non_audio_here=(ld.resolve() != root.resolve()))

    for dd in disc_dirs:
        if dd.is_dir():
            for entry in sorted(dd.iterdir()):
                if entry.is_file() and _is_appledouble_name(entry.name) and entry not in seen_ad:
                    seen_ad.add(entry)
                    appledouble.append(entry)
    return non_audio, appledouble


def plan_boxset(
    key: str,
    spec: dict[str, Any],
    *,
    selected_discs: set[int] | None = None,
    include_done: bool = False,
) -> dict[str, Any]:
    """Build a strictly read-only execution plan for one box-set entry in `spec`."""
    audio_format = str(spec.get("format", "flac")).strip().lower()
    if audio_format not in AUDIO_EXTENSIONS:
        raise ValueError(f"[{key}] Unsupported format: {audio_format!r}")
    mode = str(spec.get("mode", "flat_split")).strip().lower()
    if mode not in ("flat_split", "consolidate", "in_place"):
        raise ValueError(f"[{key}] Unsupported mode: {mode!r}")

    root = Path(spec["root"])
    discs = sorted(spec.get("discs") or [], key=lambda d: int(d["disc"]))
    if not discs:
        raise ValueError(f"[{key}] Spec contains no discs")

    all_disc_nums = [int(d["disc"]) for d in discs]
    box_tags = dict(spec.get("box_tags") or {})
    total_discs = int(box_tags.get("TOTALDISCS") or len(discs))
    cover_cfg = dict(spec.get("cover") or {})
    embed_mode = str(cover_cfg.get("embed", "missing")).strip().lower()
    if embed_mode not in ("missing", "replace", "preserve"):
        raise ValueError(f"[{key}] Unsupported cover.embed mode: {embed_mode!r}")
    folder_jpg_enabled = bool(cover_cfg.get("folder_jpg", True))

    done = is_already_converted(root, all_disc_nums, box_tags)
    if done and not include_done:
        return {
            "key": key,
            "name": spec.get("name", key),
            "format": audio_format,
            "mode": mode,
            "root": root,
            "already_converted": True,
            "skipped": True,
            "discs": [],
            "tracks": [],
            "cover": {
                "src": None,
                "embed": embed_mode,
                "folder_jpg": folder_jpg_enabled,
                "folder_jpg_targets": [],
            },
            "non_audio_archive": [],
            "appledouble_files": [],
            "legacy_dirs": [],
            "warnings": [],
        }

    disc_files, legacy_dirs = _discover_plan_disc_sources(spec, root, audio_format, mode, discs)
    mb_tracks_by_disc: dict[int, list[dict[str, Any]]] = {}
    if spec.get("mb_json"):
        mb_path = _resolve_optional_path(spec["mb_json"], root)
        if mb_path is not None:
            mb_tracks_by_disc = load_mb_tracks(mb_path)

    base_delete_keys = {str(k).upper() for k in (spec.get("delete_keys") or [])}
    move_year = bool(spec.get("move_year_to_originaldate", False))
    overrides = _collect_track_overrides(spec)
    warnings: list[str] = []

    planned_discs: list[dict[str, Any]] = []
    planned_tracks: list[dict[str, Any]] = []
    folder_jpg_targets: list[Path] = []
    seen_targets: set[Path] = set()
    touched_disc_dirs: list[Path] = []

    if folder_jpg_enabled:
        root_fj = root / "folder.jpg"
        folder_jpg_targets.append(root_fj)
        seen_targets.add(root_fj)

    for d in discs:
        dnum = int(d["disc"])
        if selected_discs is not None and dnum not in selected_discs:
            continue
        files = disc_files[dnum]
        folder = d.get("folder") or ""
        dst_dir = (root / folder) if folder else root
        touched_disc_dirs.append(dst_dir)

        mb_list = mb_tracks_by_disc.get(dnum)
        if mb_list is not None and len(mb_list) != len(files):
            raise ValueError(
                f"[{key}] CD{dnum:02d} MB track count {len(mb_list)} != audio count {len(files)}"
            )

        disc_cover = _resolve_cover_source(root, cover_cfg, d)
        if folder_jpg_enabled and dst_dir not in seen_targets:
            fj = dst_dir / "folder.jpg"
            if fj not in seen_targets:
                folder_jpg_targets.append(fj)
                seen_targets.add(fj)

        planned_discs.append({
            "disc": dnum,
            "folder": folder,
            "dst_dir": dst_dir,
            "subtitle": d.get("subtitle"),
            "track_count": len(files),
            "cover_src": disc_cover,
        })

        for t_idx, src in enumerate(files, start=1):
            dst = src if mode == "in_place" else (dst_dir / src.name)
            if src.resolve() != dst.resolve() and dst.exists():
                raise FileExistsError(f"[{key}] Destination already exists, refusing to overwrite: {dst}")

            mbt = mb_list[t_idx - 1] if mb_list is not None else None
            ov = overrides.get((dnum, t_idx))
            updates, del_keys = _build_track_updates(
                box_tags,
                d,
                t_idx,
                len(files),
                total_discs,
                mbt,
                ov,
                base_delete_keys,
            )
            needs_tag, diff_cnt, actual_dur, needs_embed = _inspect_track_read_only(
                src,
                audio_format,
                dnum,
                t_idx,
                len(files),
                total_discs,
                updates,
                del_keys,
                move_year,
                embed_mode,
            )
            if (needs_embed or folder_jpg_enabled) and disc_cover is None and embed_mode != "preserve":
                pass  # May be extracted from embedded art if available or validated on apply

            mb_dur: float | None = None
            dur_delta: float | None = None
            dur_warn: str | None = None
            if mbt is not None:
                raw_ms = mbt.get("length") or (mbt.get("recording") or {}).get("length")
                if raw_ms:
                    mb_dur = float(raw_ms) / 1000.0
                    if actual_dur is not None:
                        dur_delta = abs(actual_dur - mb_dur)
                        if dur_delta > 1.0:
                            dur_warn = (
                                f"[{key}] CD{dnum:02d} T{t_idx:02d} {src.name}: "
                                f"duration delta {dur_delta:.2f}s (> 1.00s vs MB)"
                            )
                            warnings.append(dur_warn)

            planned_tracks.append({
                "disc": dnum,
                "track": t_idx,
                "total_tracks": len(files),
                "total_discs": total_discs,
                "src": src,
                "dst": dst,
                "updates": updates,
                "delete_keys": sorted(del_keys),
                "move_year_to_originaldate": move_year,
                "cover_src": disc_cover,
                "embed_mode": embed_mode,
                "needs_tag_update": needs_tag,
                "tag_diff_count": diff_cnt,
                "needs_embed": needs_embed,
                "needs_move": src.resolve() != dst.resolve(),
                "mb_duration_sec": mb_dur,
                "actual_duration_sec": actual_dur,
                "duration_delta_sec": dur_delta,
                "duration_warning": dur_warn,
            })

    dst_seen: set[Path] = set()
    for tr in planned_tracks:
        d_res = tr["dst"].resolve()
        if d_res in dst_seen:
            raise ValueError(f"[{key}] Duplicate destination path in plan: {tr['dst']}")
        dst_seen.add(d_res)

    non_audio, appledouble = _collect_non_audio_and_appledouble(
        mode,
        root,
        legacy_dirs,
        touched_disc_dirs,
    )
    box_cover_src = _resolve_cover_source(root, cover_cfg, {})

    return {
        "key": key,
        "name": spec.get("name", key),
        "format": audio_format,
        "mode": mode,
        "root": root,
        "already_converted": done,
        "skipped": False,
        "discs": planned_discs,
        "tracks": planned_tracks,
        "cover": {
            "src": box_cover_src,
            "embed": embed_mode,
            "folder_jpg": folder_jpg_enabled,
            "folder_jpg_targets": folder_jpg_targets,
        },
        "non_audio_archive": non_audio,
        "appledouble_files": appledouble,
        "legacy_dirs": legacy_dirs,
        "warnings": warnings,
    }


def run_dry_run(plans: list[dict[str, Any]]) -> None:
    """Print a human-readable dry-run summary without modifying any files or directories."""
    print("=" * 90)
    print("BOXSET TOOL DRY-RUN PLAN [STRICTLY READ-ONLY — NO FILES MODIFIED]")
    print("=" * 90)
    for plan in plans:
        key = plan["key"]
        print(f"\n[{key.upper()}] {plan['name']}")
        print(f"  Format / Mode : {plan['format']} / {plan['mode']}")
        print(f"  Root          : {plan['root']}")
        if plan["skipped"]:
            print("  Status        : ALREADY CONVERTED (skipped; pass --include-done to force)")
            continue
        tracks = plan["tracks"]
        moves = sum(1 for t in tracks if t["needs_move"])
        retags = sum(1 for t in tracks if t["needs_tag_update"])
        embeds = sum(1 for t in tracks if t["needs_embed"])
        print(f"  Discs / Tracks: {len(plan['discs'])} / {len(tracks)}")
        print(f"  Moves / Retags: {moves} moves | {retags} tag updates | {embeds} embeds")
        cov = plan["cover"]
        cov_name = cov["src"].name if cov["src"] else "embedded/none"
        print(
            f"  Cover         : src={cov_name} | embed={cov['embed']} | "
            f"folder.jpg targets={len(cov['folder_jpg_targets'])}"
        )
        print(
            f"  Cleanup       : archive_non_audio={len(plan['non_audio_archive'])} | "
            f"appledouble={len(plan['appledouble_files'])}"
        )
        for d in plan["discs"]:
            sub = d["subtitle"] or ""
            print(f"    CD{d['disc']:02d}: {d['folder'] or '.'} ({d['track_count']}t) {sub}")
        for w in plan["warnings"]:
            print(f"  WARNING: {w}")


def _snapshot_track(path: Path, audio_format: str) -> tuple[dict[str, Any], dict[str, Any]]:
    if audio_format == "flac":
        snap = audio_io.snapshot_flac(path)
        pre = {
            "audio_md5": snap["audio_md5"],
            "total_samples": snap["total_samples"],
            "picture_shas": list(snap["picture_shas"]),
        }
        return snap, pre
    if audio_format == "dsf":
        snap = audio_io.snapshot_dsf(path)
        pre = {
            "dsd_audio": dict(snap["dsd_audio"]),
            "apic_shas": list(snap["apic_shas"]),
        }
        return snap, pre
    if audio_format == "mp4":
        snap = audio_io.snapshot_mp4(path)
        pcm_md5 = audio_io.decoded_pcm_md5(path)
        snap["pcm_md5"] = pcm_md5
        pre = {
            "pcm_md5": pcm_md5,
            "cover_shas": list(snap["cover_shas"]),
        }
        return snap, pre
    raise ValueError(f"Unsupported audio format: {audio_format!r}")


def _load_cover_jpeg_bytes(
    cover_src: Path | None,
    cache: dict[Path, bytes],
) -> bytes | None:
    if cover_src is None:
        return None
    resolved = cover_src.resolve()
    if resolved in cache:
        return cache[resolved]
    with tempfile.TemporaryDirectory() as tmp:
        out_jpg = Path(tmp) / "cover.jpg"
        jpeg_bytes = ensure_jpeg_cover(cover_src, out_jpg)
    cache[resolved] = jpeg_bytes
    return jpeg_bytes


def _apply_and_verify_track(
    tr: dict[str, Any],
    audio_format: str,
    pre: dict[str, Any],
    cover_cache: dict[Path, bytes],
    skip_embed_art: bool,
) -> None:
    src: Path = tr["src"]
    updates: dict[str, list[str]] = tr["updates"]
    delete_keys: set[str] = set(tr["delete_keys"])
    move_year = bool(tr["move_year_to_originaldate"])
    embed_mode = "preserve" if skip_embed_art else tr["embed_mode"]
    jpeg_bytes = _load_cover_jpeg_bytes(tr["cover_src"], cover_cache) if embed_mode != "preserve" else None

    if audio_format == "flac":
        from mutagen.flac import FLAC

        fl = FLAC(str(src))
        merged, chg = audio_io.canonicalize_and_update_flac(
            fl,
            updates=updates,
            delete_keys=delete_keys,
            move_year_to_originaldate=move_year,
        )
        need_save = chg > 0
        expected_pic_shas = list(pre["picture_shas"])
        if jpeg_bytes is not None and (embed_mode == "replace" or (embed_mode == "missing" and not fl.pictures)):
            pic = audio_io.make_jpeg_picture(jpeg_bytes, desc="Front Cover", pic_type=3)
            if embed_mode == "replace":
                fl.clear_pictures()
                expected_pic_shas = [audio_io.sha256_bytes(jpeg_bytes)]
            else:
                expected_pic_shas.append(audio_io.sha256_bytes(jpeg_bytes))
            fl.add_picture(pic)
            need_save = True
        if need_save:
            audio_io.write_canonical_vorbis(fl, merged)
            fl.save()

        if not audio_io.verify_flac_stream(src):
            raise RuntimeError(f"FLAC stream verification failed after write: {src}")
        fl_after = FLAC(str(src))
        if f"{fl_after.info.md5_signature:032x}" != pre["audio_md5"]:
            raise RuntimeError(f"FLAC audio MD5 changed on {src}")
        if fl_after.info.total_samples != pre["total_samples"]:
            raise RuntimeError(f"FLAC total_samples changed on {src}")
        for raw_k, _ in list(fl_after.tags or []):
            if raw_k != raw_k.upper():
                raise RuntimeError(f"Non-uppercase Vorbis key {raw_k!r} left in {src}")
        for uk, exp_vals in updates.items():
            if fl_after.get(uk.lower()) != exp_vals:
                raise RuntimeError(f"FLAC tag mismatch on {src} [{uk}]: {fl_after.get(uk.lower())} != {exp_vals}")
        for dk in delete_keys:
            if dk.upper() not in updates and dk.lower() in fl_after:
                raise RuntimeError(f"Deleted FLAC key {dk} still present in {src}")
        actual_pic_shas = [audio_io.sha256_bytes(bytes(p.data)) for p in fl_after.pictures]
        if actual_pic_shas != expected_pic_shas:
            raise RuntimeError(f"FLAC picture SHA mismatch on {src}")
        return

    if audio_format == "dsf":
        from mutagen.dsf import DSF
        from mutagen.id3 import APIC, Encoding

        dsf = DSF(str(src))
        if dsf.tags is None:
            dsf.add_tags()
        desired = _compute_dsf_desired_frames(
            dsf.tags,
            tr["disc"],
            tr["track"],
            tr["total_tracks"],
            tr["total_discs"],
            updates,
            delete_keys,
            move_year,
        )
        for fid, vals in desired.items():
            audio_io.set_id3_frame(dsf.tags, fid, vals)
        for dk in delete_keys:
            fid = _dsf_frame_id_for_key(dk)
            if fid not in desired:
                dsf.tags.delall(fid)
        if move_year:
            dsf.tags.delall("TYER")
            if "TXXX:YEAR" not in desired:
                dsf.tags.delall("TXXX:YEAR")

        expected_apic_shas = list(pre["apic_shas"])
        if jpeg_bytes is not None and (embed_mode == "replace" or (embed_mode == "missing" and not dsf.tags.getall("APIC"))):
            if embed_mode == "replace":
                dsf.tags.delall("APIC")
                expected_apic_shas = [audio_io.sha256_bytes(jpeg_bytes)]
            else:
                expected_apic_shas.append(audio_io.sha256_bytes(jpeg_bytes))
            dsf.tags.add(APIC(encoding=Encoding.UTF8, mime="image/jpeg", type=3, desc="Front Cover", data=jpeg_bytes))

        dsf.save(v2_version=4)

        afp_after = audio_io.dsf_audio_fingerprint(src)
        afp_before = pre["dsd_audio"]
        if afp_after["audio_sha256"] != afp_before["audio_sha256"]:
            raise RuntimeError(f"DSD audio SHA-256 changed on {src}")
        if afp_after["audio_bytes"] != afp_before["audio_bytes"]:
            raise RuntimeError(f"DSD audio size changed on {src}")
        if afp_before["meta_offset"] != 0 and afp_after["meta_offset"] != afp_before["meta_offset"]:
            raise RuntimeError(f"DSD meta_offset changed on {src}")

        dsf_after = DSF(str(src))
        if dsf_after.tags is None or tuple(dsf_after.tags.version) != (2, 4, 0):
            raise RuntimeError(f"DSF ID3 version is not v2.4 on {src}")
        for fid, exp_vals in desired.items():
            frame = dsf_after.tags.get(fid)
            if frame is None or audio_io.id3_text(dsf_after.tags, fid) != exp_vals:
                raise RuntimeError(f"DSF ID3 readback mismatch on {src} [{fid}]")
            if getattr(frame, "encoding", None) != Encoding.UTF8:
                raise RuntimeError(f"DSF ID3 frame {fid} is not UTF-8 on {src}")
        actual_apics = [audio_io.sha256_bytes(bytes(f.data)) for f in dsf_after.tags.getall("APIC")]
        if actual_apics != expected_apic_shas:
            raise RuntimeError(f"DSF APIC SHA mismatch on {src}")
        return

    if audio_format == "mp4":
        from mutagen.mp4 import AtomDataType, MP4, MP4Cover, MP4FreeForm

        mp4 = MP4(str(src))
        if mp4.tags is None:
            mp4.add_tags()
        desired_atoms, delete_atoms = _compute_mp4_desired_atoms(
            mp4.tags,
            tr["disc"],
            tr["track"],
            tr["total_tracks"],
            tr["total_discs"],
            updates,
            delete_keys,
            move_year,
        )
        for atom, val in desired_atoms.items():
            if atom.startswith("----:"):
                mp4.tags[atom] = [MP4FreeForm(str(x).encode("utf-8"), AtomDataType.UTF8) for x in val]
            else:
                mp4.tags[atom] = val
        for atom in delete_atoms:
            mp4.tags.pop(atom, None)

        expected_covr_shas = list(pre["cover_shas"])
        if jpeg_bytes is not None and (embed_mode == "replace" or (embed_mode == "missing" and not mp4.tags.get("covr"))):
            cov = MP4Cover(jpeg_bytes, imageformat=MP4Cover.FORMAT_JPEG)
            if embed_mode == "replace":
                mp4.tags["covr"] = [cov]
                expected_covr_shas = [audio_io.sha256_bytes(jpeg_bytes)]
            else:
                mp4.tags["covr"] = list(mp4.tags.get("covr", [])) + [cov]
                expected_covr_shas.append(audio_io.sha256_bytes(jpeg_bytes))
        mp4.save()

        if audio_io.decoded_pcm_md5(src) != pre["pcm_md5"]:
            raise RuntimeError(f"MP4 decoded PCM MD5 changed on {src}")
        mp4_after = MP4(str(src))
        if not mp4_after.tags:
            raise RuntimeError(f"MP4 tags missing after save on {src}")
        for atom, exp_val in desired_atoms.items():
            if atom in ("disk", "trkn"):
                if mp4_after.tags.get(atom) != exp_val:
                    raise RuntimeError(f"MP4 atom {atom} mismatch on {src}")
            elif atom.startswith("----:"):
                actual = [bytes(x).decode("utf-8", errors="replace") for x in mp4_after.tags.get(atom, [])]
                if actual != exp_val:
                    raise RuntimeError(f"MP4 freeform atom {atom} mismatch on {src}")
            else:
                if list(mp4_after.tags.get(atom, [])) != exp_val:
                    raise RuntimeError(f"MP4 atom {atom} mismatch on {src}")
        actual_covrs = [audio_io.sha256_bytes(bytes(c)) for c in mp4_after.tags.get("covr", [])]
        if actual_covrs != expected_covr_shas:
            raise RuntimeError(f"MP4 covr SHA mismatch on {src}")
        return

    raise ValueError(f"Unsupported audio format: {audio_format!r}")


def run_apply(
    plans: list[dict[str, Any]],
    *,
    backup_dir: Path,
    archive_dir: Path,
    skip_embed_art: bool = False,
    cleanup_appledouble: bool = False,
) -> dict[str, Any]:
    """Execute planned box-set conversions with backup snapshots and bit-exact verification."""
    active_plans = [p for p in plans if not p["skipped"]]
    if not active_plans:
        return {
            "applied_boxes": 0,
            "tracks_processed": 0,
            "backup_files": [],
            "archived_files": 0,
            "appledouble_removed": 0,
        }

    # Pre-flight collision & FLAC integrity checks before creating any files
    for plan in active_plans:
        seen_dst: set[Path] = set()
        for tr in plan["tracks"]:
            src, dst = tr["src"], tr["dst"]
            d_res = dst.resolve()
            if d_res in seen_dst:
                raise ValueError(f"[{plan['key']}] Duplicate destination in plan: {dst}")
            seen_dst.add(d_res)
            if src.resolve() != d_res and dst.exists():
                raise FileExistsError(f"[{plan['key']}] Destination already exists, refusing to overwrite: {dst}")
            if plan["format"] == "flac" and not audio_io.verify_flac_stream(src):
                raise RuntimeError(f"[{plan['key']}] Pre-flight flac -t failed on {src}")

    timestamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d_%H%M%S")
    backup_dir.mkdir(parents=True, exist_ok=True)

    backup_files: list[str] = []
    tracks_processed = 0
    archived_files = 0
    appledouble_removed = 0
    cover_cache: dict[Path, bytes] = {}

    for plan in active_plans:
        key = plan["key"]
        audio_format = plan["format"]
        tracks = plan["tracks"]

        # Step 1: Snapshot all affected audio files to JSON backup
        snapshots: list[dict[str, Any]] = []
        pre_states: dict[Path, dict[str, Any]] = {}
        for tr in tracks:
            snap, pre = _snapshot_track(tr["src"], audio_format)
            snap["boxset_key"] = key
            snap["planned_dst"] = str(tr["dst"])
            snapshots.append(snap)
            pre_states[tr["src"]] = pre

        backup_path = backup_dir / f"tags_backup_{key}_{timestamp}.json"
        backup_path.write_text(
            json.dumps({"generated_at": timestamp, "boxset_key": key, "files": snapshots}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        backup_files.append(str(backup_path))

        # Step 2: Retag/embed cover and verify bit-exact BEFORE moving
        for tr in tracks:
            _apply_and_verify_track(
                tr,
                audio_format,
                pre_states[tr["src"]],
                cover_cache,
                skip_embed_art,
            )
            tracks_processed += 1

        # Step 3: Move verified files into destination disc folders & install folder.jpg
        for tr in tracks:
            src, dst = tr["src"], tr["dst"]
            dst.parent.mkdir(parents=True, exist_ok=True)
            if src.resolve() != dst.resolve():
                if dst.exists():
                    raise FileExistsError(f"[{key}] Destination already exists before move: {dst}")
                shutil.move(str(src), str(dst))

        cov = plan["cover"]
        if cov["folder_jpg"]:
            root_fj = plan["root"] / "folder.jpg"
            box_cov_src = cov["src"]
            if box_cov_src is not None and box_cov_src.is_file() and not root_fj.exists():
                ensure_jpeg_cover(box_cov_src, root_fj)
            for d in plan["discs"]:
                d_fj = d["dst_dir"] / "folder.jpg"
                d_src = d["cover_src"] or (root_fj if root_fj.is_file() else box_cov_src)
                if d_src is not None and d_src.is_file() and not d_fj.exists():
                    ensure_jpeg_cover(d_src, d_fj)

        # Step 4: Archive non-audio files, optionally clean AppleDouble, rmdir empty legacy dirs
        for src_na, rel_sub in plan["non_audio_archive"]:
            if not src_na.exists():
                continue
            arch_dst = archive_dir / key / rel_sub
            arch_dst.parent.mkdir(parents=True, exist_ok=True)
            if arch_dst.exists():
                arch_dst = arch_dst.with_name(f"{arch_dst.stem}_{timestamp}{arch_dst.suffix}")
            shutil.move(str(src_na), str(arch_dst))
            archived_files += 1

        if cleanup_appledouble:
            for ad_path in plan["appledouble_files"]:
                if ad_path.exists():
                    ad_path.unlink()
                    appledouble_removed += 1

        for ld in plan["legacy_dirs"]:
            if ld.is_dir() and ld.resolve() != plan["root"].resolve() and not any(ld.iterdir()):
                ld.rmdir()

    return {
        "applied_boxes": len(active_plans),
        "tracks_processed": tracks_processed,
        "backup_files": backup_files,
        "archived_files": archived_files,
        "appledouble_removed": appledouble_removed,
    }


def _verify_plans_acoustid(plans: list[dict[str, Any]], api_key: str) -> None:
    """Run optional read-only Chromaprint + AcoustID v2 verification on planned tracks."""
    import reconcile_acoustid

    cache_conn = reconcile_acoustid.init_fp_cache(Path(":memory:"))
    last_call = [0.0]
    try:
        print("\n=== ACOUSTID VERIFICATION (READ-ONLY) ===")
        for plan in plans:
            if plan["skipped"]:
                continue
            for tr in plan["tracks"]:
                src: Path = tr["src"]
                st = src.stat()
                fp_res = reconcile_acoustid.compute_chromaprint(
                    str(src),
                    st.st_size,
                    st.st_mtime_ns,
                    tr["actual_duration_sec"],
                    cache_conn,
                )
                if fp_res is None:
                    print(f"  [ACOUSTID] {plan['key']} CD{tr['disc']:02d} T{tr['track']:02d}: fingerprint failed")
                    continue
                dur_int, fp = fp_res
                resp = reconcile_acoustid.lookup_acoustid(
                    api_key,
                    "boxset_tool",
                    dur_int,
                    fp,
                    cache_conn,
                    last_call,
                )
                results = (resp or {}).get("results") or []
                top_score = results[0].get("score") if results else None
                print(
                    f"  [ACOUSTID] {plan['key']} CD{tr['disc']:02d} T{tr['track']:02d} "
                    f"{src.name}: matches={len(results)} top_score={top_score}"
                )
    finally:
        cache_conn.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `boxset_tool.py`."""
    parser = argparse.ArgumentParser(
        description="Generic spec-driven Roon box-set organizer (FLAC, DSF, MP4/M4A)."
    )
    parser.add_argument("--spec", type=Path, help="Path to JSON box-set specification file.")
    parser.add_argument(
        "--print-example-spec",
        action="store_true",
        help="Print a complete, documented example JSON spec to stdout and exit 0.",
    )
    mode_grp = parser.add_mutually_exclusive_group()
    mode_grp.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Strictly read-only preview (default).",
    )
    mode_grp.add_argument(
        "--apply",
        action="store_true",
        help="Execute conversions with backup snapshots and bit-exact verification.",
    )
    parser.add_argument("--only", default="", help="Comma-separated subset of box-set keys.")
    parser.add_argument("--discs", default="", help="Optional disc number subset (e.g., 1-3,8,9).")
    parser.add_argument("--backup-dir", type=Path, default=None, help="Override backup directory from spec.")
    parser.add_argument("--archive-dir", type=Path, default=None, help="Override archive directory from spec.")
    parser.add_argument("--include-done", action="store_true", help="Process even if already converted.")
    parser.add_argument("--skip-embed-art", action="store_true", help="Install folder.jpg without modifying embedded art.")
    parser.add_argument(
        "--cleanup-appledouble",
        action="store_true",
        help="Remove macOS ._* and .DS_Store files from processed directories on --apply.",
    )
    parser.add_argument(
        "--verify-acoustid",
        default="",
        metavar="API_KEY",
        help="Optional read-only Chromaprint + AcoustID v2 verification of planned tracks.",
    )

    args = parser.parse_args(argv)

    if args.print_example_spec:
        print(json.dumps(EXAMPLE_SPEC, indent=2, ensure_ascii=False))
        return 0

    if args.spec is None:
        parser.error("--spec is required unless --print-example-spec is specified")

    raw_spec = json.loads(args.spec.read_text(encoding="utf-8"))
    boxsets: dict[str, dict[str, Any]] = raw_spec.get("boxsets") or {}
    if args.only.strip():
        selected_keys = [k.strip() for k in args.only.split(",") if k.strip()]
        unknown = [k for k in selected_keys if k not in boxsets]
        if unknown:
            raise KeyError(f"Unknown boxset key(s) in --only: {unknown}")
    else:
        selected_keys = list(boxsets.keys())

    selected_discs = parse_disc_selection(args.discs) if args.discs.strip() else None

    plans = [
        plan_boxset(
            k,
            boxsets[k],
            selected_discs=selected_discs,
            include_done=args.include_done,
        )
        for k in selected_keys
    ]

    if args.verify_acoustid.strip():
        _verify_plans_acoustid(plans, args.verify_acoustid.strip())

    if not args.apply:
        run_dry_run(plans)
        return 0

    backup_dir = args.backup_dir or Path(raw_spec.get("backup_dir") or "backups/boxset_run")
    archive_dir = args.archive_dir or Path(raw_spec.get("archive_dir") or (backup_dir / "archived_non_audio"))
    summary = run_apply(
        plans,
        backup_dir=backup_dir,
        archive_dir=archive_dir,
        skip_embed_art=args.skip_embed_art,
        cleanup_appledouble=args.cleanup_appledouble,
    )
    print(json.dumps(summary, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
