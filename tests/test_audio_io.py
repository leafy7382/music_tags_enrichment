"""Unit and synthetic-media tests for audio_io.py."""

from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import audio_io

REPO_ROOT = Path(__file__).resolve().parent.parent


def _minimal_jpeg(width: int = 320, height: int = 240) -> bytes:
    """Construct minimal valid JPEG bytes containing SOI, APP0, SOF0, and EOI."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _minimal_png(width: int = 640, height: int = 480) -> bytes:
    """Construct minimal PNG signature + IHDR chunk."""
    ihdr_data = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    ihdr = struct.pack(">I", len(ihdr_data)) + b"IHDR" + ihdr_data + b"\x00\x00\x00\x00"
    return b"\x89PNG\r\n\x1a\n" + ihdr


def _build_synthetic_dsf(path: Path, *, with_id3: bool = True) -> bytes:
    """Create a minimal valid DSF file and return the raw DSD audio payload (fmt + data)."""
    block_size = 4096
    channels = 2
    audio_bytes = b"\x69\x96" * block_size  # 8192 bytes (1 block per channel)
    sample_count = (len(audio_bytes) // channels) * 8

    fmt_body = struct.pack(
        "<IIIIIIQII",
        1,          # format_version
        0,          # format_id (DSD raw)
        2,          # channel_type (stereo)
        channels,   # channel_num
        2822400,    # sampling_frequency (DSD64)
        1,          # bits_per_sample
        sample_count,
        block_size,
        0,          # reserved
    )
    fmt_chunk = b"fmt " + struct.pack("<Q", 12 + len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<Q", 12 + len(audio_bytes)) + audio_bytes
    payload = fmt_chunk + data_chunk

    file_size = 28 + len(payload)
    hdr = b"DSD " + struct.pack("<QQQ", 28, file_size, 0)
    path.write_bytes(hdr + payload)

    if with_id3:
        from mutagen.dsf import DSF
        from mutagen.id3 import TIT2, Encoding

        d = DSF(path)
        d.add_tags()
        d.tags.add(TIT2(encoding=Encoding.UTF8, text=["DSF Test Track"]))
        d.save(v2_version=4)

    return payload


class TestStdlibImport(unittest.TestCase):
    def test_stdlib_only_isolated_import(self) -> None:
        cmd = [
            "/usr/bin/python3",
            "-I",
            "-c",
            (
                "import sys; "
                f"sys.path.insert(0, {str(REPO_ROOT)!r}); "
                "import audio_io; "
                "assert audio_io.sanitize_date('2005-15-10') == '2005-10-15'"
            ),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        self.assertEqual(
            res.returncode,
            0,
            f"Isolated stdlib import failed: stdout={res.stdout!r}, stderr={res.stderr!r}",
        )


class TestPurePythonHelpers(unittest.TestCase):
    def test_constants(self) -> None:
        self.assertIn("伍佰 & China Blue", audio_io.NEVER_SPLIT)
        self.assertIn("ARTIST", audio_io.MULTI_VALUE_SPLIT_KEYS)
        self.assertIn("CATALOGNUMBER", audio_io.MULTI_VALUE_SPLIT_KEYS)

    def test_sha256_bytes(self) -> None:
        self.assertEqual(
            audio_io.sha256_bytes(b"abc"),
            "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
        )

    def test_dedup_preserve(self) -> None:
        self.assertEqual(
            audio_io.dedup_preserve(["  Alice ", "", "Bob", "Alice", "bob", "  "]),
            ["Alice", "Bob", "bob"],
        )

    def test_clean_unicode_text(self) -> None:
        raw = "Cafe\u0301\xa0Live\u30002020\u20102021\u2011Mix\r\n\t(Remaster   )"
        self.assertEqual(audio_io.clean_unicode_text(raw), "Café Live 2020-2021-Mix (Remaster)")

    def test_split_multivalue_artists(self) -> None:
        self.assertEqual(
            audio_io.split_multivalue_artists("伍佰 & China Blue; Miles Davis / John Coltrane"),
            ["伍佰 & China Blue", "Miles Davis", "John Coltrane"],
        )
        self.assertEqual(
            audio_io.split_multivalue_artists("伍佰 & China Blue"),
            ["伍佰 & China Blue"],
        )
        self.assertEqual(
            audio_io.split_multivalue_artists("AC/DC; Miles Davis / John Coltrane", allow_slash=False),
            ["AC/DC", "Miles Davis / John Coltrane"],
        )
        self.assertEqual(
            audio_io.split_multivalue_artists(["AC/DC", "Alice / Bob", "Alice"]),
            ["AC/DC", "Alice", "Bob"],
        )
        custom = frozenset({"Duo / Act"})
        self.assertEqual(
            audio_io.split_multivalue_artists("Duo / Act; Solo", never_split=custom),
            ["Duo / Act", "Solo"],
        )

    def test_separate_production_credits(self) -> None:
        artists, credits = audio_io.separate_production_credits([
            "Alice",
            "Bob (producer)",
            "Producer: Carol",
            "Dave (ENGINEER)",
            "Engineer: Eve",
            "Frank (Arranger)",
            "arranger: Grace",
            "Alice",
        ])
        self.assertEqual(artists, ["Alice"])
        self.assertEqual(
            credits,
            {
                "PRODUCER": ["Bob", "Carol"],
                "ENGINEER": ["Dave", "Eve"],
                "ARRANGER": ["Frank", "Grace"],
            },
        )
        # Never empty out ARTIST if every entry is a production credit
        all_credits = ["Bob (producer)", "Dave (engineer)"]
        artists2, credits2 = audio_io.separate_production_credits(all_credits)
        self.assertEqual(artists2, all_credits)
        self.assertEqual(credits2, {})
        self.assertEqual(audio_io.separate_production_credits([]), ([], {}))

    def test_sanitize_catalognumber(self) -> None:
        for placeholder in (None, "", "  ", "[none]", "NONE", "n/a", "Null", "Unknown"):
            self.assertIsNone(audio_io.sanitize_catalognumber(placeholder))
        self.assertEqual(audio_io.sanitize_catalognumber("  ABC\u2010123\xa0 "), "ABC-123")

    def test_sanitize_barcode(self) -> None:
        self.assertEqual(audio_io.sanitize_barcode(" 0 12345-67890 5 "), "012345678905")
        self.assertEqual(audio_io.sanitize_barcode("4988-002-12345-6"), "4988002123456")
        self.assertEqual(audio_io.sanitize_barcode("12345678"), "12345678")
        self.assertEqual(audio_io.sanitize_barcode("12345678901234"), "12345678901234")
        for bad in (None, "", "1234567", "123456789", "123456789012A", "١٢٣٤٥٦٧٨"):
            self.assertIsNone(audio_io.sanitize_barcode(bad))

    def test_sanitize_date(self) -> None:
        self.assertEqual(audio_io.sanitize_date("2005-15-10"), "2005-10-15")
        self.assertEqual(audio_io.sanitize_date("1994; 1998-10-12"), "1998-10-12")
        self.assertEqual(audio_io.sanitize_date("2020-3; 2019"), "2020-03")
        self.assertEqual(audio_io.sanitize_date("1999"), "1999")
        for bad in (None, "", "2020-13-15", "2020-02-32", "2020-00-10", "2020-13", "0000", "unknown"):
            self.assertIsNone(audio_io.sanitize_date(bad))

    def test_normalize_genre(self) -> None:
        self.assertEqual(audio_io.normalize_genre("Classique"), "Classical")
        self.assertEqual(audio_io.normalize_genre("ロック"), "Rock")
        self.assertEqual(audio_io.normalize_genre("J-pop"), "J-Pop")
        self.assertEqual(audio_io.normalize_genre("Jazz vocal"), "Vocal Jazz")
        self.assertIsNone(audio_io.normalize_genre("Other"))
        self.assertIsNone(audio_io.normalize_genre("Other; Unknown; [none]"))
        self.assertEqual(
            audio_io.normalize_genre("Classique; Other; Bandes originales de films; Classical"),
            "Classical; Soundtrack",
        )

    def test_canonicalize_entity_and_label_name(self) -> None:
        self.assertEqual(audio_io.canonicalize_entity_name("Maria-Joa\u0303o Pires"), "Maria João Pires")
        self.assertEqual(audio_io.canonicalize_entity_name("Glenn\xa0Gould"), "Glenn Gould")
        self.assertEqual(audio_io.canonicalize_label_name("DENON"), "Denon")
        self.assertEqual(audio_io.canonicalize_label_name("B-Gram"), "B-Gram Records")
        self.assertEqual(audio_io.canonicalize_label_name("IMPULSE!"), "Impulse!")
        self.assertEqual(audio_io.canonicalize_label_name("impulse!"), "Impulse!")

    def test_image_dimensions(self) -> None:
        jpeg = _minimal_jpeg(512, 384)
        png = _minimal_png(640, 480)
        gif = b"GIF89a" + struct.pack("<HH", 120, 90) + b"\x00\x00\x00"
        self.assertEqual(audio_io.parse_image_dimensions(jpeg), (512, 384))
        self.assertEqual(audio_io.parse_image_dimensions(png), (640, 480))
        self.assertEqual(audio_io.parse_image_dimensions(gif), (120, 90))
        self.assertEqual(audio_io.parse_image_dimensions(b"not-an-image"), (None, None))
        self.assertEqual(audio_io.get_jpeg_dimensions(jpeg), (512, 384))
        self.assertEqual(audio_io.get_jpeg_dimensions(png), (0, 0))
        self.assertEqual(audio_io.get_jpeg_dimensions(b""), (0, 0))


class TestSyntheticMedia(unittest.TestCase):
    def test_flac_pipeline(self) -> None:
        from mutagen.flac import FLAC

        with tempfile.TemporaryDirectory() as tmp:
            flac_path = Path(tmp) / "test.flac"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo",
                    "-t",
                    "0.2",
                    str(flac_path),
                ],
                check=True,
                capture_output=True,
            )

            self.assertTrue(audio_io.verify_flac_stream(flac_path))
            base_md5 = audio_io.decoded_pcm_md5(flac_path)
            self.assertEqual(len(base_md5), 32)

            fl = FLAC(flac_path)
            fl.tags.clear()
            fl.tags["artist"] = ["Alice", "Alice"]
            fl.tags["year"] = ["1999"]
            fl.tags["junk"] = ["remove-me"]

            merged, changes = audio_io.canonicalize_and_update_flac(
                fl,
                updates={"ALBUM": ["Test Album"], "EMPTY_KEY": []},
                delete_keys={"JUNK"},
                move_year_to_originaldate=True,
            )
            self.assertEqual(merged["ARTIST"], ["Alice"])
            self.assertEqual(merged["ORIGINALDATE"], ["1999"])
            self.assertEqual(merged["ALBUM"], ["Test Album"])
            self.assertNotIn("JUNK", merged)
            self.assertNotIn("EMPTY_KEY", merged)
            self.assertGreaterEqual(changes, 3)

            audio_io.write_canonical_vorbis(fl, merged)
            self.assertEqual(
                [k for k, _ in list(fl.tags)],
                ["ALBUM", "ARTIST", "ORIGINALDATE", "YEAR"],
            )

            jpeg_bytes = _minimal_jpeg(400, 300)
            pic = audio_io.make_jpeg_picture(jpeg_bytes, desc="Cover", pic_type=3)
            self.assertEqual(pic.mime, "image/jpeg")
            self.assertEqual((pic.width, pic.height, pic.depth), (400, 300, 24))
            fl.add_picture(pic)
            fl.save()

            self.assertTrue(audio_io.verify_flac_stream(flac_path))
            self.assertEqual(audio_io.decoded_pcm_md5(flac_path), base_md5)

            snap = audio_io.snapshot_flac(flac_path)
            json.dumps(snap)
            self.assertEqual(snap["format"], "FLAC")
            self.assertEqual(snap["picture_count"], 1)
            self.assertEqual(snap["picture_shas"], [audio_io.sha256_bytes(jpeg_bytes)])
            self.assertEqual(snap["tags"]["originaldate"], ["1999"])
            self.assertEqual(
                snap["raw_tags"],
                [
                    ["ALBUM", "Test Album"],
                    ["ARTIST", "Alice"],
                    ["ORIGINALDATE", "1999"],
                    ["YEAR", "1999"],
                ],
            )

            # Corrupt FLAC stream and confirm verify_flac_stream detects it
            corrupt = Path(tmp) / "corrupt.flac"
            data = bytearray(flac_path.read_bytes())
            data[-10:] = b"\x00" * 10
            corrupt.write_bytes(bytes(data))
            self.assertFalse(audio_io.verify_flac_stream(corrupt))

    def test_dsf_and_id3_pipeline(self) -> None:
        from mutagen.dsf import DSF
        from mutagen.id3 import APIC, Encoding

        with tempfile.TemporaryDirectory() as tmp:
            dsf_nometa = Path(tmp) / "nometa.dsf"
            payload_nometa = _build_synthetic_dsf(dsf_nometa, with_id3=False)
            fp_nometa = audio_io.dsf_audio_fingerprint(dsf_nometa)
            self.assertEqual(fp_nometa["meta_offset"], 0)
            self.assertEqual(fp_nometa["audio_bytes"], len(payload_nometa))
            self.assertEqual(fp_nometa["audio_sha256"], audio_io.sha256_bytes(payload_nometa))

            dsf_path = Path(tmp) / "test.dsf"
            payload = _build_synthetic_dsf(dsf_path, with_id3=True)
            fp_before = audio_io.dsf_audio_fingerprint(dsf_path)
            self.assertGreater(fp_before["meta_offset"], 28)
            self.assertEqual(fp_before["audio_sha256"], audio_io.sha256_bytes(payload))

            dsf = DSF(dsf_path)
            audio_io.set_id3_frame(dsf.tags, "TPE1", ["Alice", "Bob"])
            audio_io.set_id3_frame(dsf.tags, "TALB", "DSD Album")
            audio_io.set_id3_frame(dsf.tags, "TXXX:CATALOGNUMBER", ["DSD-001"])
            audio_io.set_id3_frame(dsf.tags, "WXXX:OFFICIAL", "https://example.com")
            audio_io.set_id3_frame(dsf.tags, "TIT2", None)
            with self.assertRaises(ValueError):
                audio_io.set_id3_frame(dsf.tags, "COMM", "unsupported")

            jpeg_bytes = _minimal_jpeg(300, 300)
            dsf.tags.add(APIC(encoding=Encoding.UTF8, mime="image/jpeg", type=3, desc="Front", data=jpeg_bytes))
            dsf.save()

            fp_after = audio_io.dsf_audio_fingerprint(dsf_path)
            self.assertEqual(fp_after["audio_sha256"], fp_before["audio_sha256"])
            self.assertEqual(fp_after["audio_bytes"], fp_before["audio_bytes"])

            reloaded = DSF(dsf_path)
            self.assertEqual(audio_io.id3_text(reloaded.tags, "TPE1"), ["Alice", "Bob"])
            self.assertEqual(audio_io.id3_text(reloaded.tags, "TALB"), ["DSD Album"])
            self.assertEqual(audio_io.id3_text(reloaded.tags, "TIT2"), [])
            self.assertEqual(audio_io.id3_text(reloaded.tags, "TXXX:CATALOGNUMBER"), ["DSD-001"])

            id3_snap = audio_io.snapshot_id3(reloaded.tags)
            dsf_snap = audio_io.snapshot_dsf(dsf_path)
            json.dumps(dsf_snap)
            self.assertEqual(dsf_snap["format"], "DSF")
            self.assertEqual(dsf_snap["apic_shas"], [audio_io.sha256_bytes(jpeg_bytes)])
            self.assertEqual(id3_snap["TPE1"]["text"], ["Alice", "Bob"])
            self.assertEqual(id3_snap["WXXX:OFFICIAL"]["url"], "https://example.com")
            self.assertEqual(
                set(id3_snap["APIC:Front"].keys()),
                {"type", "mime", "desc", "size", "sha256"},
            )
            self.assertEqual(id3_snap["APIC:Front"]["sha256"], audio_io.sha256_bytes(jpeg_bytes))

            bad_dsf = Path(tmp) / "bad.dsf"
            bad_dsf.write_bytes(b"RIFF" + b"\x00" * 32)
            with self.assertRaises(ValueError):
                audio_io.dsf_audio_fingerprint(bad_dsf)

    def test_mp4_snapshot(self) -> None:
        from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm

        with tempfile.TemporaryDirectory() as tmp:
            m4a_path = Path(tmp) / "test.m4a"
            subprocess.run(
                [
                    "ffmpeg",
                    "-v",
                    "error",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=44100:cl=stereo",
                    "-t",
                    "0.2",
                    "-c:a",
                    "aac",
                    str(m4a_path),
                ],
                check=True,
                capture_output=True,
            )

            mp4 = MP4(m4a_path)
            jpeg_bytes = _minimal_jpeg(250, 250)
            mp4["\xa9nam"] = ["Track One"]
            mp4["\xa9ART"] = ["Artist One"]
            mp4["trkn"] = [(1, 10)]
            mp4["----:com.apple.iTunes:CATALOGNUMBER"] = [MP4FreeForm(b"CAT-42")]
            mp4["covr"] = [MP4Cover(jpeg_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            mp4.save()

            snap = audio_io.snapshot_mp4(m4a_path)
            json.dumps(snap)
            self.assertEqual(snap["format"], "MP4")
            self.assertEqual(snap["cover_count"], 1)
            self.assertEqual(snap["cover_shas"], [audio_io.sha256_bytes(jpeg_bytes)])
            self.assertEqual(snap["tags"]["\xa9nam"], ["Track One"])
            self.assertEqual(snap["tags"]["trkn"], [[1, 10]])
            self.assertEqual(snap["tags"]["----:com.apple.iTunes:CATALOGNUMBER"], ["CAT-42"])


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    unittest.main()
