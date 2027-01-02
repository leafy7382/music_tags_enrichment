"""Shared audio safety, tagging, cover-art, multi-value artist, and metadata hygiene primitives.

Top-level imports are strictly Python stdlib-only so pure-Python scripts can import
text, artist, image, and verification helpers without requiring `mutagen` at import time.
Mutagen modules are imported lazily inside container-specific functions.
"""

from __future__ import annotations

import hashlib
import re
import struct
import subprocess
import sys
import unicodedata
from pathlib import Path
from typing import Any

NEVER_SPLIT: frozenset[str] = frozenset({
    "伍佰 & China Blue",
    "Gerry Mulligan – Paul Desmond Quartet",
    "Louis Armstrong & His All Stars",
    "Louis Armstrong's Orchestra And Chorus",
    "Vincent Genvrin, E.F. Walcker Organ of the Riga Cathedral (Latvia)",
})

MULTI_VALUE_SPLIT_KEYS: frozenset[str] = frozenset({
    "ALBUMARTIST",
    "ARTIST",
    "ARTISTS",
    "COMPOSER",
    "CONDUCTOR",
    "GENRE",
    "RELEASETYPE",
    "ISRC",
    "MUSICBRAINZ_ARTISTID",
    "MUSICBRAINZ_ALBUMARTISTID",
    "LABEL",
    "CATALOGNUMBER",
    "PRODUCER",
    "ENGINEER",
    "ARRANGER",
})

_CATALOG_PLACEHOLDERS: frozenset[str] = frozenset({
    "[none]",
    "none",
    "n/a",
    "null",
    "unknown",
})

_GENRE_PLACEHOLDERS: frozenset[str] = frozenset({
    "other",
    "miscellaneous",
    "sound",
    "unknown",
    "none",
    "[none]",
})

_GENRE_MAP: dict[str, str] = {
    "classique": "Classical",
    "musiques du monde": "World",
    "bandes originales de films": "Soundtrack",
    "ロック": "Rock",
    "j-pop": "J-Pop",
    "jazz vocal": "Vocal Jazz",
}

_ENTITY_CANONICAL_MAP: dict[str, str] = {
    "Maria-João Pires": "Maria João Pires",
}

_LABEL_CANONICAL_MAP: dict[str, str] = {
    "denon": "Denon",
    "b-gram": "B-Gram Records",
    "b-gram records": "B-Gram Records",
    "impulse!": "Impulse!",
}

_PAREN_ROLE_RE = re.compile(
    r"^(.+?)\s*\(\s*(producer|engineer|arranger)\s*\)$",
    re.IGNORECASE,
)
_PREFIX_ROLE_RE = re.compile(
    r"^(producer|engineer|arranger)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_DATE_YMD_RE = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})$")
_DATE_YM_RE = re.compile(r"^(\d{4})-(\d{1,2})$")
_DATE_Y_RE = re.compile(r"^(\d{4})$")


def sha256_bytes(data: bytes) -> str:
    """Return lowercase hexadecimal SHA-256 digest of `data`."""
    return hashlib.sha256(data).hexdigest()


def dedup_preserve(items: list[str]) -> list[str]:
    """Strip items, drop empties, and deduplicate case-sensitively while preserving order."""
    out: list[str] = []
    for item in items:
        s = item.strip()
        if s and s not in out:
            out.append(s)
    return out


def clean_unicode_text(text: str) -> str:
    """Normalize text to NFC, replace non-standard spaces/hyphens, collapse whitespace, and trim."""
    out = unicodedata.normalize("NFC", text)
    for ch in ("\xa0", "\u3000", "\r", "\n", "\t"):
        out = out.replace(ch, " ")
    out = out.replace("\u2010", "-").replace("\u2011", "-")
    out = re.sub(r"\s+", " ", out)
    out = re.sub(r"\s+\)", ")", out)
    return out.strip()


def split_multivalue_artists(
    raw_values: list[str] | str,
    *,
    allow_slash: bool = True,
    never_split: frozenset[str] = NEVER_SPLIT,
) -> list[str]:
    """Split `; ` (and optionally ` / `) artist strings into a deduplicated list, honoring `never_split`."""
    items = [raw_values] if isinstance(raw_values, str) else list(raw_values)
    tokens: list[str] = []
    for raw in items:
        s = raw.strip()
        if not s:
            continue
        if s in never_split:
            tokens.append(s)
            continue
        for semi_part in s.split("; "):
            sp = semi_part.strip()
            if not sp:
                continue
            if sp in never_split:
                tokens.append(sp)
            elif allow_slash and " / " in sp:
                for sub in sp.split(" / "):
                    p = sub.strip()
                    if p:
                        tokens.append(p)
            else:
                tokens.append(sp)
    return dedup_preserve(tokens)


def separate_production_credits(
    artist_values: list[str],
) -> tuple[list[str], dict[str, list[str]]]:
    """Separate role-tagged production credits from performer names.

    If all entries resolve to production credits, preserve the original non-empty
    artist list unchanged and return empty credits so ARTIST is never cleared.
    """
    original = dedup_preserve([str(v) for v in artist_values])
    if not original:
        return [], {}

    performers: list[str] = []
    credits_by_role: dict[str, list[str]] = {}

    for entry in original:
        m_paren = _PAREN_ROLE_RE.match(entry)
        m_prefix = _PREFIX_ROLE_RE.match(entry) if not m_paren else None
        if m_paren:
            name = m_paren.group(1).strip()
            role = m_paren.group(2).upper()
            if name:
                credits_by_role.setdefault(role, []).append(name)
                continue
        elif m_prefix:
            role = m_prefix.group(1).upper()
            name = m_prefix.group(2).strip()
            if name:
                credits_by_role.setdefault(role, []).append(name)
                continue
        performers.append(entry)

    performers = dedup_preserve(performers)
    if not performers:
        return original, {}

    deduped_credits = {
        role: dedup_preserve(names)
        for role, names in credits_by_role.items()
        if dedup_preserve(names)
    }
    return performers, deduped_credits


def sanitize_catalognumber(val: str | None) -> str | None:
    """Clean a catalog number string, returning `None` for empty or placeholder values."""
    if val is None:
        return None
    s = clean_unicode_text(str(val))
    if not s or s.casefold() in _CATALOG_PLACEHOLDERS:
        return None
    return s


def sanitize_barcode(val: str | None) -> str | None:
    """Strip whitespace and hyphens from a barcode and validate length in {8, 12, 13, 14} ASCII digits."""
    if val is None:
        return None
    s = re.sub(r"[\s-]+", "", str(val).strip())
    if len(s) in (8, 12, 13, 14) and s.isascii() and s.isdigit():
        return s
    return None


def _parse_single_iso_date(part: str) -> tuple[int, str] | None:
    """Parse one date token into `(specificity, normalized_iso_str)` or `None` if invalid."""
    m = _DATE_YMD_RE.match(part)
    if m:
        y, p2, p3 = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y <= 0:
            return None
        if 13 <= p2 <= 31 and 1 <= p3 <= 12:
            month, day = p3, p2
        else:
            month, day = p2, p3
        if 1 <= month <= 12 and 1 <= day <= 31:
            return 3, f"{y:04d}-{month:02d}-{day:02d}"
        return None

    m = _DATE_YM_RE.match(part)
    if m:
        y, month = int(m.group(1)), int(m.group(2))
        if y > 0 and 1 <= month <= 12:
            return 2, f"{y:04d}-{month:02d}"
        return None

    m = _DATE_Y_RE.match(part)
    if m:
        y = int(m.group(1))
        if y > 0:
            return 1, f"{y:04d}"
        return None

    return None


def sanitize_date(val: str | None) -> str | None:
    """Normalize ISO dates, select the most specific `;`-separated date, and fix swapped `YYYY-DD-MM`."""
    if val is None:
        return None
    s = clean_unicode_text(str(val))
    if not s:
        return None

    best_spec = -1
    best_date: str | None = None
    for raw_part in s.split(";"):
        part = raw_part.strip()
        if not part:
            continue
        parsed = _parse_single_iso_date(part)
        if parsed is not None:
            spec, iso_str = parsed
            if spec > best_spec:
                best_spec = spec
                best_date = iso_str
    return best_date


def normalize_genre(val: str | None) -> str | None:
    """Standardize genre names, drop placeholders, and handle `; `-separated multi-genre strings."""
    if val is None:
        return None
    s = clean_unicode_text(str(val))
    if not s:
        return None

    out: list[str] = []
    for raw_part in s.split(";"):
        part = clean_unicode_text(raw_part)
        if not part:
            continue
        folded = part.casefold()
        if folded in _GENRE_PLACEHOLDERS:
            continue
        mapped = _GENRE_MAP.get(folded, part)
        if mapped not in out:
            out.append(mapped)

    return "; ".join(out) if out else None


def canonicalize_entity_name(val: str) -> str:
    """Normalize Unicode and apply known artist/entity canonicalization."""
    cleaned = clean_unicode_text(val)
    return _ENTITY_CANONICAL_MAP.get(cleaned, cleaned)


def canonicalize_label_name(val: str) -> str:
    """Normalize Unicode and apply case/variant canonicalization for record labels."""
    cleaned = clean_unicode_text(val)
    return _LABEL_CANONICAL_MAP.get(cleaned.casefold(), cleaned)


def parse_image_dimensions(data: bytes) -> tuple[int | None, int | None]:
    """Read `(width, height)` from PNG, GIF, or JPEG bytes without external libraries."""
    if len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return int(w), int(h)
    if len(data) >= 10 and data[:6] in (b"GIF87a", b"GIF89a"):
        w, h = struct.unpack("<HH", data[6:10])
        return int(w), int(h)
    if len(data) >= 4 and data[:2] == b"\xff\xd8":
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
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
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


def get_jpeg_dimensions(data: bytes) -> tuple[int, int]:
    """Return `(width, height)` for JPEG bytes, or `(0, 0)` if unavailable."""
    if len(data) >= 2 and data[:2] == b"\xff\xd8":
        w, h = parse_image_dimensions(data)
        if w is not None and h is not None:
            return w, h
    return 0, 0


def make_jpeg_picture(
    jpeg_bytes: bytes,
    desc: str = "Front Cover",
    pic_type: int = 3,
) -> Any:
    """Build a `mutagen.flac.Picture` instance from raw JPEG bytes."""
    from mutagen.flac import Picture

    w, h = get_jpeg_dimensions(jpeg_bytes)
    pic = Picture()
    pic.type = pic_type
    pic.mime = "image/jpeg"
    pic.desc = desc
    pic.width = w
    pic.height = h
    pic.depth = 24
    pic.data = jpeg_bytes
    return pic


def dsf_audio_fingerprint(path: Path) -> dict[str, Any]:
    """Hash the DSD audio payload (fmt + data chunks) in 1 MiB chunks and return header metrics."""
    actual_size = path.stat().st_size
    with path.open("rb") as fh:
        hdr = fh.read(28)
        if len(hdr) != 28 or hdr[:4] != b"DSD ":
            raise ValueError(f"Invalid DSF header in {path}")
        chunk_size, file_size, meta_offset = struct.unpack("<QQQ", hdr[4:28])
        if chunk_size != 28:
            raise ValueError(f"Unexpected DSF DSD chunk size in {path}: {chunk_size}")
        if meta_offset == 0:
            audio_end = file_size
            if audio_end <= 28 or audio_end > actual_size:
                raise ValueError(
                    f"Unexpected DSF file_size in {path}: file_size={file_size}, actual={actual_size}"
                )
        else:
            if not (28 < meta_offset <= file_size) or file_size > actual_size:
                raise ValueError(
                    f"Unexpected DSF offsets in {path}: file_size={file_size}, "
                    f"meta_offset={meta_offset}, actual={actual_size}"
                )
            audio_end = meta_offset

        remaining = audio_end - 28
        h = hashlib.sha256()
        buf_size = 1024 * 1024
        while remaining > 0:
            chunk = fh.read(min(buf_size, remaining))
            if not chunk:
                raise EOFError(f"Unexpected EOF hashing DSD payload of {path}")
            h.update(chunk)
            remaining -= len(chunk)

    return {
        "chunk_size": chunk_size,
        "file_size": file_size,
        "meta_offset": meta_offset,
        "audio_bytes": audio_end - 28,
        "audio_sha256": h.hexdigest(),
    }


def roon_stop_hint() -> str:
    """How to stop Roon's library server on this platform."""
    if sys.platform == "darwin":
        return "quit Roon and Roon Server, including the menu bar icon"
    return "`sudo systemctl stop roonserver`"


def roon_start_hint() -> str:
    """How to start Roon's library server again on this platform."""
    if sys.platform == "darwin":
        return "reopen Roon or Roon Server"
    return "`sudo systemctl start roonserver`"


def verify_flac_stream(path: Path) -> bool:
    """Run `flac -t --silent` and return `True` if the FLAC stream and MD5 verify cleanly."""
    res = subprocess.run(
        ["flac", "-t", "--silent", str(path)],
        capture_output=True,
        text=True,
        check=False,
    )
    return res.returncode == 0


def decoded_pcm_md5(path: Path) -> str:
    """Compute MD5 of the decoded first audio stream via ffmpeg (`-map 0:a:0 -f md5 -`)."""
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:a:0", "-f", "md5", "-"]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    for line in res.stdout.splitlines():
        if line.startswith("MD5="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError(f"Could not extract PCM MD5 from ffmpeg output for {path}: {res.stdout} {res.stderr}")


def canonicalize_and_update_flac(
    audio: Any,
    updates: dict[str, list[str]] | None = None,
    delete_keys: set[str] | None = None,
    *,
    move_year_to_originaldate: bool = False,
) -> tuple[dict[str, list[str]], int]:
    """Canonicalize Vorbis keys to uppercase, apply updates/deletes, and return `(merged, change_count)`."""
    merged: dict[str, list[str]] = {}
    had_non_upper = False
    for raw_k, val in list(audio.tags or []):
        uk = raw_k.upper()
        if raw_k != uk:
            had_non_upper = True
        merged.setdefault(uk, [])
        if val not in merged[uk]:
            merged[uk].append(val)

    before = {k: list(v) for k, v in merged.items()}

    updates_upper = {k.upper(): list(v) for k, v in (updates or {}).items()}
    if (
        move_year_to_originaldate
        and "YEAR" in merged
        and "ORIGINALDATE" not in merged
        and "ORIGINALDATE" not in updates_upper
    ):
        yr = merged["YEAR"][0].strip()
        if yr and re.match(r"^\d{4}", yr):
            merged["ORIGINALDATE"] = [yr]

    for dk in (delete_keys or set()):
        merged.pop(dk.upper(), None)

    for uk, vals in updates_upper.items():
        if not vals:
            merged.pop(uk, None)
        else:
            merged[uk] = list(vals)

    changes = 1 if had_non_upper else 0
    for k in set(before.keys()) | set(merged.keys()):
        if before.get(k) != merged.get(k):
            changes += 1
    return merged, changes


def write_canonical_vorbis(audio: Any, merged: dict[str, list[str]]) -> None:
    """Clear Vorbis comments on `audio` and write `merged` keys in sorted uppercase order."""
    if audio.tags is None:
        audio.add_tags()
    audio.tags.clear()
    for k in sorted(merged.keys()):
        vals = [v for v in merged[k] if v is not None]
        if vals:
            audio.tags[k.upper()] = vals


def snapshot_flac(path: Path) -> dict[str, Any]:
    """Capture a JSON-safe snapshot of a FLAC file's audio MD5, tags, covers, and APP blocks."""
    from mutagen.flac import FLAC

    fl = FLAC(path)
    st = path.stat()
    return {
        "path": str(path),
        "format": "FLAC",
        "file_size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "audio_md5": f"{fl.info.md5_signature:032x}",
        "total_samples": fl.info.total_samples,
        "sample_rate": fl.info.sample_rate,
        "channels": fl.info.channels,
        "bits_per_sample": fl.info.bits_per_sample,
        "raw_tags": [[k, v] for k, v in list(fl.tags or [])],
        "tags": {k: list(v) for k, v in (fl.tags.items() if fl.tags else [])},
        "picture_count": len(fl.pictures),
        "picture_shas": [sha256_bytes(bytes(p.data)) for p in fl.pictures],
        "app_blocks": [
            {"app_id": bytes(b.data)[:4].decode("latin-1", errors="replace"), "size": len(b.data)}
            for b in fl.metadata_blocks
            if b.code == 2
        ],
    }


def id3_text(tags: Any, frame_id: str) -> list[str]:
    """Extract string list from an ID3 text/TXXX frame, returning `[]` if missing."""
    frame = tags.get(frame_id) if tags else None
    if frame is None or not hasattr(frame, "text"):
        return []
    return [str(x) for x in frame.text]


def set_id3_frame(
    tags: Any,
    frame_id: str,
    values: list[str] | str | None,
    *,
    txxx_desc: str | None = None,
) -> None:
    """Write an ID3v2.4 UTF-8 frame (`str` or `list[str]`), or delete on `None`/empty."""
    from mutagen.id3 import TXXX, WXXX, Encoding, Frames, TextFrame

    if values is None:
        vals: list[str] = []
    elif isinstance(values, str):
        vals = [values] if values != "" else []
    else:
        vals = [str(v) for v in values if v is not None and str(v) != ""]

    if frame_id == "TXXX" or frame_id.startswith("TXXX:"):
        desc = txxx_desc if txxx_desc is not None else (
            frame_id.split(":", 1)[1] if ":" in frame_id else ""
        )
        key = f"TXXX:{desc}"
        tags.delall(key)
        if vals:
            tags.add(TXXX(encoding=Encoding.UTF8, desc=desc, text=vals))
        return

    if frame_id == "WXXX" or frame_id.startswith("WXXX:"):
        desc = txxx_desc if txxx_desc is not None else (
            frame_id.split(":", 1)[1] if ":" in frame_id else ""
        )
        key = f"WXXX:{desc}"
        tags.delall(key)
        if vals:
            tags.add(WXXX(encoding=Encoding.UTF8, desc=desc, url=vals[0]))
        return

    cls = Frames.get(frame_id)
    if (
        cls is None
        or not issubclass(cls, TextFrame)
        or [spec.name for spec in getattr(cls, "_framespec", ())] != ["encoding", "text"]
    ):
        raise ValueError(f"Unsupported ID3 text frame: {frame_id}")

    tags.delall(frame_id)
    if vals:
        tags.add(cls(encoding=Encoding.UTF8, text=vals))


def snapshot_id3(tags: Any) -> dict[str, Any]:
    """Capture a JSON-safe snapshot of ID3 frames without dumping raw binary APIC bytes."""
    out: dict[str, Any] = {}
    if not tags:
        return out
    for k, v in sorted(tags.items()):
        if k.startswith("APIC"):
            raw = bytes(v.data)
            out[k] = {
                "type": int(v.type),
                "mime": v.mime,
                "desc": v.desc,
                "size": len(raw),
                "sha256": sha256_bytes(raw),
            }
        elif hasattr(v, "url"):
            out[k] = {"desc": getattr(v, "desc", ""), "url": v.url}
        elif hasattr(v, "text"):
            out[k] = {
                "encoding": int(getattr(v, "encoding", -1)),
                "desc": getattr(v, "desc", None),
                "text": [str(x) for x in v.text],
            }
        elif hasattr(v, "data") and isinstance(v.data, (bytes, bytearray)):
            raw = bytes(v.data)
            out[k] = {
                "owner": getattr(v, "owner", None),
                "size": len(raw),
                "sha256": sha256_bytes(raw),
            }
        else:
            out[k] = repr(v)
    return out


def snapshot_dsf(path: Path) -> dict[str, Any]:
    """Capture a JSON-safe snapshot of a DSF file's DSD audio fingerprint, APIC hashes, and ID3 tags."""
    from mutagen.dsf import DSF

    dsf = DSF(path)
    st = path.stat()
    fp = dsf_audio_fingerprint(path)
    return {
        "path": str(path),
        "format": "DSF",
        "file_size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sample_rate": getattr(dsf.info, "sample_rate", None),
        "channels": getattr(dsf.info, "channels", None),
        "bits_per_sample": getattr(dsf.info, "bits_per_sample", None),
        "length": getattr(dsf.info, "length", None),
        "id3_version": list(dsf.tags.version) if dsf.tags else None,
        "dsd_audio": fp,
        "apic_shas": (
            [sha256_bytes(bytes(f.data)) for f in dsf.tags.getall("APIC")]
            if dsf.tags
            else []
        ),
        "tags": snapshot_id3(dsf.tags),
    }


def snapshot_mp4(path: Path) -> dict[str, Any]:
    """Capture a JSON-safe snapshot of an MP4/M4A file's stream info, cover hashes, and atoms."""
    from mutagen.mp4 import MP4, MP4FreeForm

    mp4 = MP4(path)
    st = path.stat()
    tags_out: dict[str, Any] = {}
    covrs = mp4.tags.get("covr", []) if mp4.tags else []
    if mp4.tags:
        for k, v in sorted(mp4.tags.items()):
            if k == "covr":
                continue
            if isinstance(v, list):
                tags_out[k] = [
                    bytes(x).decode("utf-8", errors="replace")
                    if isinstance(x, MP4FreeForm)
                    else (list(x) if isinstance(x, tuple) else x)
                    for x in v
                ]
            else:
                tags_out[k] = repr(v)

    return {
        "path": str(path),
        "format": "MP4",
        "file_size": st.st_size,
        "mtime_ns": st.st_mtime_ns,
        "sample_rate": getattr(mp4.info, "sample_rate", None),
        "channels": getattr(mp4.info, "channels", None),
        "length": getattr(mp4.info, "length", None),
        "codec": getattr(mp4.info, "codec", None),
        "cover_count": len(covrs),
        "cover_shas": [sha256_bytes(bytes(c)) for c in covrs],
        "tags": tags_out,
    }
