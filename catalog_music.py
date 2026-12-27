#!/usr/bin/env python3
"""Read-only cataloger for a music library directory.

Recursively scans every file under a root music directory (strictly read-only:
files are only ever opened with 'rb' or inspected via os.lstat) and builds a
comprehensive SQLite database containing:
  - Every file's paths, filesystem metadata, category, and technical audio/image info
  - Every embedded tag across FLAC Vorbis Comments, ID3v2 (MP3 & DSF), MP4/M4A atoms,
    and FLAC foreign metadata APPLICATION blocks (AIFF ID3, RIFF ID3, RIFF LIST INFO,
    RIFF BEXT), preserving raw keys, multi-value order, types, and normalized keys
  - Every embedded picture's metadata and SHA-256 hash
  - Every FLAC APPLICATION metadata block summary
  - Convenience SQL views for tag analysis and future enrichment workflows
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import io
import json
import os
import sqlite3
import struct
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

import mutagen
from mutagen.flac import FLAC
from mutagen.id3 import ID3, PictureType
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

SCRIPT_VERSION = "1.0.0"

AUDIO_EXTENSIONS = {
    "flac", "dsf", "dff", "mp3", "m4a", "m4b", "mp4", "aac",
    "ogg", "oga", "opus", "wav", "aiff", "aif", "wv", "ape", "wma",
}
IMAGE_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff"}
DOCUMENT_EXTENSIONS = {"pdf", "docx", "doc", "txt", "rtf", "md", "nfo", "cue", "m3u", "m3u8"}
LOG_EXTENSIONS = {"log"}

# Canonical normalized key mappings across Vorbis, ID3v2, MP4, RIFF INFO, and BEXT
ID3_FRAME_NORM_MAP = {
    "TIT1": "grouping",
    "TIT2": "title",
    "TIT3": "subtitle",
    "TPE1": "artist",
    "TPE2": "albumartist",
    "TPE3": "conductor",
    "TPE4": "remixer",
    "TALB": "album",
    "TCOM": "composer",
    "TCON": "genre",
    "TCOP": "copyright",
    "TDRC": "date",
    "TDOR": "originaldate",
    "TDRL": "releasedate",
    "TYER": "year",
    "TRCK": "tracknumber",
    "TPOS": "discnumber",
    "TSST": "discsubtitle",
    "TPUB": "label",
    "TSRC": "isrc",
    "TMED": "media",
    "TMOO": "mood",
    "TSSE": "encoder",
    "TENC": "encodedby",
    "TSOP": "artistsort",
    "TSO2": "albumartistsort",
    "TSOA": "albumsort",
    "TSOT": "titlesort",
    "TSOC": "composersort",
    "TBPM": "bpm",
    "TCMP": "compilation",
    "TLAN": "language",
    "TKEY": "initialkey",
    "TEXT": "lyricist",
    "TOAL": "originalalbum",
    "TOPE": "originalartist",
    "TOWN": "fileowner",
    "USLT": "lyrics",
    "WXXX": "url",
    "WOAR": "artist_url",
    "WOAF": "audiofile_url",
    "WOAS": "audiosource_url",
    "WPUB": "publisher_url",
    "TIPL": "involvedpeople",
    "TMCL": "musiciancredits",
    "CHAP": "chapter",
    "CTOC": "chapter_toc",
}

MP4_ATOM_NORM_MAP = {
    "\xa9nam": "title",
    "\xa9ART": "artist",
    "\xa9alb": "album",
    "aART": "albumartist",
    "\xa9wrt": "composer",
    "\xa9day": "date",
    "\xa9gen": "genre",
    "gnre": "genre",
    "\xa9cmt": "comment",
    "\xa9too": "encoder",
    "\xa9grp": "grouping",
    "\xa9lyr": "lyrics",
    "\xa9pub": "label",
    "cprt": "copyright",
    "trkn": "tracknumber",
    "disk": "discnumber",
    "cpil": "compilation",
    "pgap": "gapless",
    "tmpo": "bpm",
    "soar": "artistsort",
    "soaa": "albumartistsort",
    "soal": "albumsort",
    "sonm": "titlesort",
    "soco": "composersort",
    "desc": "description",
    "ldes": "longdescription",
    "tvsh": "tvshow",
    "tvsn": "season",
    "tves": "episode",
}

RIFF_INFO_NORM_MAP = {
    "INAM": "title",
    "IART": "artist",
    "IPRD": "album",
    "IAAT": "albumartist",
    "IMUS": "composer",
    "TCOM": "composer",
    "ICRD": "date",
    "IGNR": "genre",
    "ITRK": "tracknumber",
    "TRCK": "tracknumber",
    "TPOS": "discnumber",
    "ICOP": "copyright",
    "ICMT": "comment",
    "ISFT": "encoder",
    "IMED": "media",
    "ICNT": "country",
    "tsot": "titlesort",
    "tsoa": "albumsort",
    "tsop": "artistsort",
    "tso2": "albumartistsort",
}

SYNONYM_NORM_MAP = {
    "album artist": "albumartist",
    "album_artist": "albumartist",
    "albumtitle": "album",
    "tracknum": "tracknumber",
    "totaltracks": "tracktotal",
    "totaldiscs": "disctotal",
    "publisher": "label",
    "organization": "label",
    "mediatype": "media",
    "setsubtitle": "discsubtitle",
    "musicbrainz_albumreleasecountry": "releasecountry",
    "musicbrainz album release country": "releasecountry",
    "musicbrainz album status": "releasestatus",
    "musicbrainz album type": "releasetype",
    "musicbrainz album id": "musicbrainz_albumid",
    "musicbrainz artist id": "musicbrainz_artistid",
    "musicbrainz album artist id": "musicbrainz_albumartistid",
    "musicbrainz release group id": "musicbrainz_releasegroupid",
    "musicbrainz release track id": "musicbrainz_releasetrackid",
    "musicbrainz track id": "musicbrainz_trackid",
    "acoustid id": "acoustid_id",
    "gnre": "genre",
}


def canonicalize_key(raw: str) -> str:
    k = raw.strip().lower()
    if k in SYNONYM_NORM_MAP:
        return SYNONYM_NORM_MAP[k]
    k_under = k.replace(" ", "_")
    if k_under in SYNONYM_NORM_MAP:
        return SYNONYM_NORM_MAP[k_under]
    return k_under


def normalize_vorbis_key(raw_key: str) -> str:
    return canonicalize_key(raw_key)


def normalize_id3_key(frame_id: str, sub_key: str | None) -> str:
    if frame_id == "TXXX":
        return canonicalize_key(sub_key or "txxx")
    if frame_id == "COMM":
        if not sub_key:
            return "comment"
        return canonicalize_key(sub_key)
    if frame_id == "UFID":
        if sub_key == "http://musicbrainz.org":
            return "musicbrainz_trackid"
        return f"ufid:{(sub_key or '').lower()}"
    if frame_id == "WXXX":
        if not sub_key:
            return "url"
        return f"url_{canonicalize_key(sub_key)}"
    if frame_id in ID3_FRAME_NORM_MAP:
        return ID3_FRAME_NORM_MAP[frame_id]
    return frame_id.lower()


def normalize_mp4_key(raw_key: str, sub_key: str | None) -> str:
    if raw_key in MP4_ATOM_NORM_MAP:
        return MP4_ATOM_NORM_MAP[raw_key]
    if raw_key.startswith("----:") and sub_key:
        # sub_key is "domain:name"
        parts = sub_key.split(":", 1)
        name = parts[1] if len(parts) == 2 else sub_key
        return canonicalize_key(name)
    return canonicalize_key(raw_key)


def normalize_riff_info_key(fourcc: str) -> str:
    if fourcc in RIFF_INFO_NORM_MAP:
        return RIFF_INFO_NORM_MAP[fourcc]
    return canonicalize_key(fourcc)


def parse_image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Read (width, height) from PNG or JPEG bytes without external libraries."""
    if len(data) < 24:
        return None, None
    # PNG
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    # GIF
    if data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return int(w), int(h)
    # JPEG
    if data[:2] == b"\xff\xd8":
        i = 2
        n = len(data)
        while i + 4 <= n:
            if data[i] != 0xFF:
                i += 1
                continue
            while i < n and data[i] == 0xFF:
                i += 1
            if i >= n:
                break
            marker = data[i]
            i += 1
            if marker in (0xD8, 0xD9) or (0xD0 <= marker <= 0xD7) or marker == 0x01:
                continue
            if i + 2 > n:
                break
            seg_len = struct.unpack(">H", data[i:i + 2])[0]
            if seg_len < 2 or i + seg_len > n:
                break
            if marker in (
                0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
                0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
            ):
                if i + 7 <= n:
                    h, w = struct.unpack(">HH", data[i + 3:i + 7])
                    return int(w), int(h)
                break
            i += seg_len
    return None, None


def read_image_file_dimensions(path: str) -> tuple[int | None, int | None]:
    """Read image dimensions from disk in strictly read-only mode."""
    try:
        with open(path, "rb") as fh:
            head = fh.read(65536)
            w, h = parse_image_dimensions(head)
            if w is not None:
                return w, h
            # Some JPEGs have large EXIF/ICC profiles before SOF; read up to 2MB
            if head[:2] == b"\xff\xd8":
                fh.seek(0)
                return parse_image_dimensions(fh.read(2 * 1024 * 1024))
    except OSError:
        pass
    return None, None


def decode_riff_bytes(raw: bytes) -> tuple[str, str]:
    """Decode RIFF INFO bytes, handling UTF-8, Big5/CP950, and Windows-1252."""
    try:
        return raw.decode("utf-8"), "utf-8"
    except UnicodeDecodeError:
        pass

    # Test CP950 (Traditional Chinese / Big5) vs CP1252 (Western Latin-1)
    try:
        dec_cp950 = raw.decode("cp950")
        ascii_alpha = sum(1 for c in dec_cp950 if c.isascii() and c.isalpha())
        non_ascii = sum(1 for c in dec_cp950 if not c.isascii())
        # Genuine CP950 strings (CJK or fullwidth Latin) are dominated by non-ASCII chars,
        # whereas CP1252 strings with isolated accents (e.g. 'Frédéric') are mostly ASCII letters.
        if non_ascii > 0 and non_ascii >= ascii_alpha:
            return dec_cp950, "cp950"
    except UnicodeDecodeError:
        pass

    return raw.decode("cp1252", errors="replace"), "cp1252"


PICTURE_TYPE_NAMES: dict[int, str] = {
    int(getattr(PictureType, attr)): attr
    for attr in dir(PictureType)
    if attr.isupper() and isinstance(getattr(PictureType, attr), int)
}


def picture_type_name(pic_type: int | None) -> str | None:
    if pic_type is None:
        return None
    return PICTURE_TYPE_NAMES.get(int(pic_type), f"TYPE_{pic_type}")


def classify_file(filename: str, ext: str, file_size: int) -> tuple[str, bool, bool]:
    """Return (file_category, is_appledouble, is_hidden)."""
    is_hidden = filename.startswith(".")
    is_appledouble = filename.startswith("._")
    if is_appledouble:
        return "appledouble", True, True
    if filename.lower() == ".ds_store":
        return "macos_metadata", False, True
    if ext in AUDIO_EXTENSIONS:
        return "audio", False, is_hidden
    if ext in IMAGE_EXTENSIONS:
        return "image", False, is_hidden
    if ext in DOCUMENT_EXTENSIONS:
        return "document", False, is_hidden
    if ext in LOG_EXTENSIONS:
        return "log", False, is_hidden
    if file_size == 0:
        return "empty", False, is_hidden
    return "other", False, is_hidden


def extract_id3_tags(
    id3: ID3,
    tag_source: str,
    pic_source: str,
    is_foreign: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract all frames and APIC pictures from a mutagen ID3 object."""
    tag_rows: list[dict[str, Any]] = []
    pic_rows: list[dict[str, Any]] = []
    tag_order = 0
    pic_index = 0

    for raw_key, frame in id3.items():
        frame_id = getattr(frame, "FrameID", type(frame).__name__)
        cls_name = type(frame).__name__

        if cls_name == "APIC":
            data = bytes(getattr(frame, "data", b"") or b"")
            w, h = parse_image_dimensions(data)
            ptype = int(frame.type) if getattr(frame, "type", None) is not None else None
            pic_rows.append({
                "source": pic_source,
                "is_foreign": is_foreign,
                "pic_index": pic_index,
                "mime_type": getattr(frame, "mime", None),
                "picture_type": ptype,
                "picture_type_name": picture_type_name(ptype),
                "description": getattr(frame, "desc", None),
                "width": w,
                "height": h,
                "color_depth": None,
                "byte_size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })
            pic_index += 1
            continue

        if cls_name == "TXXX":
            desc = getattr(frame, "desc", "") or ""
            norm_key = normalize_id3_key("TXXX", desc)
            extra = json.dumps({"desc": desc, "encoding": str(getattr(frame, "encoding", ""))}, ensure_ascii=False)
            for idx, val in enumerate(frame.text):
                tag_rows.append({
                    "tag_source": tag_source,
                    "is_foreign": is_foreign,
                    "tag_order": tag_order,
                    "raw_key": raw_key,
                    "frame_id": frame_id,
                    "sub_key": desc,
                    "normalized_key": norm_key,
                    "value_index": idx,
                    "value_text": str(val),
                    "value_type": "text",
                    "extra_json": extra,
                })
                tag_order += 1
            continue

        if cls_name == "COMM":
            desc = getattr(frame, "desc", "") or ""
            lang = getattr(frame, "lang", "") or ""
            norm_key = normalize_id3_key("COMM", desc)
            extra = json.dumps({"lang": lang, "desc": desc, "encoding": str(getattr(frame, "encoding", ""))}, ensure_ascii=False)
            for idx, val in enumerate(frame.text):
                tag_rows.append({
                    "tag_source": tag_source,
                    "is_foreign": is_foreign,
                    "tag_order": tag_order,
                    "raw_key": raw_key,
                    "frame_id": frame_id,
                    "sub_key": desc,
                    "normalized_key": norm_key,
                    "value_index": idx,
                    "value_text": str(val),
                    "value_type": "text",
                    "extra_json": extra,
                })
                tag_order += 1
            continue

        if cls_name == "USLT":
            desc = getattr(frame, "desc", "") or ""
            lang = getattr(frame, "lang", "") or ""
            extra = json.dumps({"lang": lang, "desc": desc, "encoding": str(getattr(frame, "encoding", ""))}, ensure_ascii=False)
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": desc,
                "normalized_key": normalize_id3_key("USLT", desc),
                "value_index": 0,
                "value_text": str(getattr(frame, "text", "")),
                "value_type": "text",
                "extra_json": extra,
            })
            tag_order += 1
            continue

        if cls_name == "WXXX":
            desc = getattr(frame, "desc", "") or ""
            extra = json.dumps({"desc": desc, "encoding": str(getattr(frame, "encoding", ""))}, ensure_ascii=False)
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": desc,
                "normalized_key": normalize_id3_key("WXXX", desc),
                "value_index": 0,
                "value_text": str(getattr(frame, "url", "")),
                "value_type": "url",
                "extra_json": extra,
            })
            tag_order += 1
            continue

        if cls_name == "UFID":
            owner = getattr(frame, "owner", "") or ""
            raw_data = bytes(getattr(frame, "data", b"") or b"")
            try:
                val_text = raw_data.decode("utf-8")
                vtype = "text"
            except UnicodeDecodeError:
                val_text = "hex:" + raw_data.hex()
                vtype = "binary_hex"
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": owner,
                "normalized_key": normalize_id3_key("UFID", owner),
                "value_index": 0,
                "value_text": val_text,
                "value_type": vtype,
                "extra_json": json.dumps({"owner": owner}, ensure_ascii=False),
            })
            tag_order += 1
            continue

        if cls_name in ("TIPL", "TMCL"):
            norm_key = normalize_id3_key(frame_id, None)
            for idx, pair in enumerate(getattr(frame, "people", [])):
                role = str(pair[0]) if len(pair) > 0 else ""
                person = str(pair[1]) if len(pair) > 1 else ""
                tag_rows.append({
                    "tag_source": tag_source,
                    "is_foreign": is_foreign,
                    "tag_order": tag_order,
                    "raw_key": raw_key,
                    "frame_id": frame_id,
                    "sub_key": role or None,
                    "normalized_key": norm_key,
                    "value_index": idx,
                    "value_text": f"{role}: {person}" if role else person,
                    "value_type": "pair",
                    "extra_json": json.dumps({"role": role, "person": person}, ensure_ascii=False),
                })
                tag_order += 1
            continue

        if cls_name == "CHAP":
            sub_frames_obj: dict[str, Any] = {}
            for sfk, sfv in getattr(frame, "sub_frames", {}).items():
                if hasattr(sfv, "text"):
                    sub_frames_obj[sfk] = [str(x) for x in sfv.text]
                else:
                    sub_frames_obj[sfk] = str(sfv)
            chap_obj = {
                "element_id": getattr(frame, "element_id", None),
                "start_time": getattr(frame, "start_time", None),
                "end_time": getattr(frame, "end_time", None),
                "start_offset": getattr(frame, "start_offset", None),
                "end_offset": getattr(frame, "end_offset", None),
                "sub_frames": sub_frames_obj,
            }
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": chap_obj["element_id"],
                "normalized_key": normalize_id3_key("CHAP", None),
                "value_index": 0,
                "value_text": json.dumps(chap_obj, ensure_ascii=False),
                "value_type": "json",
                "extra_json": None,
            })
            tag_order += 1
            continue

        if cls_name == "CTOC":
            sub_frames_obj = {}
            for sfk, sfv in getattr(frame, "sub_frames", {}).items():
                if hasattr(sfv, "text"):
                    sub_frames_obj[sfk] = [str(x) for x in sfv.text]
                else:
                    sub_frames_obj[sfk] = str(sfv)
            ctoc_obj = {
                "element_id": getattr(frame, "element_id", None),
                "flags": int(getattr(frame, "flags", 0)),
                "child_element_ids": list(getattr(frame, "child_element_ids", [])),
                "sub_frames": sub_frames_obj,
            }
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": ctoc_obj["element_id"],
                "normalized_key": normalize_id3_key("CTOC", None),
                "value_index": 0,
                "value_text": json.dumps(ctoc_obj, ensure_ascii=False),
                "value_type": "json",
                "extra_json": None,
            })
            tag_order += 1
            continue

        if cls_name == "PRIV":
            owner = getattr(frame, "owner", "") or ""
            raw_data = bytes(getattr(frame, "data", b"") or b"")
            try:
                val_text = raw_data.decode("utf-8")
                vtype = "text"
            except UnicodeDecodeError:
                val_text = "hex:" + raw_data.hex()
                vtype = "binary_hex"
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": owner,
                "normalized_key": f"priv:{canonicalize_key(owner)}" if owner else "priv",
                "value_index": 0,
                "value_text": val_text,
                "value_type": vtype,
                "extra_json": json.dumps({"owner": owner}, ensure_ascii=False),
            })
            tag_order += 1
            continue

        if hasattr(frame, "url"):
            tag_rows.append({
                "tag_source": tag_source,
                "is_foreign": is_foreign,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": None,
                "normalized_key": normalize_id3_key(frame_id, None),
                "value_index": 0,
                "value_text": str(frame.url),
                "value_type": "url",
                "extra_json": None,
            })
            tag_order += 1
            continue

        if hasattr(frame, "text"):
            norm_key = normalize_id3_key(frame_id, None)
            texts = frame.text if isinstance(frame.text, (list, tuple)) else [frame.text]
            for idx, val in enumerate(texts):
                tag_rows.append({
                    "tag_source": tag_source,
                    "is_foreign": is_foreign,
                    "tag_order": tag_order,
                    "raw_key": raw_key,
                    "frame_id": frame_id,
                    "sub_key": None,
                    "normalized_key": norm_key,
                    "value_index": idx,
                    "value_text": str(val),
                    "value_type": "text",
                    "extra_json": None,
                })
                tag_order += 1
            continue

        # Generic fallback so no ID3 frame is ever lost
        tag_rows.append({
            "tag_source": tag_source,
            "is_foreign": is_foreign,
            "tag_order": tag_order,
            "raw_key": raw_key,
            "frame_id": frame_id,
            "sub_key": None,
            "normalized_key": normalize_id3_key(frame_id, None),
            "value_index": 0,
            "value_text": str(frame),
            "value_type": "text",
            "extra_json": json.dumps({"frame_class": cls_name}, ensure_ascii=False),
        })
        tag_order += 1

    return tag_rows, pic_rows


def extract_flac_foreign_blocks(
    flac_obj: FLAC,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], list[str]]:
    """Inspect FLAC APPLICATION blocks (code=2) and extract embedded foreign tags."""
    tag_rows: list[dict[str, Any]] = []
    pic_rows: list[dict[str, Any]] = []
    app_blocks: list[dict[str, Any]] = []
    containers: list[str] = []

    block_idx = 0
    for block in flac_obj.metadata_blocks:
        if block.code != 2:
            continue
        data = bytes(block.data)
        app_id_bytes = data[:4]
        sub_id_bytes = data[4:8] if len(data) >= 8 else b""
        app_id = app_id_bytes.decode("latin-1", errors="replace")
        sub_id = sub_id_bytes.decode("latin-1", errors="replace") if sub_id_bytes else None
        list_type = None
        parsed_as = None

        # Foreign AIFF/RIFF embedded ID3v2
        if app_id_bytes in (b"aiff", b"riff") and sub_id_bytes in (b"ID3 ", b"id3 ") and len(data) > 12:
            tag_source = "flac_foreign_aiff_id3" if app_id_bytes == b"aiff" else "flac_foreign_riff_id3"
            pic_source = f"{tag_source}_apic"
            try:
                fid3 = ID3(io.BytesIO(data[12:]))
                t_rows, p_rows = extract_id3_tags(fid3, tag_source, pic_source, is_foreign=1)
                tag_rows.extend(t_rows)
                pic_rows.extend(p_rows)
                ver = getattr(fid3, "version", None)
                ver_str = f"v{ver[0]}.{ver[1]}" if ver else ""
                containers.append(f"{tag_source}{ver_str}")
                parsed_as = "id3"
            except Exception as exc:
                parsed_as = f"id3_error:{type(exc).__name__}"

        # Foreign RIFF LIST INFO
        elif app_id_bytes == b"riff" and sub_id_bytes == b"LIST" and len(data) >= 16:
            list_type_bytes = data[12:16]
            list_type = list_type_bytes.decode("latin-1", errors="replace")
            if list_type_bytes == b"INFO":
                pos = 16
                order = 0
                per_key_idx: dict[str, int] = defaultdict(int)
                parsed_count = 0
                while pos + 8 <= len(data):
                    cid_bytes = data[pos:pos + 4]
                    csz = struct.unpack("<I", data[pos + 4:pos + 8])[0]
                    raw_val = data[pos + 8:pos + 8 + csz].rstrip(b"\x00")
                    pos += 8 + csz + (csz & 1)
                    if not cid_bytes.strip(b"\x00"):
                        continue
                    fourcc = cid_bytes.decode("latin-1", errors="replace")
                    val_text, enc_used = decode_riff_bytes(raw_val)
                    v_idx = per_key_idx[fourcc]
                    per_key_idx[fourcc] += 1
                    extra = json.dumps({"encoding": enc_used}, ensure_ascii=False) if enc_used != "utf-8" else None
                    tag_rows.append({
                        "tag_source": "flac_foreign_riff_info",
                        "is_foreign": 1,
                        "tag_order": order,
                        "raw_key": fourcc,
                        "frame_id": fourcc,
                        "sub_key": None,
                        "normalized_key": normalize_riff_info_key(fourcc),
                        "value_index": v_idx,
                        "value_text": val_text,
                        "value_type": "text",
                        "extra_json": extra,
                    })
                    order += 1
                    parsed_count += 1
                if parsed_count > 0:
                    containers.append("flac_foreign_riff_info")
                parsed_as = "riff_info"

        # Foreign RIFF BEXT (Broadcast Wave Extension)
        elif app_id_bytes == b"riff" and sub_id_bytes == b"bext" and len(data) >= 350:
            d = data[12:]
            bext_fields: list[tuple[str, str]] = []
            text_slices = [
                ("bext_description", d[0:256]),
                ("bext_originator", d[256:288]),
                ("bext_originator_reference", d[288:320]),
                ("bext_origination_date", d[320:330]),
                ("bext_origination_time", d[330:338]),
            ]
            if len(d) > 602:
                text_slices.append(("bext_coding_history", d[602:]))
            for fname, raw_slice in text_slices:
                cleaned = raw_slice.rstrip(b"\x00").strip()
                if cleaned:
                    val_text, _ = decode_riff_bytes(cleaned)
                    bext_fields.append((fname, val_text))
            if bext_fields:
                for order, (fname, val_text) in enumerate(bext_fields):
                    tag_rows.append({
                        "tag_source": "flac_foreign_riff_bext",
                        "is_foreign": 1,
                        "tag_order": order,
                        "raw_key": fname,
                        "frame_id": "bext",
                        "sub_key": fname,
                        "normalized_key": fname,
                        "value_index": 0,
                        "value_text": val_text,
                        "value_type": "text",
                        "extra_json": None,
                    })
                containers.append("flac_foreign_riff_bext")
                parsed_as = "riff_bext"

        app_blocks.append({
            "block_index": block_idx,
            "app_id": app_id,
            "sub_chunk_id": sub_id,
            "list_type": list_type,
            "byte_size": len(data),
            "parsed_as": parsed_as,
        })
        block_idx += 1

    return tag_rows, pic_rows, app_blocks, containers


def extract_mp4_tags(mp4_obj: MP4) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract all MP4/M4A atoms and embedded covr artwork."""
    tag_rows: list[dict[str, Any]] = []
    pic_rows: list[dict[str, Any]] = []
    if mp4_obj.tags is None:
        return tag_rows, pic_rows

    tag_order = 0
    pic_index = 0

    for raw_key, values in mp4_obj.tags.items():
        if raw_key == "covr":
            for cov in values:
                data = bytes(cov)
                w, h = parse_image_dimensions(data)
                img_fmt = getattr(cov, "imageformat", None)
                if img_fmt == MP4Cover.FORMAT_JPEG:
                    mime = "image/jpeg"
                elif img_fmt == MP4Cover.FORMAT_PNG:
                    mime = "image/png"
                else:
                    mime = "application/octet-stream"
                pic_rows.append({
                    "source": "mp4_covr",
                    "is_foreign": 0,
                    "pic_index": pic_index,
                    "mime_type": mime,
                    "picture_type": int(PictureType.COVER_FRONT),
                    "picture_type_name": "COVER_FRONT",
                    "description": None,
                    "width": w,
                    "height": h,
                    "color_depth": None,
                    "byte_size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                })
                pic_index += 1
            continue

        frame_id = "----" if raw_key.startswith("----:") else raw_key
        sub_key = raw_key[5:] if raw_key.startswith("----:") else None
        norm_key = normalize_mp4_key(raw_key, sub_key)

        if isinstance(values, bool):
            tag_rows.append({
                "tag_source": "mp4",
                "is_foreign": 0,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": sub_key,
                "normalized_key": norm_key,
                "value_index": 0,
                "value_text": "1" if values else "0",
                "value_type": "bool",
                "extra_json": None,
            })
            tag_order += 1
            continue

        seq = values if isinstance(values, (list, tuple)) else [values]
        for idx, val in enumerate(seq):
            extra = None
            if isinstance(val, tuple) and len(val) == 2 and all(isinstance(x, int) for x in val):
                num, total = val
                val_text = f"{num}/{total}" if total else str(num)
                vtype = "pair"
                extra = json.dumps({"number": num, "total": total})
            elif isinstance(val, MP4FreeForm):
                raw_bytes = bytes(val)
                dfmt = int(getattr(val, "dataformat", 0))
                domain, _, name = (sub_key or "").partition(":")
                extra = json.dumps({"domain": domain, "name": name, "dataformat": dfmt}, ensure_ascii=False)
                if dfmt == 1:  # AtomDataType.UTF8
                    val_text = raw_bytes.decode("utf-8", errors="replace")
                    vtype = "text"
                else:
                    try:
                        decoded = raw_bytes.decode("utf-8")
                        if all(ch.isprintable() or ch in "\r\n\t" for ch in decoded):
                            val_text = decoded
                            vtype = "text"
                        else:
                            val_text = "hex:" + raw_bytes.hex()
                            vtype = "binary_hex"
                    except UnicodeDecodeError:
                        val_text = "hex:" + raw_bytes.hex()
                        vtype = "binary_hex"
            elif isinstance(val, bytes):
                val_text = "hex:" + val.hex()
                vtype = "binary_hex"
            elif isinstance(val, bool):
                val_text = "1" if val else "0"
                vtype = "bool"
            elif isinstance(val, int):
                val_text = str(val)
                vtype = "int"
            else:
                val_text = str(val)
                vtype = "text"

            tag_rows.append({
                "tag_source": "mp4",
                "is_foreign": 0,
                "tag_order": tag_order,
                "raw_key": raw_key,
                "frame_id": frame_id,
                "sub_key": sub_key,
                "normalized_key": norm_key,
                "value_index": idx,
                "value_text": val_text,
                "value_type": vtype,
                "extra_json": extra,
            })
            tag_order += 1

    return tag_rows, pic_rows


def parse_audio_file(path: str) -> dict[str, Any]:
    """Read audio technical metadata, all tags, and embedded pictures (STRICTLY READ-ONLY)."""
    result: dict[str, Any] = {
        "audio_format": None,
        "codec": None,
        "duration_sec": None,
        "sample_rate": None,
        "bits_per_sample": None,
        "channels": None,
        "bitrate": None,
        "total_samples": None,
        "md5_signature": None,
        "vendor_string": None,
        "tag_containers": [],
        "tags": [],
        "pictures": [],
        "flac_app_blocks": [],
        "parse_status": "ok",
        "parse_error": None,
    }

    try:
        # Explicitly open in read-only binary mode ('rb')
        with open(path, "rb") as fh:
            m = mutagen.File(fh)
    except Exception as exc:
        result["parse_status"] = "error"
        result["parse_error"] = f"{type(exc).__name__}: {exc}"
        return result

    if m is None:
        result["parse_status"] = "error"
        result["parse_error"] = "mutagen.File returned None (unrecognized audio format)"
        return result

    mtype = type(m).__name__
    result["audio_format"] = mtype
    info = getattr(m, "info", None)
    if info is not None:
        result["duration_sec"] = getattr(info, "length", None)
        result["sample_rate"] = getattr(info, "sample_rate", None)
        result["bits_per_sample"] = getattr(info, "bits_per_sample", None)
        result["channels"] = getattr(info, "channels", None)
        result["bitrate"] = getattr(info, "bitrate", None)
        result["total_samples"] = getattr(info, "total_samples", None)

    containers: list[str] = []

    if isinstance(m, FLAC):
        result["codec"] = "FLAC"
        md5_int = getattr(info, "md5_signature", None) if info is not None else None
        if md5_int:
            result["md5_signature"] = f"{md5_int:032x}"
        if m.tags is not None:
            result["vendor_string"] = getattr(m.tags, "vendor", None)
            raw_items = list(m.tags)
            if raw_items:
                containers.append("vorbis_comment")
            per_key_idx: dict[str, int] = defaultdict(int)
            for order, (rk, rv) in enumerate(raw_items):
                v_idx = per_key_idx[rk.lower()]
                per_key_idx[rk.lower()] += 1
                result["tags"].append({
                    "tag_source": "vorbis_comment",
                    "is_foreign": 0,
                    "tag_order": order,
                    "raw_key": rk,
                    "frame_id": None,
                    "sub_key": None,
                    "normalized_key": normalize_vorbis_key(rk),
                    "value_index": v_idx,
                    "value_text": str(rv),
                    "value_type": "text",
                    "extra_json": None,
                })

        for pic_idx, pic in enumerate(m.pictures):
            data = bytes(pic.data)
            w = pic.width if getattr(pic, "width", 0) else None
            h = pic.height if getattr(pic, "height", 0) else None
            if w is None or h is None:
                pw, ph = parse_image_dimensions(data)
                w = w or pw
                h = h or ph
            ptype = int(pic.type) if getattr(pic, "type", None) is not None else None
            result["pictures"].append({
                "source": "flac_picture",
                "is_foreign": 0,
                "pic_index": pic_idx,
                "mime_type": getattr(pic, "mime", None),
                "picture_type": ptype,
                "picture_type_name": picture_type_name(ptype),
                "description": getattr(pic, "desc", None),
                "width": w,
                "height": h,
                "color_depth": pic.depth if getattr(pic, "depth", 0) else None,
                "byte_size": len(data),
                "sha256": hashlib.sha256(data).hexdigest(),
            })

        f_tags, f_pics, app_blocks, f_containers = extract_flac_foreign_blocks(m)
        result["tags"].extend(f_tags)
        result["pictures"].extend(f_pics)
        result["flac_app_blocks"].extend(app_blocks)
        containers.extend(f_containers)

    elif mtype == "DSF":
        result["codec"] = "DSD"
        fmt_chunk = getattr(info, "fmt_chunk", None) if info is not None else None
        if fmt_chunk is not None and result["total_samples"] is None:
            result["total_samples"] = getattr(fmt_chunk, "sample_count", None)
        if m.tags is not None and len(m.tags) > 0:
            ver = getattr(m.tags, "version", None)
            containers.append(f"dsf_id3v{ver[0]}.{ver[1]}" if ver else "dsf_id3")
            t_rows, p_rows = extract_id3_tags(m.tags, "dsf_id3", "dsf_id3_apic", is_foreign=0)
            result["tags"].extend(t_rows)
            result["pictures"].extend(p_rows)

    elif mtype == "MP3":
        if info is not None:
            ver = getattr(info, "version", None)
            layer = getattr(info, "layer", None)
            result["codec"] = f"MPEG-{ver} Layer {layer}" if ver and layer else "MP3"
        if m.tags is not None and len(m.tags) > 0:
            ver = getattr(m.tags, "version", None)
            containers.append(f"id3v{ver[0]}.{ver[1]}" if ver else "id3")
            t_rows, p_rows = extract_id3_tags(m.tags, "id3", "id3_apic", is_foreign=0)
            result["tags"].extend(t_rows)
            result["pictures"].extend(p_rows)

    elif isinstance(m, MP4):
        if info is not None:
            result["codec"] = getattr(info, "codec_description", None) or getattr(info, "codec", None)
        if m.tags is not None and len(m.tags) > 0:
            containers.append("mp4")
            t_rows, p_rows = extract_mp4_tags(m)
            result["tags"].extend(t_rows)
            result["pictures"].extend(p_rows)

    else:
        # Generic fallback for any other mutagen format (Ogg, Opus, WAV, AIFF, WavPack, etc.)
        result["codec"] = mtype
        if m.tags is not None and len(m.tags) > 0:
            ttype = type(m.tags).__name__
            if isinstance(m.tags, ID3):
                ver = getattr(m.tags, "version", None)
                containers.append(f"id3v{ver[0]}.{ver[1]}" if ver else "id3")
                t_rows, p_rows = extract_id3_tags(m.tags, "id3", "id3_apic", is_foreign=0)
                result["tags"].extend(t_rows)
                result["pictures"].extend(p_rows)
            else:
                containers.append(ttype.lower())
                order = 0
                for rk, vals in m.tags.items():
                    seq = vals if isinstance(vals, (list, tuple)) else [vals]
                    for idx, rv in enumerate(seq):
                        result["tags"].append({
                            "tag_source": ttype.lower(),
                            "is_foreign": 0,
                            "tag_order": order,
                            "raw_key": str(rk),
                            "frame_id": None,
                            "sub_key": None,
                            "normalized_key": canonicalize_key(str(rk)),
                            "value_index": idx,
                            "value_text": str(rv),
                            "value_type": "text",
                            "extra_json": None,
                        })
                        order += 1

    # Deduplicate container labels preserving order
    result["tag_containers"] = list(dict.fromkeys(containers))
    return result


def _summary_tag_expr(norm_key: str, alias: str | None = None, extra_native_key: str | None = None) -> str:
    """Build a 3-tier COALESCE expression: native -> foreign ID3 -> foreign RIFF INFO."""
    col = alias or norm_key
    tiers = [
        f"(SELECT GROUP_CONCAT(val, '; ') FROM (SELECT DISTINCT value_text AS val FROM file_tags WHERE file_id = f.id AND normalized_key = '{norm_key}' AND is_foreign = 0 ORDER BY tag_order))",
    ]
    if extra_native_key:
        tiers.append(
            f"(SELECT GROUP_CONCAT(val, '; ') FROM (SELECT DISTINCT value_text AS val FROM file_tags WHERE file_id = f.id AND normalized_key = '{extra_native_key}' AND is_foreign = 0 ORDER BY tag_order))"
        )
    tiers.append(
        f"(SELECT GROUP_CONCAT(val, '; ') FROM (SELECT DISTINCT value_text AS val FROM file_tags WHERE file_id = f.id AND normalized_key = '{norm_key}' AND tag_source IN ('flac_foreign_aiff_id3', 'flac_foreign_riff_id3') ORDER BY tag_order))"
    )
    tiers.append(
        f"(SELECT GROUP_CONCAT(val, '; ') FROM (SELECT DISTINCT value_text AS val FROM file_tags WHERE file_id = f.id AND normalized_key = '{norm_key}' AND tag_source = 'flac_foreign_riff_info' ORDER BY tag_order))"
    )
    joined = ",\n        ".join(tiers)
    return f"    COALESCE(\n        {joined}\n    ) AS {col}"


V_AUDIO_SUMMARY_SQL = (
    "CREATE VIEW v_audio_summary AS\n"
    "SELECT\n"
    "    f.id AS file_id,\n"
    "    f.rel_path,\n"
    "    f.abs_path,\n"
    "    f.dir_path,\n"
    "    f.top_dir,\n"
    "    f.filename,\n"
    "    f.audio_format,\n"
    "    f.codec,\n"
    "    f.file_size,\n"
    "    f.duration_sec,\n"
    "    f.sample_rate,\n"
    "    f.bits_per_sample,\n"
    "    f.channels,\n"
    "    f.bitrate,\n"
    "    f.tag_containers,\n"
    "    f.native_tag_count,\n"
    "    f.foreign_tag_count,\n"
    "    f.total_tag_count,\n"
    "    f.embedded_picture_count,\n"
    "    CASE\n"
    "        WHEN f.native_tag_count > 0 AND f.foreign_tag_count > 0 THEN 'native+foreign'\n"
    "        WHEN f.native_tag_count > 0 THEN 'native'\n"
    "        WHEN f.foreign_tag_count > 0 THEN 'foreign_only'\n"
    "        ELSE 'untagged'\n"
    "    END AS tag_origin,\n"
    + ",\n".join(
        [
            _summary_tag_expr("title"),
            _summary_tag_expr("artist"),
            _summary_tag_expr("album"),
            _summary_tag_expr("albumartist"),
            _summary_tag_expr("composer"),
            _summary_tag_expr("conductor"),
            _summary_tag_expr("performer"),
            _summary_tag_expr("date", extra_native_key="year"),
            _summary_tag_expr("originaldate", extra_native_key="originalyear"),
            _summary_tag_expr("tracknumber"),
            _summary_tag_expr("tracktotal"),
            _summary_tag_expr("discnumber"),
            _summary_tag_expr("disctotal"),
            _summary_tag_expr("discsubtitle"),
            _summary_tag_expr("genre"),
            _summary_tag_expr("label"),
            _summary_tag_expr("catalognumber"),
            _summary_tag_expr("isrc"),
            _summary_tag_expr("barcode"),
            _summary_tag_expr("media"),
            _summary_tag_expr("musicbrainz_trackid"),
            _summary_tag_expr("musicbrainz_albumid"),
            _summary_tag_expr("discogs_release_id"),
            _summary_tag_expr("comment"),
        ]
    )
    + "\nFROM files f\nWHERE f.is_audio = 1;\n"
)


SCHEMA_SQL = """
PRAGMA foreign_keys = ON;
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE scan_runs (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at              TEXT NOT NULL,
    finished_at             TEXT,
    root_dir                TEXT NOT NULL,
    total_files             INTEGER,
    audio_files             INTEGER,
    non_audio_files         INTEGER,
    appledouble_files       INTEGER,
    error_files             INTEGER,
    total_tag_rows          INTEGER,
    total_embedded_pictures INTEGER,
    elapsed_sec             REAL,
    mutagen_version         TEXT,
    script_version          TEXT
);

CREATE TABLE files (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    abs_path                TEXT NOT NULL UNIQUE,
    rel_path                TEXT NOT NULL UNIQUE,
    dir_path                TEXT NOT NULL,
    top_dir                 TEXT NOT NULL,
    filename                TEXT NOT NULL,
    extension               TEXT NOT NULL,
    file_size               INTEGER NOT NULL,
    mtime_ns                INTEGER NOT NULL,
    mtime_iso               TEXT NOT NULL,
    is_symlink              INTEGER NOT NULL DEFAULT 0,
    is_hidden               INTEGER NOT NULL DEFAULT 0,
    is_appledouble          INTEGER NOT NULL DEFAULT 0,
    file_category           TEXT NOT NULL,
    is_audio                INTEGER NOT NULL DEFAULT 0,
    audio_format            TEXT,
    codec                   TEXT,
    duration_sec            REAL,
    sample_rate             INTEGER,
    bits_per_sample         INTEGER,
    channels                INTEGER,
    bitrate                 INTEGER,
    total_samples           INTEGER,
    md5_signature           TEXT,
    tag_containers          TEXT NOT NULL DEFAULT '[]',
    vendor_string           TEXT,
    native_tag_count        INTEGER NOT NULL DEFAULT 0,
    foreign_tag_count       INTEGER NOT NULL DEFAULT 0,
    total_tag_count         INTEGER NOT NULL DEFAULT 0,
    embedded_picture_count  INTEGER NOT NULL DEFAULT 0,
    image_width             INTEGER,
    image_height            INTEGER,
    parse_status            TEXT NOT NULL,
    parse_error             TEXT
);

CREATE TABLE file_tags (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id         INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    tag_source      TEXT NOT NULL,
    is_foreign      INTEGER NOT NULL DEFAULT 0,
    tag_order       INTEGER NOT NULL,
    raw_key         TEXT NOT NULL,
    frame_id        TEXT,
    sub_key         TEXT,
    normalized_key  TEXT NOT NULL,
    value_index     INTEGER NOT NULL DEFAULT 0,
    value_text      TEXT,
    value_type      TEXT NOT NULL DEFAULT 'text',
    extra_json      TEXT
);

CREATE TABLE embedded_pictures (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id             INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    source              TEXT NOT NULL,
    is_foreign          INTEGER NOT NULL DEFAULT 0,
    pic_index           INTEGER NOT NULL DEFAULT 0,
    mime_type           TEXT,
    picture_type        INTEGER,
    picture_type_name   TEXT,
    description         TEXT,
    width               INTEGER,
    height              INTEGER,
    color_depth         INTEGER,
    byte_size           INTEGER NOT NULL,
    sha256              TEXT NOT NULL
);

CREATE TABLE flac_application_blocks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    file_id         INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    block_index     INTEGER NOT NULL,
    app_id          TEXT NOT NULL,
    sub_chunk_id    TEXT,
    list_type       TEXT,
    byte_size       INTEGER NOT NULL,
    parsed_as       TEXT
);

CREATE INDEX idx_files_dir_path ON files(dir_path);
CREATE INDEX idx_files_top_dir ON files(top_dir);
CREATE INDEX idx_files_extension ON files(extension);
CREATE INDEX idx_files_category ON files(file_category);
CREATE INDEX idx_files_is_audio ON files(is_audio);
CREATE INDEX idx_files_audio_format ON files(audio_format);
CREATE INDEX idx_files_md5 ON files(md5_signature) WHERE md5_signature IS NOT NULL;

CREATE INDEX idx_file_tags_file_id ON file_tags(file_id);
CREATE INDEX idx_file_tags_norm_key ON file_tags(normalized_key);
CREATE INDEX idx_file_tags_raw_key ON file_tags(raw_key);
CREATE INDEX idx_file_tags_source ON file_tags(tag_source);
CREATE INDEX idx_file_tags_lookup ON file_tags(file_id, normalized_key, is_foreign, value_index);
CREATE INDEX idx_file_tags_source_lookup ON file_tags(file_id, normalized_key, tag_source);

CREATE INDEX idx_embedded_pictures_file_id ON embedded_pictures(file_id);
CREATE INDEX idx_embedded_pictures_sha256 ON embedded_pictures(sha256);

CREATE INDEX idx_flac_app_blocks_file_id ON flac_application_blocks(file_id);
CREATE INDEX idx_flac_app_blocks_app_sub ON flac_application_blocks(app_id, sub_chunk_id);
""" + V_AUDIO_SUMMARY_SQL + """
CREATE VIEW v_tag_key_stats AS
SELECT
    tag_source,
    is_foreign,
    raw_key,
    normalized_key,
    COUNT(DISTINCT file_id) AS file_count,
    COUNT(*) AS value_count,
    MIN(value_text) AS sample_value
FROM file_tags
GROUP BY tag_source, is_foreign, raw_key, normalized_key
ORDER BY file_count DESC, tag_source, raw_key;

CREATE VIEW v_untagged_audio AS
SELECT
    id AS file_id,
    rel_path,
    dir_path,
    filename,
    audio_format,
    duration_sec,
    sample_rate,
    bits_per_sample,
    native_tag_count,
    foreign_tag_count,
    tag_containers,
    CASE WHEN foreign_tag_count > 0 THEN 'foreign_tags_only' ELSE 'completely_untagged' END AS status
FROM files
WHERE is_audio = 1 AND native_tag_count = 0
ORDER BY rel_path;

CREATE VIEW v_directory_summary AS
SELECT
    dir_path,
    COUNT(*) AS total_files,
    SUM(is_audio) AS audio_files,
    SUM(CASE WHEN file_category = 'image' THEN 1 ELSE 0 END) AS image_files,
    SUM(CASE WHEN file_category = 'document' THEN 1 ELSE 0 END) AS document_files,
    SUM(is_appledouble) AS appledouble_files,
    SUM(CASE WHEN is_audio = 1 AND native_tag_count > 0 THEN 1 ELSE 0 END) AS audio_native_tagged,
    SUM(CASE WHEN is_audio = 1 AND native_tag_count = 0 AND foreign_tag_count > 0 THEN 1 ELSE 0 END) AS audio_foreign_only,
    SUM(CASE WHEN is_audio = 1 AND total_tag_count = 0 THEN 1 ELSE 0 END) AS audio_untagged,
    SUM(file_size) AS total_bytes
FROM files
GROUP BY dir_path
ORDER BY dir_path;
"""


def catalog_directory(
    music_dir: Path,
    db_path: Path,
    only_dirs: list[Path] | None = None,
) -> None:
    music_dir = music_dir.expanduser().resolve()
    db_path = db_path.expanduser().resolve()

    if not music_dir.is_dir():
        raise SystemExit(f"Error: music directory does not exist: {music_dir}")

    # Validate optional scoped target subdirectories strictly inside music_dir
    scan_roots: list[Path] = [music_dir]
    if only_dirs:
        scan_roots = []
        seen_roots: set[Path] = set()
        for raw_d in only_dirs:
            cand = raw_d.expanduser()
            target = cand.resolve() if cand.is_absolute() else (music_dir / cand).resolve()
            if not target.is_dir():
                raise SystemExit(f"Error: --only-dir directory does not exist: {target}")
            if not target.is_relative_to(music_dir):
                raise SystemExit(
                    f"Error: --only-dir ({target}) must be inside --music-dir ({music_dir})"
                )
            if target not in seen_roots:
                seen_roots.add(target)
                scan_roots.append(target)

    # Safety check: never write the database inside the read-only music directory
    try:
        db_path.relative_to(music_dir)
        raise SystemExit(f"Refusing to create database inside music directory: {db_path}")
    except ValueError:
        pass

    db_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_db = db_path.with_name(db_path.name + ".tmp")
    for p in (tmp_db, Path(str(tmp_db) + "-wal"), Path(str(tmp_db) + "-shm")):
        if p.exists():
            p.unlink()

    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    t0 = time.monotonic()

    conn = sqlite3.connect(str(tmp_db))
    conn.executescript(SCHEMA_SQL)
    cur = conn.cursor()

    cur.execute(
        "INSERT INTO scan_runs (started_at, root_dir, mutagen_version, script_version) VALUES (?, ?, ?, ?)",
        (started_at, str(music_dir), mutagen.version_string, SCRIPT_VERSION),
    )
    run_id = cur.lastrowid

    # Collect all file paths in deterministic sorted order (strictly read-only walk)
    all_file_paths: list[str] = []
    seen_files: set[str] = set()
    for scan_root in sorted(scan_roots):
        for root, dirs, filenames in os.walk(str(scan_root), followlinks=False):
            dirs.sort()
            filenames.sort()
            for fn in filenames:
                ap = os.path.join(root, fn)
                if ap not in seen_files:
                    seen_files.add(ap)
                    all_file_paths.append(ap)

    total_files = 0
    audio_files = 0
    non_audio_files = 0
    appledouble_files = 0
    error_files = 0
    total_tag_rows = 0
    total_pictures = 0

    insert_file_sql = """
        INSERT INTO files (
            abs_path, rel_path, dir_path, top_dir, filename, extension,
            file_size, mtime_ns, mtime_iso, is_symlink, is_hidden, is_appledouble,
            file_category, is_audio, audio_format, codec, duration_sec,
            sample_rate, bits_per_sample, channels, bitrate, total_samples,
            md5_signature, tag_containers, vendor_string,
            native_tag_count, foreign_tag_count, total_tag_count,
            embedded_picture_count, image_width, image_height,
            parse_status, parse_error
        ) VALUES (
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?
        )
    """
    insert_tag_sql = """
        INSERT INTO file_tags (
            file_id, tag_source, is_foreign, tag_order, raw_key,
            frame_id, sub_key, normalized_key, value_index,
            value_text, value_type, extra_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    insert_pic_sql = """
        INSERT INTO embedded_pictures (
            file_id, source, is_foreign, pic_index, mime_type,
            picture_type, picture_type_name, description,
            width, height, color_depth, byte_size, sha256
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    insert_app_sql = """
        INSERT INTO flac_application_blocks (
            file_id, block_index, app_id, sub_chunk_id, list_type, byte_size, parsed_as
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
    """

    root_str = str(music_dir)
    for abs_path in all_file_paths:
        total_files += 1
        rel_path = os.path.relpath(abs_path, root_str)
        dir_path = os.path.dirname(rel_path) or "."
        top_dir = rel_path.split(os.sep, 1)[0] if os.sep in rel_path else "."
        filename = os.path.basename(abs_path)
        _, raw_ext = os.path.splitext(filename)
        ext = raw_ext[1:].lower() if raw_ext.startswith(".") else ""

        st = os.lstat(abs_path)
        is_symlink = 1 if os.path.islink(abs_path) else 0
        file_size = st.st_size
        mtime_ns = st.st_mtime_ns
        mtime_iso = dt.datetime.fromtimestamp(st.st_mtime, tz=dt.timezone.utc).isoformat()

        file_category, is_appledouble, is_hidden = classify_file(filename, ext, file_size)
        is_audio = 1 if file_category == "audio" else 0

        if is_appledouble:
            appledouble_files += 1
            non_audio_files += 1
            parsed = None
            img_w, img_h = None, None
            parse_status = "skipped_appledouble"
            parse_error = None
        elif is_audio:
            audio_files += 1
            parsed = parse_audio_file(abs_path)
            img_w, img_h = None, None
            parse_status = parsed["parse_status"]
            parse_error = parsed["parse_error"]
            if parse_status == "error":
                error_files += 1
        else:
            non_audio_files += 1
            parsed = None
            if file_category == "image":
                img_w, img_h = read_image_file_dimensions(abs_path)
            else:
                img_w, img_h = None, None
            parse_status = "skipped_non_audio"
            parse_error = None

        tags = parsed["tags"] if parsed else []
        pics = parsed["pictures"] if parsed else []
        app_blocks = parsed["flac_app_blocks"] if parsed else []

        native_tag_count = sum(1 for t in tags if t["is_foreign"] == 0)
        foreign_tag_count = sum(1 for t in tags if t["is_foreign"] == 1)
        total_tag_count = len(tags)
        pic_count = len(pics)

        cur.execute(
            insert_file_sql,
            (
                abs_path,
                rel_path,
                dir_path,
                top_dir,
                filename,
                ext,
                file_size,
                mtime_ns,
                mtime_iso,
                is_symlink,
                1 if is_hidden else 0,
                1 if is_appledouble else 0,
                file_category,
                is_audio,
                parsed["audio_format"] if parsed else None,
                parsed["codec"] if parsed else None,
                parsed["duration_sec"] if parsed else None,
                parsed["sample_rate"] if parsed else None,
                parsed["bits_per_sample"] if parsed else None,
                parsed["channels"] if parsed else None,
                parsed["bitrate"] if parsed else None,
                parsed["total_samples"] if parsed else None,
                parsed["md5_signature"] if parsed else None,
                json.dumps(parsed["tag_containers"], ensure_ascii=False) if parsed else "[]",
                parsed["vendor_string"] if parsed else None,
                native_tag_count,
                foreign_tag_count,
                total_tag_count,
                pic_count,
                img_w,
                img_h,
                parse_status,
                parse_error,
            ),
        )
        file_id = cur.lastrowid

        if tags:
            cur.executemany(
                insert_tag_sql,
                [
                    (
                        file_id,
                        t["tag_source"],
                        t["is_foreign"],
                        t["tag_order"],
                        t["raw_key"],
                        t["frame_id"],
                        t["sub_key"],
                        t["normalized_key"],
                        t["value_index"],
                        t["value_text"],
                        t["value_type"],
                        t["extra_json"],
                    )
                    for t in tags
                ],
            )
            total_tag_rows += len(tags)

        if pics:
            cur.executemany(
                insert_pic_sql,
                [
                    (
                        file_id,
                        p["source"],
                        p["is_foreign"],
                        p["pic_index"],
                        p["mime_type"],
                        p["picture_type"],
                        p["picture_type_name"],
                        p["description"],
                        p["width"],
                        p["height"],
                        p["color_depth"],
                        p["byte_size"],
                        p["sha256"],
                    )
                    for p in pics
                ],
            )
            total_pictures += len(pics)

        if app_blocks:
            cur.executemany(
                insert_app_sql,
                [
                    (
                        file_id,
                        b["block_index"],
                        b["app_id"],
                        b["sub_chunk_id"],
                        b["list_type"],
                        b["byte_size"],
                        b["parsed_as"],
                    )
                    for b in app_blocks
                ],
            )

        if total_files % 1000 == 0:
            conn.commit()
            print(f"Processed {total_files}/{len(all_file_paths)} files...", flush=True)

    elapsed = time.monotonic() - t0
    finished_at = dt.datetime.now(dt.timezone.utc).isoformat()
    cur.execute(
        """
        UPDATE scan_runs
        SET finished_at = ?, total_files = ?, audio_files = ?, non_audio_files = ?,
            appledouble_files = ?, error_files = ?, total_tag_rows = ?,
            total_embedded_pictures = ?, elapsed_sec = ?
        WHERE id = ?
        """,
        (
            finished_at,
            total_files,
            audio_files,
            non_audio_files,
            appledouble_files,
            error_files,
            total_tag_rows,
            total_pictures,
            round(elapsed, 3),
            run_id,
        ),
    )
    conn.commit()
    conn.execute("ANALYZE;")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    conn.execute("PRAGMA journal_mode = DELETE;")
    conn.close()

    # Clean any lingering wal/shm for tmp_db and atomically swap into db_path
    for suffix in ("-wal", "-shm"):
        p = Path(str(tmp_db) + suffix)
        if p.exists():
            p.unlink()
    os.replace(tmp_db, db_path)

    print(
        f"Done in {elapsed:.2f}s: {total_files} files "
        f"({audio_files} audio, {non_audio_files} non-audio incl. {appledouble_files} AppleDouble), "
        f"{total_tag_rows} tag rows, {total_pictures} embedded pictures, {error_files} errors -> {db_path}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only music library cataloger to SQLite.")
    parser.add_argument(
        "--music-dir",
        type=Path,
        default=Path(os.path.expanduser("~/Music")),
        help="Root music directory to scan (strictly read-only). Default: ~/Music",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(__file__).resolve().parent / "music_catalog.db",
        help="Output SQLite database path. Default: ./music_catalog.db",
    )
    parser.add_argument(
        "--only-dir",
        action="append",
        type=Path,
        default=None,
        help="Optional subdirectory inside --music-dir to scan (repeatable; preserves paths relative to --music-dir).",
    )
    args = parser.parse_args()
    catalog_directory(args.music_dir, args.db, only_dirs=args.only_dir)


if __name__ == "__main__":
    main()
