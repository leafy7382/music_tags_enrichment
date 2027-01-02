#!/usr/bin/env python3
"""Safe, verification-first tag & format enrichment writer for `proposed_enrichment.db`.

MODES:
  1. `--dry-run` (default): Zero-write preflight across all selected approved files — checks
     concurrency guards (`file_size`, `mtime_ns`), strict UTF-8, foreign APIC availability,
     non-empty native tag safety before strips, and zero ALAC->FLAC destination collisions.
  2. `--sandbox-dir <dir>`: Copies selected pilot files strictly read-only into an isolated
     sandbox outside `$HOME/Music`, runs the exact write + verification pipeline (including
     3A native multi-value splitting and ALAC->FLAC archive move), and writes a JSON report.
  3. `--apply-live --i-have-confirmed-live-writes --backup-dir <dir> --ledger-db <path>`:
     Phased, resumable live executor gated on:
       - `review_decision = 'approved'` ONLY (`reviewer_override` takes precedence)
       - `roonserver` inactive check (refuses to run while RoonServer is active unless
         `--allow-roon-running` is explicitly specified)
       - `file_size` + `mtime_ns` concurrency guard per file
       - Required `flac` / `ffmpeg` tools present before the first write
       - Pre-write JSON tag snapshots (+ raw pre-strip FLAC backups)
       - Full copy of each in-place file while it is written, restored if any step fails
       - Bit-identical FLAC audio MD5 + `flac -t --silent` + full tag/cover read-back
       - Bit-exact decoded PCM MD5 for ALAC->FLAC + atomic rename + `.m4a` archival (never `rm`)
       - ID3v2.4 UTF-8 (`encoding=3`) + APIC SHA-256 + DSD audio invariants for DSF
       - Fail-fast threshold (`--max-errors 1` default) + idempotent `execution_ledger.db`
  4. `--rollback --backup-dir <dir> --ledger-db <path> [--albums ...]`:
     Deterministic per-file / per-album rollback using saved snapshots, pre-strip FLACs,
     and archived `.m4a` files.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

from mutagen.dsf import DSF
from mutagen.flac import FLAC, Picture
from mutagen.id3 import (
    GRP1,
    ID3,
    MVIN,
    MVNM,
    TALB,
    TCOM,
    TCOP,
    TCON,
    TDOR,
    TDRC,
    TIT1,
    TIT2,
    TMCL,
    TMED,
    TPE1,
    TPE2,
    TPE3,
    TPOS,
    TPUB,
    TRCK,
    TSO2,
    TSOA,
    TSOP,
    TSOT,
    TSRC,
    TXXX,
    UFID,
    WXXX,
    Encoding,
    delete as id3_delete,
)
from mutagen.mp4 import MP4, AtomDataType, MP4Cover, MP4FreeForm

from audio_io import (
    MULTI_VALUE_SPLIT_KEYS,
    NEVER_SPLIT,
    canonicalize_and_update_flac,
    decoded_pcm_md5,
    dedup_preserve,
    dsf_audio_fingerprint,
    parse_image_dimensions,
    roon_stop_hint,
    sha256_bytes,
    split_multivalue_artists,
    verify_flac_stream,
    write_canonical_vorbis,
)

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_PROP_DB = BASE_DIR / "proposed_enrichment.db"
DEFAULT_ORIG_DB = BASE_DIR / "music_catalog.db"

VALID_PHASES = (
    "all",
    "phase1_flac",
    "phase2_alac_to_flac",
    "phase2_dsf_id3v24",
    "phase2_m4a_aac",
)

_ARTIST_LIKE_KEYS: frozenset[str] = frozenset({
    "ALBUMARTIST",
    "ARTIST",
    "ARTISTS",
    "COMPOSER",
    "CONDUCTOR",
    "PRODUCER",
    "ENGINEER",
    "ARRANGER",
})

_SLASH_SPLIT_KEYS: frozenset[str] = frozenset({
    "ALBUMARTIST",
    "ARTIST",
    "ARTISTS",
})

ID3_TEXT_FRAME_CLASSES: dict[str, Any] = {
    "TIT2": TIT2,
    "TPE1": TPE1,
    "TPE2": TPE2,
    "TALB": TALB,
    "TCOM": TCOM,
    "TPE3": TPE3,
    "TCON": TCON,
    "TPUB": TPUB,
    "TSRC": TSRC,
    "TMED": TMED,
    "TCOP": TCOP,
    "TSOT": TSOT,
    "TSOA": TSOA,
    "TSOP": TSOP,
    "TSO2": TSO2,
    "MVNM": MVNM,
    "GRP1": GRP1,
    "TIT1": TIT1,
    "TRCK": TRCK,
    "TPOS": TPOS,
    "TDRC": TDRC,
    "TDOR": TDOR,
}


def format_tag_values(
    tag_key: str,
    raw_value: str,
    container: str,
    *,
    split_multivalue: bool = True,
) -> list[str]:
    """Return validated strict UTF-8 value list for target container (`vorbis`, `id3v24`, `mp4`)."""
    s = str(raw_value).strip()
    s.encode("utf-8", errors="strict")
    if not s:
        return []
    key = tag_key.upper()
    if split_multivalue and container in ("vorbis", "id3v24") and key in MULTI_VALUE_SPLIT_KEYS:
        if key in _ARTIST_LIKE_KEYS:
            parts = split_multivalue_artists(
                [s],
                allow_slash=(key in _SLASH_SPLIT_KEYS),
                never_split=NEVER_SPLIT,
            )
        else:
            parts = dedup_preserve(s.split("; "))
        for pt in parts:
            pt.encode("utf-8", errors="strict")
        if parts:
            return parts
    return [s]


def running_roon_processes() -> list[str] | None:
    """Return names of running Roon server processes, or None if they cannot be listed."""
    try:
        res = subprocess.run(
            ["pgrep", "-lx", "RoonServer|RoonAppliance"],
            capture_output=True,
            text=True,
            check=False,
        )
    except FileNotFoundError:
        return None
    if res.returncode not in (0, 1):
        return None
    return sorted({line.split(maxsplit=1)[1] for line in res.stdout.splitlines() if " " in line})


def check_roonserver_inactive() -> tuple[bool, str]:
    """Return (is_inactive, status_text) for a Roon server on this machine.

    Checks the systemd service and running processes, since macOS has no systemd and Linux
    installs may not use the service. Reports not inactive if neither check is available.
    """
    service_status = _roonserver_service_status()
    if service_status == "active":
        return False, service_status
    processes = running_roon_processes()
    if processes:
        return False, f"running ({', '.join(processes)})"
    if processes is None and service_status is None:
        return False, "unknown (neither systemctl nor pgrep is available)"
    return True, service_status or "not running"


def _roonserver_service_status() -> str | None:
    """Return the roonserver systemd status, or None without systemctl."""
    try:
        res = subprocess.run(
            ["systemctl", "is-active", "roonserver"],
            capture_output=True,
            text=True,
            check=False,
        )
        return (res.stdout or res.stderr or "").strip() or f"rc={res.returncode}"
    except FileNotFoundError:
        return None


def missing_audio_tools(plan: list[dict[str, Any]]) -> list[str]:
    """Return command-line tools that `plan` needs for verification but that are not installed."""
    needed: set[str] = set()
    for item in plan:
        if item["alac_op"]:
            needed.update(("ffmpeg", "flac"))
        elif item["audio_format"] == "FLAC":
            needed.add("flac")
        elif item["audio_format"] == "MP4":
            needed.add("ffmpeg")
    return sorted(tool for tool in needed if shutil.which(tool) is None)


def save_in_flight_copy(src_path: Path, backup_root: Path) -> Path:
    """Copy a file about to be edited in place, so a failed write can be undone."""
    name = hashlib.sha256(str(src_path).encode("utf-8")).hexdigest()[:24] + src_path.suffix
    copy_path = backup_root / "in_flight" / name
    if copy_path.exists():
        # Left by an interrupted run: it may be the only intact original, so never replace it blindly.
        old, cur = copy_path.stat(), src_path.stat()
        if (old.st_size, old.st_mtime_ns) != (cur.st_size, cur.st_mtime_ns):
            raise RuntimeError(f"An interrupted run left the original of {src_path} at {copy_path}; restore or move it first")
        return copy_path
    copy_path.parent.mkdir(parents=True, exist_ok=True)
    partial_path = copy_path.with_name(copy_path.name + ".partial")
    shutil.copy2(src_path, partial_path)
    os.replace(partial_path, copy_path)
    return copy_path


def extract_foreign_apic_by_sha(flac_obj: FLAC) -> dict[str, dict[str, Any]]:
    """Extract raw APIC cover bytes from FLAC foreign aiff/riff ID3 APPLICATION blocks keyed by sha256."""
    out: dict[str, dict[str, Any]] = {}
    for block in flac_obj.metadata_blocks:
        if block.code != 2:
            continue
        data = bytes(block.data)
        if data[:4] in (b"aiff", b"riff") and data[4:8] in (b"ID3 ", b"id3 ") and len(data) > 12:
            try:
                fid3 = ID3(io.BytesIO(data[12:]))
            except Exception:
                continue
            for frame in fid3.values():
                if type(frame).__name__ == "APIC":
                    raw = bytes(frame.data)
                    digest = sha256_bytes(raw)
                    w, h = parse_image_dimensions(raw)
                    out[digest] = {
                        "data": raw,
                        "mime": getattr(frame, "mime", None) or "image/jpeg",
                        "type": int(getattr(frame, "type", 3)),
                        "desc": getattr(frame, "desc", "") or "",
                        "width": w or 0,
                        "height": h or 0,
                    }
    return out


def safe_backup_json_path(backup_root: Path, rel_path: str) -> Path:
    """Return a backup JSON path whose filename is guaranteed <= 220 UTF-8 bytes (under Linux NAME_MAX=255)."""
    rel_p = Path(rel_path)
    cand_name = rel_p.name + ".tags_backup.json"
    if len(cand_name.encode("utf-8")) > 220:
        digest = hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:12]
        prefix_bytes = rel_p.name.encode("utf-8")[:170]
        prefix = prefix_bytes.decode("utf-8", errors="ignore").rstrip(" .")
        cand_name = f"{prefix}__{digest}.tags_backup.json"
    return backup_root / "tags_json" / rel_p.parent / cand_name


def backup_tags_snapshot(path: Path, fmt: str, backup_root: Path, rel_path: str) -> Path:
    """Save a pre-write JSON backup of existing tags so any file edit is auditable/reversible."""
    bpath = safe_backup_json_path(backup_root, rel_path)
    bpath.parent.mkdir(parents=True, exist_ok=True)
    snap: dict[str, Any] = {
        "backed_up_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "path": str(path),
        "rel_path": rel_path,
        "format": fmt,
        "file_size": path.stat().st_size,
        "mtime_ns": path.stat().st_mtime_ns,
        "tags": {},
    }
    if fmt == "FLAC":
        f = FLAC(path)
        snap["audio_md5"] = f"{f.info.md5_signature:032x}"
        snap["tags"] = {k: list(v) for k, v in (f.tags.items() if f.tags else [])}
        snap["picture_count"] = len(f.pictures)
        snap["picture_shas"] = [sha256_bytes(bytes(p.data)) for p in f.pictures]
        snap["app_blocks"] = [
            {"app_id": bytes(b.data)[:4].decode("latin-1", errors="replace"), "size": len(b.data)}
            for b in f.metadata_blocks
            if b.code == 2
        ]
    elif fmt == "DSF":
        d = DSF(path)
        snap["sample_rate"] = d.info.sample_rate
        snap["length"] = d.info.length
        snap["id3_version"] = list(d.tags.version) if d.tags else None
        snap["tags"] = {k: repr(v) for k, v in (d.tags.items() if d.tags else []) if not k.startswith("APIC")}
        snap["apic_shas"] = [sha256_bytes(bytes(f.data)) for f in d.tags.getall("APIC")] if d.tags else []
    elif fmt == "MP4":
        m = MP4(path)
        snap["sample_rate"] = getattr(m.info, "sample_rate", None)
        snap["length"] = getattr(m.info, "length", None)
        snap["tags"] = {k: repr(v) for k, v in (m.tags.items() if m.tags else []) if k != "covr"}
        snap["cover_count"] = len(m.tags.get("covr", [])) if m.tags else 0
    bpath.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
    return bpath


def init_ledger_db(ledger_path: Path) -> sqlite3.Connection:
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS file_executions (
            source_file_id INTEGER PRIMARY KEY,
            source_album_id INTEGER NOT NULL,
            rel_path TEXT NOT NULL,
            abs_path TEXT NOT NULL,
            rollout_phase TEXT NOT NULL,
            audio_format TEXT NOT NULL,
            status TEXT NOT NULL,
            pre_size INTEGER,
            pre_mtime_ns INTEGER,
            post_size INTEGER,
            post_mtime_ns INTEGER,
            pre_audio_md5 TEXT,
            post_audio_md5 TEXT,
            applied_tags INTEGER DEFAULT 0,
            promoted_pictures INTEGER DEFAULT 0,
            stripped_blocks INTEGER DEFAULT 0,
            backup_json_path TEXT,
            pre_strip_backup_path TEXT,
            archive_path TEXT,
            output_path TEXT,
            details_json TEXT,
            error_msg TEXT,
            executed_at TEXT NOT NULL
        )
    """)
    conn.commit()
    return conn


def has_illegal_flac_id3_wrapper(path: Path) -> bool:
    """Return True if a FLAC file has a non-standard prepended ID3v2 header or trailing ID3v1 tag."""
    with open(path, "rb") as fh:
        head = fh.read(4)
        fh.seek(0, 2)
        sz = fh.tell()
        tail = b""
        if sz >= 128:
            fh.seek(-128, 2)
            tail = fh.read(3)
    return head == b"ID3" or head[:3] == b"ID3" or tail == b"TAG"


def apply_flac_file(
    target_path: Path,
    tag_ops: list[dict[str, Any]],
    art_ops: list[dict[str, Any]] | None = None,
    strip_op: dict[str, Any] | None = None,
    *,
    promote_apics: list[dict[str, Any]] | None = None,
    strip_foreign_blocks: bool = False,
    strip_id3_wrapper: bool = False,
    split_multivalue: bool = True,
) -> dict[str, Any]:
    """Apply Vorbis UTF-8 tags (with 3A native multi-value), Picture promotion, and optional 4B foreign block strip."""
    fl = FLAC(target_path)
    pre_md5 = fl.info.md5_signature
    pre_md5_hex = f"{pre_md5:032x}"
    pre_size = target_path.stat().st_size
    pre_native_shas = {sha256_bytes(bytes(p.data)) for p in fl.pictures}

    # Step A: Extract foreign APIC covers BEFORE any stripping!
    effective_art_ops = art_ops if art_ops is not None else (promote_apics or [])
    promoted_pics = 0
    expected_pic_shas = set(pre_native_shas)
    if effective_art_ops:
        existing_shas = set(pre_native_shas)
        foreign_apics = extract_foreign_apic_by_sha(fl)
        for aop in effective_art_ops:
            want_sha = aop["sha256"]
            expected_pic_shas.add(want_sha)
            if want_sha in existing_shas:
                continue
            info = foreign_apics.get(want_sha)
            if not info:
                raise RuntimeError(f"Foreign APIC sha256={want_sha[:12]} not found in {target_path}")
            pic = Picture()
            pic.type = info["type"]
            pic.mime = info["mime"]
            pic.desc = info["desc"]
            pic.width = info["width"]
            pic.height = info["height"]
            pic.data = info["data"]
            fl.add_picture(pic)
            existing_shas.add(want_sha)
            promoted_pics += 1

    # Step B: Canonicalize existing Vorbis keys to uppercase and apply native UTF-8 Vorbis tags
    if fl.tags is None:
        fl.add_tags()
    applied_tags = 0
    updates: dict[str, list[str]] = {}
    delete_keys: set[str] = set()
    expected_tags: dict[str, list[str] | None] = {}
    for op in tag_ops:
        key = op["target_field"].upper()
        val = op.get("final_value")
        if op["action"] == "remove_noise":
            delete_keys.add(key)
            updates.pop(key, None)
            if key in fl.tags:
                applied_tags += 1
            expected_tags[key] = None
        elif val is not None and str(val).strip() != "":
            vals = format_tag_values(op["tag_key"], str(val), "vorbis", split_multivalue=split_multivalue)
            if vals:
                updates[key] = vals
                delete_keys.discard(key)
                expected_tags[key] = vals
                applied_tags += 1

    merged, _ = canonicalize_and_update_flac(fl, updates=updates, delete_keys=delete_keys)
    write_canonical_vorbis(fl, merged)
    fl.save()

    # Step C0: Strip illegal non-standard prepended ID3v2 / trailing ID3v1 wrappers on FLACs (RFC 9639 compliance)
    did_strip_id3_wrapper = False
    if strip_id3_wrapper and has_illegal_flac_id3_wrapper(target_path):
        fl_id3chk = FLAC(target_path)
        if not fl_id3chk.tags or len(fl_id3chk.tags) == 0:
            raise RuntimeError(f"Refusing to strip illegal ID3 wrapper from {target_path}: native Vorbis tags empty!")
        id3_delete(target_path, delete_v1=True, delete_v2=True)
        did_strip_id3_wrapper = True

    # Step C (Item 4B): Strip ONLY approved 'riff'/'aiff' foreign APPLICATION blocks AFTER native promotion!
    stripped_blocks = 0
    if strip_op or strip_foreign_blocks:
        fl_check = FLAC(target_path)
        if not fl_check.tags or len(fl_check.tags) == 0:
            raise RuntimeError(f"Refusing to strip foreign blocks from {target_path}: native Vorbis tags empty!")
        check_pic_shas = {sha256_bytes(bytes(p.data)) for p in fl_check.pictures}
        missing_pics = expected_pic_shas - check_pic_shas
        if missing_pics:
            raise RuntimeError(f"Refusing to strip foreign blocks from {target_path}: missing promoted pictures {missing_pics}")
        if strip_op:
            strip_ids = {aid.encode("latin-1") for aid in json.loads(strip_op["app_ids_json"]) if aid in ("riff", "aiff")}
        else:
            strip_ids = {b"riff", b"aiff"}
        if strip_ids:
            before_cnt = len(fl_check.metadata_blocks)
            fl_check.metadata_blocks = [
                b for b in fl_check.metadata_blocks
                if not (b.code == 2 and bytes(b.data)[:4] in strip_ids)
            ]
            stripped_blocks = before_cnt - len(fl_check.metadata_blocks)
            if stripped_blocks > 0:
                fl_check.save(padding=lambda _info: 4096)

    # Step D: Full post-write verification (mutagen read-back + cover SHA-256 + MD5 match + `flac -t`)
    fl_after = FLAC(target_path)
    if fl_after.info.md5_signature != pre_md5:
        raise RuntimeError(f"FLAC audio MD5 changed on {target_path}!")
    for key, exp_vals in expected_tags.items():
        if exp_vals is None:
            assert key not in (fl_after.tags or {}), f"Failed to remove {key}"
        else:
            got = (fl_after.tags or {}).get(key, [])
            assert got == exp_vals, f"Tag mismatch on {key}: {got!r} != {exp_vals!r}"
    post_pic_shas = {sha256_bytes(bytes(p.data)) for p in fl_after.pictures}
    missing_after = expected_pic_shas - post_pic_shas
    assert not missing_after, f"Pictures missing after write on {target_path}: {missing_after}"
    if strip_op or strip_foreign_blocks:
        rem_foreign = [
            bytes(b.data)[:4] for b in fl_after.metadata_blocks
            if b.code == 2 and bytes(b.data)[:4] in (b"riff", b"aiff")
        ]
        assert not rem_foreign, f"Foreign blocks remained after strip: {rem_foreign}"
    if not verify_flac_stream(target_path):
        raise RuntimeError(f"flac -t failed for {target_path}")

    return {
        "format": "FLAC",
        "pre_audio_md5": pre_md5_hex,
        "post_audio_md5": f"{fl_after.info.md5_signature:032x}",
        "applied_tags": applied_tags,
        "promoted_pictures": promoted_pics,
        "stripped_foreign_blocks": stripped_blocks,
        "stripped_id3_wrapper": did_strip_id3_wrapper,
        "bytes_delta": target_path.stat().st_size - pre_size,
        "audio_md5_verified": True,
        "flac_t_verified": True,
    }


def apply_alac_to_flac_file(
    src_m4a_path: Path,
    tag_ops: list[dict[str, Any]],
    *,
    archive_path: Path | None = None,
    split_multivalue: bool = True,
) -> dict[str, Any]:
    """Losslessly rewrap ALAC .m4a -> .flac with bit-exact PCM MD5 verification, atomic replace, and .m4a archival."""
    dst_flac_path = src_m4a_path.with_suffix(".flac")
    if dst_flac_path.exists():
        raise RuntimeError(f"Destination FLAC already exists (refusing to overwrite): {dst_flac_path}")
    if archive_path is not None and archive_path.exists():
        raise RuntimeError(f"Archive path already exists (refusing to overwrite): {archive_path}")

    src_pcm_md5 = decoded_pcm_md5(src_m4a_path)

    # Read existing MP4 tags & embedded cover art before rewrapping
    m4 = MP4(src_m4a_path)
    existing_covrs = list(m4.tags.get("covr", [])) if m4.tags else []
    expected_covr_shas = {sha256_bytes(bytes(c)) for c in existing_covrs}
    existing_vorbis: dict[str, list[str]] = {}
    if m4.tags:
        mp4_to_vorbis = {
            "\xa9nam": "TITLE", "\xa9ART": "ARTIST", "aART": "ALBUMARTIST", "\xa9alb": "ALBUM",
            "\xa9wrt": "COMPOSER", "\xa9day": "DATE", "\xa9gen": "GENRE", "\xa9cmt": "COMMENT",
            "\xa9grp": "GROUPING", "cprt": "COPYRIGHT",
        }
        for ak, vk in mp4_to_vorbis.items():
            if ak in m4.tags and m4.tags[ak]:
                existing_vorbis[vk] = [str(x).strip() for x in m4.tags[ak] if str(x).strip()]
        if "trkn" in m4.tags and m4.tags["trkn"]:
            tn, tt = m4.tags["trkn"][0]
            if tn:
                existing_vorbis["TRACKNUMBER"] = [str(tn)]
            if tt:
                existing_vorbis["TRACKTOTAL"] = [str(tt)]
        if "disk" in m4.tags and m4.tags["disk"]:
            dn, dt_ = m4.tags["disk"][0]
            if dn:
                existing_vorbis["DISCNUMBER"] = [str(dn)]
            if dt_:
                existing_vorbis["DISCTOTAL"] = [str(dt_)]

    tmp_name = f".__rewrap_{hashlib.sha256(str(src_m4a_path).encode('utf-8')).hexdigest()[:12]}.flac"
    tmp_flac_path = dst_flac_path.with_name(tmp_name)
    try:
        subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", str(src_m4a_path), "-map", "0:a:0", "-c:a", "flac", "-compression_level", "5", str(tmp_flac_path)],
            check=True,
        )

        # Bit-exact decoded PCM MD5 verification!
        dst_pcm_md5 = decoded_pcm_md5(tmp_flac_path)
        if dst_pcm_md5 != src_pcm_md5:
            raise RuntimeError(f"PCM MD5 MISMATCH during ALAC->FLAC rewrap: {src_pcm_md5} != {dst_pcm_md5}")

        # Populate native Vorbis tags + embedded cover art + staged enrichments
        fl = FLAC(tmp_flac_path)
        if fl.tags is None:
            fl.add_tags()
        for vk, vals in existing_vorbis.items():
            fl.tags[vk] = vals
        for cov in existing_covrs:
            raw = bytes(cov)
            pic = Picture()
            pic.type = 3
            pic.mime = "image/png" if getattr(cov, "imageformat", None) == MP4Cover.FORMAT_PNG else "image/jpeg"
            w, h = parse_image_dimensions(raw)
            pic.width = w or 0
            pic.height = h or 0
            pic.data = raw
            fl.add_picture(pic)

        applied_tags = 0
        expected_tags: dict[str, list[str] | None] = {}
        for op in tag_ops:
            key = op["target_field"].upper()
            val = op["final_value"]
            if op["action"] == "remove_noise":
                if key in fl.tags:
                    del fl.tags[key]
                    applied_tags += 1
                expected_tags[key] = None
            elif val is not None and str(val).strip() != "":
                vals = format_tag_values(op["tag_key"], str(val), "vorbis", split_multivalue=split_multivalue)
                if vals:
                    fl.tags[key] = vals
                    expected_tags[key] = vals
                    applied_tags += 1
        fl.save()
        if not verify_flac_stream(tmp_flac_path):
            raise RuntimeError(f"flac -t failed for {tmp_flac_path}")

        # Verify full read-back BEFORE committing final filename or moving source .m4a
        fl_after = FLAC(tmp_flac_path)
        for key, exp_vals in expected_tags.items():
            if exp_vals is None:
                assert key not in (fl_after.tags or {})
            else:
                assert (fl_after.tags or {}).get(key) == exp_vals
        post_covr_shas = {sha256_bytes(bytes(p.data)) for p in fl_after.pictures}
        assert expected_covr_shas.issubset(post_covr_shas), "Cover art mismatch after ALAC->FLAC rewrap"

        os.replace(tmp_flac_path, dst_flac_path)
    except Exception:
        tmp_flac_path.unlink(missing_ok=True)
        raise

    archived_to = None
    if archive_path is not None:
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src_m4a_path), str(archive_path))
        archived_to = str(archive_path)

    return {
        "format": "ALAC->FLAC",
        "output_flac": str(dst_flac_path),
        "archived_m4a": archived_to,
        "pre_audio_md5": src_pcm_md5,
        "post_audio_md5": dst_pcm_md5,
        "pcm_md5": dst_pcm_md5,
        "pcm_md5_bit_exact": True,
        "applied_tags": applied_tags,
        "copied_covers": len(existing_covrs),
        "flac_t_verified": True,
    }


def apply_dsf_id3v24_file(
    target_path: Path,
    tag_ops: list[dict[str, Any]],
    *,
    split_multivalue: bool = True,
) -> dict[str, Any]:
    """Write Vorbis-aligned tags into DSF standardized on ID3v2.4 UTF-8 (encoding=3), leaving DSD audio untouched."""
    pre_fp = dsf_audio_fingerprint(target_path)
    d = DSF(target_path)
    pre_sr = d.info.sample_rate
    pre_len = d.info.length
    pre_ver = tuple(d.tags.version) if d.tags else None
    pre_apic_shas = sorted(sha256_bytes(bytes(f.data)) for f in d.tags.getall("APIC")) if d.tags else []

    if d.tags is None:
        d.add_tags()
    else:
        d.tags.update_to_v24()
        for frame in d.tags.values():
            if hasattr(frame, "encoding"):
                frame.encoding = Encoding.UTF8

    # Combine MOVEMENTNUMBER + MOVEMENTTOTAL into a single MVIN frame ("1/3")
    mvt_num = next((str(op["final_value"]).strip() for op in tag_ops if op["tag_key"] == "MOVEMENTNUMBER" and op["action"] != "remove_noise" and op["final_value"]), None)
    mvt_tot = next((str(op["final_value"]).strip() for op in tag_ops if op["tag_key"] == "MOVEMENTTOTAL" and op["action"] != "remove_noise" and op["final_value"]), None)

    applied_tags = 0
    expected_checks: list[tuple[str, str, list[str] | None]] = []

    for op in tag_ops:
        tf = op["target_field"]
        val = op["final_value"]
        if op["tag_key"] in ("MOVEMENTNUMBER", "MOVEMENTTOTAL"):
            continue
        if op["action"] == "remove_noise":
            if tf.startswith("TXXX:"):
                desc = tf.split(":", 1)[1]
                d.tags.delall(f"TXXX:{desc}")
                expected_checks.append(("TXXX", desc, None))
            else:
                d.tags.delall(tf)
                expected_checks.append(("FRAME", tf, None))
            applied_tags += 1
            continue
        if val is None or str(val).strip() == "":
            continue

        vals = format_tag_values(op["tag_key"], str(val), "id3v24", split_multivalue=split_multivalue)
        if not vals:
            continue
        s_val = vals[0]

        if tf.startswith("TXXX:"):
            desc = tf.split(":", 1)[1]
            d.tags.delall(f"TXXX:{desc}")
            d.tags.add(TXXX(encoding=Encoding.UTF8, desc=desc, text=vals))
            expected_checks.append(("TXXX", desc, vals))
        elif tf.startswith("UFID:"):
            owner = tf.split(":", 1)[1]
            d.tags.delall(f"UFID:{owner}")
            d.tags.add(UFID(owner=owner, data=s_val.encode("ascii", errors="ignore")))
            expected_checks.append(("UFID", owner, [s_val]))
        elif tf.startswith("WXXX:"):
            desc = tf.split(":", 1)[1]
            d.tags.delall(f"WXXX:{desc}")
            d.tags.add(WXXX(encoding=Encoding.UTF8, desc=desc, url=s_val))
            expected_checks.append(("WXXX", desc, [s_val]))
        elif tf == "TMCL":
            d.tags.delall("TMCL")
            d.tags.add(TMCL(encoding=Encoding.UTF8, people=[("musician", s_val)]))
            expected_checks.append(("TMCL", "TMCL", [s_val]))
        elif tf in ID3_TEXT_FRAME_CLASSES:
            cls = ID3_TEXT_FRAME_CLASSES[tf]
            d.tags.delall(tf)
            d.tags.add(cls(encoding=Encoding.UTF8, text=vals))
            expected_checks.append(("TEXT", tf, vals))
        else:
            d.tags.delall(f"TXXX:{tf}")
            d.tags.add(TXXX(encoding=Encoding.UTF8, desc=tf, text=vals))
            expected_checks.append(("TXXX", tf, vals))
        applied_tags += 1

    if mvt_num:
        mvin_str = f"{mvt_num}/{mvt_tot}" if mvt_tot else mvt_num
        d.tags.delall("MVIN")
        d.tags.add(MVIN(encoding=Encoding.UTF8, text=[mvin_str]))
        expected_checks.append(("TEXT", "MVIN", [mvin_str]))
        applied_tags += 1

    d.save(v2_version=4)

    # Post-write read-back, APIC preservation, and bit-exact DSD stream invariant check
    post_fp = dsf_audio_fingerprint(target_path)
    if pre_fp["meta_offset"] != 0:
        assert post_fp["meta_offset"] == pre_fp["meta_offset"], (
            f"DSF meta_offset changed on {target_path}: {pre_fp['meta_offset']} != {post_fp['meta_offset']}"
        )
    else:
        assert post_fp["meta_offset"] == pre_fp["file_size"], (
            f"DSF meta_offset mismatch after adding ID3 on {target_path}: "
            f"expected {pre_fp['file_size']}, got {post_fp['meta_offset']}"
        )
    assert post_fp["audio_bytes"] == pre_fp["audio_bytes"], (
        f"DSF audio_bytes changed on {target_path}: {pre_fp['audio_bytes']} != {post_fp['audio_bytes']}"
    )
    assert post_fp["audio_sha256"] == pre_fp["audio_sha256"], (
        f"DSF DSD payload SHA-256 changed on {target_path}!"
    )

    d_after = DSF(target_path)
    assert d_after.tags is not None and d_after.tags.version[:2] == (2, 4), f"Expected ID3v2.4, got {getattr(d_after.tags, 'version', None)}"
    assert d_after.info.sample_rate == pre_sr and abs(d_after.info.length - pre_len) < 0.01, "DSF audio info changed!"
    post_apic_shas = sorted(sha256_bytes(bytes(f.data)) for f in d_after.tags.getall("APIC"))
    assert post_apic_shas == pre_apic_shas, f"DSF APIC covers changed on {target_path}!"

    for kind, key, exp_vals in expected_checks:
        if kind == "TXXX":
            frames = d_after.tags.getall(f"TXXX:{key}")
            if exp_vals is None:
                assert not frames, f"Failed to remove TXXX:{key}"
            else:
                got = [str(x) for x in frames[0].text] if frames else []
                assert got == exp_vals, f"DSF TXXX:{key} mismatch: {got!r} != {exp_vals!r}"
        elif kind == "FRAME":
            assert not d_after.tags.getall(key), f"Failed to remove {key}"
        elif kind == "TEXT":
            frames = d_after.tags.getall(key)
            got = [str(x) for x in frames[0].text] if frames else []
            assert got == exp_vals, f"DSF {key} mismatch: {got!r} != {exp_vals!r}"
        elif kind == "UFID":
            frames = d_after.tags.getall(f"UFID:{key}")
            got = [frames[0].data.decode("ascii", errors="ignore")] if frames else []
            assert got == exp_vals, f"DSF UFID:{key} mismatch: {got!r} != {exp_vals!r}"
        elif kind == "WXXX":
            frames = d_after.tags.getall(f"WXXX:{key}")
            got = [frames[0].url] if frames else []
            assert got == exp_vals, f"DSF WXXX:{key} mismatch: {got!r} != {exp_vals!r}"
        elif kind == "TMCL":
            frames = d_after.tags.getall(key)
            got = [person for _, person in frames[0].people] if frames else []
            assert got == exp_vals, f"DSF {key} mismatch: {got!r} != {exp_vals!r}"

    return {
        "format": "DSF",
        "id3_version_before": list(pre_ver) if pre_ver else None,
        "id3_version_after": list(d_after.tags.version),
        "pre_audio_md5": pre_fp["audio_sha256"],
        "post_audio_md5": post_fp["audio_sha256"],
        "applied_tags": applied_tags,
        "apic_preserved": len(post_apic_shas),
        "dsd_audio_intact": True,
    }


def apply_mp4_aac_file(target_path: Path, tag_ops: list[dict[str, Any]]) -> dict[str, Any]:
    """Write standard MP4 atoms + UTF-8 freeform iTunes atoms onto lossy AAC .m4a without re-encoding."""
    pre_pcm_md5 = decoded_pcm_md5(target_path)
    m = MP4(target_path)
    pre_sr = getattr(m.info, "sample_rate", None)
    pre_len = getattr(m.info, "length", None)
    pre_covrs = [sha256_bytes(bytes(c)) for c in m.tags.get("covr", [])] if m.tags else []

    if m.tags is None:
        m.add_tags()
    applied_tags = 0
    has_mvt = False
    expected_atoms: dict[str, Any] = {}
    for op in tag_ops:
        atom = op["target_field"]
        val = op["final_value"]
        if op["action"] == "remove_noise":
            if atom in m.tags:
                del m.tags[atom]
                applied_tags += 1
            expected_atoms[atom] = None
            continue
        if val is None or str(val).strip() == "":
            continue
        s_val = format_tag_values(op["tag_key"], str(val), "mp4", split_multivalue=False)[0]
        if atom.startswith("----:"):
            m.tags[atom] = [MP4FreeForm(s_val.encode("utf-8"), dataformat=AtomDataType.UTF8)]
            expected_atoms[atom] = ("freeform", s_val)
        elif atom in ("©mvi", "©mvc"):
            iv = int(re.match(r"(\d+)", s_val).group(1))
            m.tags[atom] = [iv]
            expected_atoms[atom] = ("int", iv)
            has_mvt = True
        elif atom == "trkn":
            cur = (m.tags.get("trkn") or [(0, 0)])[0]
            nv = (int(re.match(r"(\d+)", s_val).group(1)), cur[1])
            m.tags["trkn"] = [nv]
            expected_atoms[atom] = ("tuple", nv)
        elif atom == "disk":
            cur = (m.tags.get("disk") or [(0, 0)])[0]
            nv = (int(re.match(r"(\d+)", s_val).group(1)), cur[1])
            m.tags["disk"] = [nv]
            expected_atoms[atom] = ("tuple", nv)
        else:
            m.tags[atom] = [s_val]
            expected_atoms[atom] = ("str", s_val)
            if atom in ("©wrk", "©mvn"):
                has_mvt = True
        applied_tags += 1
    if has_mvt:
        m.tags["shwm"] = [1]
    m.save()

    post_pcm_md5 = decoded_pcm_md5(target_path)
    assert post_pcm_md5 == pre_pcm_md5, (
        f"MP4 decoded PCM MD5 changed on {target_path}: {pre_pcm_md5} != {post_pcm_md5}"
    )

    m_after = MP4(target_path)
    assert m_after.tags is not None
    assert getattr(m_after.info, "sample_rate", None) == pre_sr
    assert pre_len is None or abs(m_after.info.length - pre_len) < 0.05
    post_covrs = [sha256_bytes(bytes(c)) for c in m_after.tags.get("covr", [])]
    assert post_covrs == pre_covrs, "MP4 cover art changed!"
    for atom, exp in expected_atoms.items():
        if exp is None:
            assert atom not in m_after.tags, f"Failed to remove MP4 atom {atom}"
        else:
            kind, want = exp
            got = m_after.tags.get(atom)
            assert got, f"Missing MP4 atom {atom}"
            if kind == "freeform":
                assert bytes(got[0]).decode("utf-8") == want
            else:
                assert got[0] == want

    return {
        "format": "MP4_AAC",
        "pre_audio_md5": pre_pcm_md5,
        "post_audio_md5": post_pcm_md5,
        "applied_tags": applied_tags,
        "mp4_verified": True,
    }


def load_approved_work_plan(
    p: sqlite3.Connection,
    *,
    phase: str = "all",
    album_ids: list[int] | None = None,
    approved_only: bool = True,
) -> list[dict[str, Any]]:
    """Load ordered per-file work plan from `proposed_enrichment.db`."""
    where = []
    params: list[Any] = []
    if approved_only:
        where.append("review_decision = 'approved'")
    if phase != "all":
        where.append("rollout_phase = ?")
        params.append(phase)
    if album_ids:
        where.append(f"source_album_id IN ({','.join('?' for _ in album_ids)})")
        params.extend(album_ids)
    where_sql = ("WHERE " + " AND ".join(where)) if where else ""

    rows = p.execute(
        f"""
        SELECT source_file_id, source_album_id, rel_path, abs_path, file_size, mtime_ns,
               audio_format, rollout_phase, target_container, target_field,
               tag_key, action, current_value,
               COALESCE(reviewer_override, proposed_value) AS final_value
        FROM proposed_file_tags
        {where_sql}
        ORDER BY
            CASE rollout_phase
                WHEN 'phase1_flac' THEN 1
                WHEN 'phase2_alac_to_flac' THEN 2
                WHEN 'phase2_dsf_id3v24' THEN 3
                WHEN 'phase2_m4a_aac' THEN 4
                ELSE 9
            END,
            source_album_id, rel_path, id
        """,
        params,
    ).fetchall()

    by_fid: dict[int, dict[str, Any]] = {}
    order: list[int] = []
    for r in rows:
        fid = r["source_file_id"]
        if fid not in by_fid:
            order.append(fid)
            by_fid[fid] = {
                "source_file_id": fid,
                "source_album_id": r["source_album_id"],
                "rel_path": r["rel_path"],
                "abs_path": r["abs_path"],
                "file_size": r["file_size"],
                "mtime_ns": r["mtime_ns"],
                "audio_format": r["audio_format"],
                "rollout_phase": r["rollout_phase"],
                "target_container": r["target_container"],
                "tag_ops": [],
                "art_ops": [],
                "strip_op": None,
                "alac_op": None,
            }
        by_fid[fid]["tag_ops"].append({
            "tag_key": r["tag_key"],
            "target_field": r["target_field"],
            "target_container": r["target_container"],
            "action": r["action"],
            "current_value": r["current_value"],
            "final_value": r["final_value"],
        })

    if not order:
        return []

    dec_clause = "AND review_decision = 'approved'" if approved_only else ""
    # Fetch structural ops in batches to avoid SQLite parameter limits
    for i in range(0, len(order), 500):
        chunk = order[i : i + 500]
        ph = ",".join("?" for _ in chunk)
        for r in p.execute(f"SELECT * FROM proposed_artwork_promotions WHERE source_file_id IN ({ph}) {dec_clause}", chunk):
            by_fid[r["source_file_id"]]["art_ops"].append(dict(r))
        for r in p.execute(f"SELECT * FROM proposed_foreign_block_strips WHERE source_file_id IN ({ph}) {dec_clause}", chunk):
            by_fid[r["source_file_id"]]["strip_op"] = dict(r)
        for r in p.execute(f"SELECT * FROM proposed_alac_to_flac_conversions WHERE source_file_id IN ({ph}) {dec_clause}", chunk):
            by_fid[r["source_file_id"]]["alac_op"] = dict(r)

    return [by_fid[fid] for fid in order]


def run_dry_run_preflight(
    prop_db: Path,
    *,
    phase: str = "all",
    album_ids: list[int] | None = None,
    split_multivalue: bool = True,
) -> dict[str, Any]:
    """Zero-write full preflight validation across every targeted approved file."""
    t0 = time.monotonic()
    p = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    p.row_factory = sqlite3.Row
    plan = load_approved_work_plan(p, phase=phase, album_ids=album_ids, approved_only=True)
    p.close()

    errors: list[dict[str, Any]] = [
        {"error": f"Required tool not installed: {tool}"} for tool in missing_audio_tools(plan)
    ]
    phase_counts: dict[str, dict[str, int]] = defaultdict(lambda: {
        "files": 0, "albums": 0, "tags": 0, "multivalue_splits": 0, "art_promos": 0, "foreign_strips": 0, "alac_rewraps": 0
    })
    phase_albums: dict[str, set[int]] = defaultdict(set)

    for item in plan:
        ph = item["rollout_phase"]
        pc = phase_counts[ph]
        pc["files"] += 1
        phase_albums[ph].add(item["source_album_id"])
        pc["tags"] += len(item["tag_ops"])
        pc["art_promos"] += len(item["art_ops"])
        if item["strip_op"]:
            pc["foreign_strips"] += 1
        if item["alac_op"]:
            pc["alac_rewraps"] += 1

        src = Path(item["abs_path"])
        if not src.exists():
            errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": "Source file missing"})
            continue

        st = src.stat()
        if st.st_size != item["file_size"] or st.st_mtime_ns != item["mtime_ns"]:
            errors.append({
                "file_id": item["source_file_id"],
                "rel_path": item["rel_path"],
                "error": f"Concurrency drift: disk=({st.st_size}, {st.st_mtime_ns}) != db=({item['file_size']}, {item['mtime_ns']})",
            })
            continue

        container = "vorbis" if item["audio_format"] == "FLAC" or item["alac_op"] else ("id3v24" if item["audio_format"] == "DSF" else "mp4")
        non_empty_writes = 0
        for op in item["tag_ops"]:
            if op["action"] == "remove_noise":
                continue
            val = op["final_value"]
            if val is None or str(val).strip() == "":
                errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": f"Empty value for {op['tag_key']}"})
                continue
            try:
                vals = format_tag_values(op["tag_key"], str(val), container, split_multivalue=split_multivalue)
                if len(vals) > 1:
                    pc["multivalue_splits"] += 1
                if vals:
                    non_empty_writes += 1
            except Exception as exc:
                errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": f"UTF-8 error on {op['tag_key']}: {exc}"})

        if item["alac_op"]:
            dst_flac = src.with_suffix(".flac")
            if dst_flac.exists():
                errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": f"ALAC->FLAC collision: {dst_flac} already exists"})

        if item["audio_format"] == "FLAC" and (item["art_ops"] or item["strip_op"]):
            fl = FLAC(src)
            if item["art_ops"]:
                existing_shas = {sha256_bytes(bytes(pic.data)) for pic in fl.pictures}
                foreign_apics = extract_foreign_apic_by_sha(fl)
                for aop in item["art_ops"]:
                    if aop["sha256"] not in existing_shas and aop["sha256"] not in foreign_apics:
                        errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": f"Missing foreign APIC {aop['sha256'][:12]}"})
            if item["strip_op"]:
                existing_native_cnt = len(fl.tags) if fl.tags else 0
                if existing_native_cnt + non_empty_writes == 0:
                    errors.append({"file_id": item["source_file_id"], "rel_path": item["rel_path"], "error": "Foreign strip hazard: 0 native tags after write"})

    for ph, albs in phase_albums.items():
        phase_counts[ph]["albums"] = len(albs)

    return {
        "mode": "dry_run",
        "phase": phase,
        "album_filter": album_ids,
        "split_multivalue_3a": split_multivalue,
        "total_files": len(plan),
        "total_albums": len({x["source_album_id"] for x in plan}),
        "total_errors": len(errors),
        "phases": dict(phase_counts),
        "errors": errors[:50],
        "duration_sec": round(time.monotonic() - t0, 2),
    }


def run_sandbox_pilot(
    prop_db: Path,
    sandbox_dir: Path,
    album_ids: list[int],
    max_files_per_album: int = 3,
    split_multivalue: bool = True,
) -> dict[str, Any]:
    """Copy representative tracks strictly read-only into `sandbox_dir` and execute + verify all enrichment paths."""
    t0 = time.monotonic()
    p = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    p.row_factory = sqlite3.Row

    meta = dict(p.execute("SELECT * FROM source_db_metadata WHERE id = 1").fetchone())
    music_root = Path(meta["music_root_dir"]).resolve()
    sandbox_root = sandbox_dir.expanduser().resolve()

    if sandbox_root == music_root or sandbox_root.is_relative_to(music_root) or music_root.is_relative_to(sandbox_root):
        raise SystemExit(f"SAFETY ABORT: sandbox_dir {sandbox_root} overlaps music_root {music_root}!")

    if sandbox_root.exists():
        shutil.rmtree(sandbox_root)
    files_root = sandbox_root / "files"
    backup_root = sandbox_root / "backups"
    archive_root = sandbox_root / "archived_alac_m4a"
    files_root.mkdir(parents=True, exist_ok=True)
    backup_root.mkdir(parents=True, exist_ok=True)
    archive_root.mkdir(parents=True, exist_ok=True)

    full_plan = load_approved_work_plan(p, phase="all", album_ids=album_ids, approved_only=True)
    by_alb: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for item in full_plan:
        by_alb[item["source_album_id"]].append(item)

    report: dict[str, Any] = {
        "mode": "sandbox_pilot",
        "split_multivalue_3a": split_multivalue,
        "music_root_read_only": str(music_root),
        "sandbox_root": str(sandbox_root),
        "executed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "albums": [],
        "totals": {"files_tested": 0, "files_passed": 0, "files_failed": 0},
    }

    for aid in album_ids:
        alb = dict(p.execute("SELECT * FROM proposed_albums WHERE source_album_id = ?", (aid,)).fetchone())
        items = by_alb.get(aid, [])[:max_files_per_album]
        alb_rep = {
            "source_album_id": aid,
            "dir_path": alb["dir_path"],
            "rollout_phase": alb["rollout_phase"],
            "tag_origin": alb["tag_origin"],
            "files": [],
        }

        for item in items:
            src_path = Path(item["abs_path"]).resolve()
            st = src_path.stat()
            if st.st_size != item["file_size"] or st.st_mtime_ns != item["mtime_ns"]:
                raise RuntimeError(f"Concurrency guard failed on {src_path}")

            dst_path = (files_root / item["rel_path"]).resolve()
            assert dst_path.is_relative_to(files_root) and not dst_path.is_relative_to(music_root)
            dst_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src_path, dst_path)

            report["totals"]["files_tested"] += 1
            try:
                backup_tags_snapshot(dst_path, item["audio_format"], backup_root, item["rel_path"])
                if item["alac_op"]:
                    arch_dst = archive_root / item["rel_path"]
                    res = apply_alac_to_flac_file(
                        dst_path, item["tag_ops"], archive_path=arch_dst, split_multivalue=split_multivalue
                    )
                elif item["audio_format"] == "FLAC":
                    res = apply_flac_file(
                        dst_path,
                        item["tag_ops"],
                        item["art_ops"],
                        item["strip_op"],
                        strip_id3_wrapper=has_illegal_flac_id3_wrapper(src_path),
                        split_multivalue=split_multivalue,
                    )
                elif item["audio_format"] == "DSF":
                    res = apply_dsf_id3v24_file(
                        dst_path, item["tag_ops"], split_multivalue=split_multivalue
                    )
                elif item["audio_format"] == "MP4":
                    res = apply_mp4_aac_file(dst_path, item["tag_ops"])
                else:
                    raise RuntimeError(f"Unsupported format {item['audio_format']}")
                res["rel_path"] = item["rel_path"]
                res["status"] = "PASSED"
                alb_rep["files"].append(res)
                report["totals"]["files_passed"] += 1
            except Exception as exc:
                alb_rep["files"].append({"rel_path": item["rel_path"], "status": "FAILED", "error": f"{type(exc).__name__}: {exc}"})
                report["totals"]["files_failed"] += 1

        report["albums"].append(alb_rep)

    p.close()
    report["duration_sec"] = round(time.monotonic() - t0, 2)
    rep_path = sandbox_root / "pilot_verification_report.json"
    rep_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def run_live_apply(
    prop_db: Path,
    *,
    phase: str,
    album_ids: list[int] | None,
    backup_dir: Path,
    archive_dir: Path,
    ledger_db: Path,
    max_errors: int = 1,
    split_multivalue: bool = True,
    allow_roon_running: bool = False,
) -> dict[str, Any]:
    """Execute verified, resumable live writes against `$HOME/Music` for approved rows only."""
    t0 = time.monotonic()

    if not allow_roon_running:
        inactive, rstat = check_roonserver_inactive()
        if not inactive:
            raise SystemExit(
                f"SAFETY ABORT: roonserver is currently '{rstat}'. "
                f"Stop it before live writes: {roon_stop_hint()}."
            )

    p = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    p.row_factory = sqlite3.Row
    meta = dict(p.execute("SELECT * FROM source_db_metadata WHERE id = 1").fetchone())
    music_root = Path(meta["music_root_dir"]).resolve()

    backup_root = backup_dir.expanduser().resolve()
    archive_root = archive_dir.expanduser().resolve()
    for d in (backup_root, archive_root):
        if d == music_root or d.is_relative_to(music_root) or music_root.is_relative_to(d):
            p.close()
            raise SystemExit(f"SAFETY ABORT: backup/archive path {d} overlaps music_root {music_root}!")
    backup_root.mkdir(parents=True, exist_ok=True)
    archive_root.mkdir(parents=True, exist_ok=True)

    plan = load_approved_work_plan(p, phase=phase, album_ids=album_ids, approved_only=True)
    p.close()

    missing_tools = missing_audio_tools(plan)
    if missing_tools:
        raise SystemExit(f"SAFETY ABORT: required tools not installed: {', '.join(missing_tools)}. Nothing was written.")

    ledger = init_ledger_db(ledger_db)
    already_passed = {
        r[0] for r in ledger.execute("SELECT source_file_id FROM file_executions WHERE status = 'PASSED'")
    }

    summary = {
        "mode": "apply_live",
        "phase": phase,
        "album_filter": album_ids,
        "split_multivalue_3a": split_multivalue,
        "total_planned": len(plan),
        "skipped_already_passed": 0,
        "passed": 0,
        "failed": 0,
        "applied_tags": 0,
        "promoted_pictures": 0,
        "stripped_blocks": 0,
        "alac_rewraps": 0,
        "aborted_early": False,
        "errors": [],
    }

    for idx, item in enumerate(plan, start=1):
        fid = item["source_file_id"]
        if fid in already_passed:
            summary["skipped_already_passed"] += 1
            continue

        src_path = Path(item["abs_path"]).resolve()
        if not src_path.is_relative_to(music_root):
            raise RuntimeError(f"Path outside music_root: {src_path}")

        pre_size = None
        pre_mtime_ns = None
        bjson_path: Path | None = None
        pre_strip_path: Path | None = None
        arch_path: Path | None = None
        in_flight_path: Path | None = None

        try:
            st = src_path.stat()
            pre_size, pre_mtime_ns = st.st_size, st.st_mtime_ns
            if pre_size != item["file_size"] or pre_mtime_ns != item["mtime_ns"]:
                raise RuntimeError(
                    f"Concurrency guard failed on {src_path}: disk=({pre_size},{pre_mtime_ns}) != db=({item['file_size']},{item['mtime_ns']})"
                )

            bjson_path = backup_tags_snapshot(src_path, item["audio_format"], backup_root, item["rel_path"])

            if item["strip_op"] or (item["audio_format"] == "FLAC" and has_illegal_flac_id3_wrapper(src_path)):
                pre_strip_path = backup_root / "pre_strip_flacs" / item["rel_path"]
                if not pre_strip_path.exists():
                    pre_strip_path.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_path, pre_strip_path)

            # ALAC conversion writes a new file, so only in-place edits need a copy
            if not item["alac_op"]:
                in_flight_path = save_in_flight_copy(src_path, backup_root)

            if item["alac_op"]:
                arch_path = archive_root / item["rel_path"]
                res = apply_alac_to_flac_file(
                    src_path, item["tag_ops"], archive_path=arch_path, split_multivalue=split_multivalue
                )
                out_path = Path(res["output_flac"])
                post_st = out_path.stat()
                summary["alac_rewraps"] += 1
            elif item["audio_format"] == "FLAC":
                res = apply_flac_file(
                    src_path,
                    item["tag_ops"],
                    item["art_ops"],
                    item["strip_op"],
                    strip_id3_wrapper=has_illegal_flac_id3_wrapper(src_path),
                    split_multivalue=split_multivalue,
                )
                out_path = src_path
                post_st = src_path.stat()
            elif item["audio_format"] == "DSF":
                res = apply_dsf_id3v24_file(
                    src_path, item["tag_ops"], split_multivalue=split_multivalue
                )
                out_path = src_path
                post_st = src_path.stat()
            elif item["audio_format"] == "MP4":
                res = apply_mp4_aac_file(src_path, item["tag_ops"])
                out_path = src_path
                post_st = src_path.stat()
            else:
                raise RuntimeError(f"Unsupported format {item['audio_format']}")

            ledger.execute(
                """
                INSERT OR REPLACE INTO file_executions (
                    source_file_id, source_album_id, rel_path, abs_path, rollout_phase, audio_format,
                    status, pre_size, pre_mtime_ns, post_size, post_mtime_ns,
                    pre_audio_md5, post_audio_md5, applied_tags, promoted_pictures, stripped_blocks,
                    backup_json_path, pre_strip_backup_path, archive_path, output_path,
                    details_json, error_msg, executed_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'PASSED', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    fid, item["source_album_id"], item["rel_path"], str(src_path), item["rollout_phase"], item["audio_format"],
                    pre_size, pre_mtime_ns, post_st.st_size, post_st.st_mtime_ns,
                    res.get("pre_audio_md5"), res.get("post_audio_md5"),
                    res.get("applied_tags", 0), res.get("promoted_pictures", 0), res.get("stripped_foreign_blocks", 0),
                    str(bjson_path), str(pre_strip_path) if pre_strip_path else None,
                    str(arch_path) if arch_path else None, str(out_path),
                    json.dumps(res, ensure_ascii=False),
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                ),
            )
            ledger.commit()
            if in_flight_path:
                in_flight_path.unlink()
                in_flight_path = None

            summary["passed"] += 1
            summary["applied_tags"] += res.get("applied_tags", 0)
            summary["promoted_pictures"] += res.get("promoted_pictures", 0)
            summary["stripped_blocks"] += res.get("stripped_foreign_blocks", 0)

            if summary["passed"] % 100 == 0 or len(plan) <= 50:
                print(
                    f"[{idx}/{len(plan)}] PASS #{item['source_album_id']} {item['rel_path']} "
                    f"(tags={res.get('applied_tags',0)}, pics={res.get('promoted_pictures',0)}, strips={res.get('stripped_foreign_blocks',0)})",
                    flush=True,
                )

        except BaseException as exc:
            err_str = f"{type(exc).__name__}: {exc}"
            restore_failed = False
            if in_flight_path:
                try:
                    shutil.copy2(in_flight_path, src_path)
                    in_flight_path.unlink()
                    err_str += " (original file restored)"
                except OSError as restore_exc:
                    restore_failed = True
                    err_str += f" (RESTORE FAILED: {restore_exc}; original kept at {in_flight_path})"
            if not isinstance(exc, Exception):
                print(f"Interrupted at {item['rel_path']}: {err_str}", file=sys.stderr, flush=True)
                raise
            ledger.execute(
                """
                INSERT OR REPLACE INTO file_executions (
                    source_file_id, source_album_id, rel_path, abs_path, rollout_phase, audio_format,
                    status, pre_size, pre_mtime_ns, backup_json_path, pre_strip_backup_path,
                    error_msg, executed_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'FAILED', ?, ?, ?, ?, ?, ?)
                """,
                (
                    fid, item["source_album_id"], item["rel_path"], str(src_path), item["rollout_phase"], item["audio_format"],
                    pre_size, pre_mtime_ns, str(bjson_path) if bjson_path else None,
                    str(pre_strip_path) if pre_strip_path else None, err_str,
                    dt.datetime.now(dt.timezone.utc).isoformat(),
                ),
            )
            ledger.commit()
            summary["failed"] += 1
            summary["errors"].append({"source_file_id": fid, "rel_path": item["rel_path"], "error": err_str})
            print(f"[{idx}/{len(plan)}] FAIL #{item['source_album_id']} {item['rel_path']} -> {err_str}", file=sys.stderr, flush=True)
            if restore_failed or summary["failed"] >= max_errors:
                summary["aborted_early"] = True
                break

    ledger.close()
    summary["duration_sec"] = round(time.monotonic() - t0, 2)
    return summary


def run_rollback(
    ledger_db: Path,
    *,
    album_ids: list[int] | None = None,
    mirror_dir: Path | None = None,
    allow_roon_running: bool = False,
) -> dict[str, Any]:
    """Restore files recorded in `execution_ledger.db` (uses pre-strip FLAC, archived .m4a, mirror_dir, or tags_json)."""
    if not allow_roon_running:
        inactive, rstat = check_roonserver_inactive()
        if not inactive:
            raise SystemExit(f"SAFETY ABORT: roonserver is '{rstat}'. Stop it before rollback: {roon_stop_hint()}.")

    ledger = sqlite3.connect(str(ledger_db), timeout=30)
    ledger.row_factory = sqlite3.Row
    where = "WHERE status = 'PASSED'"
    params: list[Any] = []
    if album_ids:
        where += f" AND source_album_id IN ({','.join('?' for _ in album_ids)})"
        params.extend(album_ids)
    rows = ledger.execute(f"SELECT * FROM file_executions {where} ORDER BY source_file_id", params).fetchall()

    restored = 0
    for r in rows:
        dst = Path(r["abs_path"])
        if r["rollout_phase"] == "phase2_alac_to_flac":
            out_flac = Path(r["output_path"]) if r["output_path"] else dst.with_suffix(".flac")
            arch = Path(r["archive_path"]) if r["archive_path"] else None
            if arch and arch.exists():
                shutil.move(str(arch), str(dst))
                if out_flac.exists():
                    out_flac.unlink()
                restored += 1
            elif mirror_dir and (mirror_dir / r["rel_path"]).exists():
                shutil.copy2(mirror_dir / r["rel_path"], dst)
                if out_flac.exists():
                    out_flac.unlink()
                restored += 1
        elif r["pre_strip_backup_path"] and Path(r["pre_strip_backup_path"]).exists():
            shutil.copy2(r["pre_strip_backup_path"], dst)
            restored += 1
        elif mirror_dir and (mirror_dir / r["rel_path"]).exists():
            shutil.copy2(mirror_dir / r["rel_path"], dst)
            restored += 1
        elif r["audio_format"] == "FLAC" and r["backup_json_path"] and Path(r["backup_json_path"]).exists():
            snap = json.loads(Path(r["backup_json_path"]).read_text(encoding="utf-8"))
            fl = FLAC(dst)
            if fl.tags is None:
                fl.add_tags()
            else:
                fl.tags.clear()
            for k, vals in snap.get("tags", {}).items():
                fl.tags[k] = vals
            fl.save()
            restored += 1
        else:
            raise RuntimeError(
                f"Cannot restore {r['rel_path']} without --mirror-dir (format={r['audio_format']})"
            )
        ledger.execute("UPDATE file_executions SET status = 'ROLLED_BACK' WHERE source_file_id = ?", (r["source_file_id"],))
    ledger.commit()
    ledger.close()
    return {"mode": "rollback", "restored_files": restored, "album_filter": album_ids}


def parse_album_ids(raw: str | None) -> list[int] | None:
    if not raw:
        return None
    return [int(x.strip()) for x in raw.split(",") if x.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description="Safe enrichment writer (dry-run, sandbox pilot, live apply, rollback).")
    parser.add_argument("--prop-db", type=Path, default=DEFAULT_PROP_DB)
    parser.add_argument("--phase", choices=VALID_PHASES, default="all")
    parser.add_argument("--albums", type=str, help="Optional comma-separated source_album_ids filter.")
    parser.add_argument("--no-split-multivalue", action="store_true", help="Disable 3A native multi-value splitting.")

    # Modes
    parser.add_argument("--dry-run", action="store_true", help="Run zero-write preflight validation (default if no mode set).")
    parser.add_argument("--sandbox-dir", type=Path, help="Isolated sandbox directory outside $HOME/Music for pilot testing.")
    parser.add_argument("--pilot-albums", type=str, default="410,427,402,431,140,380,109,206,419", help="Comma-separated source_album_ids for sandbox pilot.")
    parser.add_argument("--max-files-per-album", type=int, default=2, help="Max tracks per pilot album in sandbox mode.")

    # Live execution flags
    parser.add_argument("--apply-live", action="store_true", help="Execute live writes against $HOME/Music.")
    parser.add_argument("--i-have-confirmed-live-writes", action="store_true", help="Required explicit confirmation lock for --apply-live.")
    parser.add_argument("--backup-dir", type=Path, help="Backup root outside $HOME/Music for JSON tag snapshots & pre-strip FLACs.")
    parser.add_argument("--archive-dir", type=Path, help="Archive root outside $HOME/Music for Phase 2a original ALAC .m4a files.")
    parser.add_argument("--ledger-db", type=Path, help="Path to SQLite execution_ledger.db.")
    parser.add_argument("--max-errors", type=int, default=1, help="Fail-fast threshold for --apply-live (default: 1).")
    parser.add_argument("--allow-roon-running", action="store_true", help="Bypass roonserver inactive check (NOT recommended).")

    # Rollback flags
    parser.add_argument("--rollback", action="store_true", help="Rollback files recorded as PASSED in --ledger-db.")
    parser.add_argument("--mirror-dir", type=Path, help="Optional full 1:1 Music mirror directory for deterministic rollback.")

    args = parser.parse_args()
    split_mv = not args.no_split_multivalue

    if args.rollback:
        if not args.ledger_db:
            raise SystemExit("--rollback requires --ledger-db <path>")
        rep = run_rollback(
            args.ledger_db,
            album_ids=parse_album_ids(args.albums),
            mirror_dir=args.mirror_dir,
            allow_roon_running=args.allow_roon_running,
        )
        print(json.dumps(rep, indent=2))
        return

    if args.apply_live:
        if not args.i_have_confirmed_live_writes:
            raise SystemExit("SAFETY LOCK: --apply-live requires --i-have-confirmed-live-writes")
        if not args.backup_dir or not args.ledger_db:
            raise SystemExit("SAFETY LOCK: --apply-live requires --backup-dir and --ledger-db")
        archive_dir = args.archive_dir or (args.backup_dir / "archived_alac_m4a")
        rep = run_live_apply(
            args.prop_db,
            phase=args.phase,
            album_ids=parse_album_ids(args.albums),
            backup_dir=args.backup_dir,
            archive_dir=archive_dir,
            ledger_db=args.ledger_db,
            max_errors=args.max_errors,
            split_multivalue=split_mv,
            allow_roon_running=args.allow_roon_running,
        )
        print(json.dumps(rep, ensure_ascii=False, indent=2), flush=True)
        if rep["failed"] > 0:
            raise SystemExit(1)
        return

    if args.sandbox_dir:
        aids = parse_album_ids(args.albums) or parse_album_ids(args.pilot_albums) or []
        rep = run_sandbox_pilot(
            args.prop_db,
            args.sandbox_dir,
            aids,
            max_files_per_album=args.max_files_per_album,
            split_multivalue=split_mv,
        )
        print(
            f"Sandbox pilot finished in {rep['duration_sec']}s: "
            f"{rep['totals']['files_passed']}/{rep['totals']['files_tested']} PASSED, "
            f"{rep['totals']['files_failed']} FAILED. Report: {args.sandbox_dir / 'pilot_verification_report.json'}",
            flush=True,
        )
        for alb in rep["albums"]:
            ok = sum(1 for f in alb["files"] if f["status"] == "PASSED")
            print(f"  [{alb['source_album_id']:3d}] ({alb['rollout_phase']:20s}) {ok}/{len(alb['files'])} OK — {alb['dir_path'][:55]}", flush=True)
            for f in alb["files"]:
                if f["status"] != "PASSED":
                    print(f"       FAIL: {f['rel_path']} -> {f.get('error')}", flush=True)
        if rep["totals"]["files_failed"] > 0:
            raise SystemExit(1)
        return

    # Default: zero-write --dry-run preflight
    rep = run_dry_run_preflight(
        args.prop_db,
        phase=args.phase,
        album_ids=parse_album_ids(args.albums),
        split_multivalue=split_mv,
    )
    print(json.dumps(rep, ensure_ascii=False, indent=2), flush=True)
    if rep["total_errors"] > 0:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
