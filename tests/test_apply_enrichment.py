"""Unit and synthetic-media tests for apply_enrichment.py."""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import apply_enrichment
import audio_io

REPO_ROOT = Path(__file__).resolve().parent.parent


def _minimal_jpeg(width: int = 320, height: int = 240) -> bytes:
    """Construct minimal valid JPEG bytes containing SOI, APP0, SOF0, and EOI."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _write_raw_dsf_no_meta(path: Path) -> bytes:
    """Write a raw valid DSF file with meta_offset=0 and return the raw DSD payload (fmt + data)."""
    block_size = 4096
    channels = 2
    audio_bytes = b"\x69\x96" * block_size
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
    return payload


def _op(
    tag_key: str,
    target_field: str,
    final_value: str | None,
    *,
    action: str = "enrich",
) -> dict[str, str | None]:
    return {
        "tag_key": tag_key,
        "target_field": target_field,
        "action": action,
        "final_value": final_value,
    }


class TestCLIHelp(unittest.TestCase):
    def test_cli_help_exits_zero(self) -> None:
        res = subprocess.run(
            [sys.executable, str(REPO_ROOT / "apply_enrichment.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertIn("--no-split-multivalue", res.stdout)
        self.assertIn("--dry-run", res.stdout)
        self.assertIn("--rollback", res.stdout)


class TestFormatTagValues(unittest.TestCase):
    def test_albumartist_splits_on_vorbis_and_id3v24(self) -> None:
        raw = "Herbert von Karajan / Berliner Philharmoniker"
        expected = ["Herbert von Karajan", "Berliner Philharmoniker"]
        self.assertEqual(apply_enrichment.format_tag_values("ALBUMARTIST", raw, "vorbis"), expected)
        self.assertEqual(apply_enrichment.format_tag_values("ALBUMARTIST", raw, "id3v24"), expected)

    def test_never_split_respected(self) -> None:
        for container in ("vorbis", "id3v24"):
            self.assertEqual(
                apply_enrichment.format_tag_values("ALBUMARTIST", "伍佰 & China Blue", container),
                ["伍佰 & China Blue"],
            )
            self.assertEqual(
                apply_enrichment.format_tag_values(
                    "ARTIST",
                    "伍佰 & China Blue; Herbert von Karajan / Berliner Philharmoniker",
                    container,
                ),
                ["伍佰 & China Blue", "Herbert von Karajan", "Berliner Philharmoniker"],
            )

    def test_other_split_keys_and_slash_rules(self) -> None:
        self.assertEqual(
            apply_enrichment.format_tag_values("ARTISTS", "Alice / Bob; Carol", "vorbis"),
            ["Alice", "Bob", "Carol"],
        )
        self.assertEqual(
            apply_enrichment.format_tag_values("COMPOSER", "Bach / Handel; Mozart", "vorbis"),
            ["Bach / Handel", "Mozart"],
        )
        self.assertEqual(
            apply_enrichment.format_tag_values("CONDUCTOR", "Abbado; Bernstein", "id3v24"),
            ["Abbado", "Bernstein"],
        )
        for role in ("PRODUCER", "ENGINEER", "ARRANGER"):
            self.assertEqual(
                apply_enrichment.format_tag_values(role, "Alice; Bob; Alice", "vorbis"),
                ["Alice", "Bob"],
            )
            self.assertEqual(
                apply_enrichment.format_tag_values(role, "Alice; Bob; Alice", "id3v24"),
                ["Alice", "Bob"],
            )
        self.assertEqual(
            apply_enrichment.format_tag_values("GENRE", "Classical; Vocal Jazz; Classical", "vorbis"),
            ["Classical", "Vocal Jazz"],
        )

    def test_mp4_and_no_split_remain_single_value(self) -> None:
        raw = "Herbert von Karajan / Berliner Philharmoniker"
        self.assertEqual(apply_enrichment.format_tag_values("ALBUMARTIST", raw, "mp4"), [raw])
        self.assertEqual(apply_enrichment.format_tag_values("PRODUCER", "Alice; Bob", "mp4"), ["Alice; Bob"])
        self.assertEqual(
            apply_enrichment.format_tag_values("ALBUMARTIST", raw, "vorbis", split_multivalue=False),
            [raw],
        )
        self.assertEqual(apply_enrichment.format_tag_values("ALBUMARTIST", "   ", "vorbis"), [])


class TestApplyFlacFile(unittest.TestCase):
    def test_flac_canonicalization_multivalue_md5_and_covers(self) -> None:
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

            jpeg_bytes = _minimal_jpeg(400, 300)
            expected_pic_sha = audio_io.sha256_bytes(jpeg_bytes)

            fl = FLAC(flac_path)
            fl.tags.clear()
            fl.tags["artist"] = ["Alice", "Alice"]
            fl.tags["year"] = ["1999"]
            fl.tags["junk"] = ["remove-me"]
            fl.add_picture(audio_io.make_jpeg_picture(jpeg_bytes, desc="Cover", pic_type=3))
            fl.save()
            pre_md5 = f"{FLAC(flac_path).info.md5_signature:032x}"

            res = apply_enrichment.apply_flac_file(
                flac_path,
                [
                    _op("ALBUMARTIST", "ALBUMARTIST", "Herbert von Karajan / Berliner Philharmoniker"),
                    _op("PRODUCER", "PRODUCER", "Bob; Carol"),
                    _op("JUNK", "JUNK", None, action="remove_noise"),
                ],
            )

            self.assertEqual(res["format"], "FLAC")
            self.assertEqual(res["pre_audio_md5"], pre_md5)
            self.assertEqual(res["post_audio_md5"], pre_md5)
            self.assertTrue(res["audio_md5_verified"])
            self.assertTrue(res["flac_t_verified"])
            self.assertEqual(res["applied_tags"], 3)
            self.assertTrue(audio_io.verify_flac_stream(flac_path))

            fl_after = FLAC(flac_path)
            raw_keys = [k for k, _ in list(fl_after.tags)]
            self.assertTrue(all(k == k.upper() for k in raw_keys))
            self.assertEqual(
                raw_keys,
                ["ALBUMARTIST", "ALBUMARTIST", "ARTIST", "PRODUCER", "PRODUCER", "YEAR"],
            )
            self.assertEqual(fl_after.tags["ARTIST"], ["Alice"])
            self.assertEqual(
                fl_after.tags["ALBUMARTIST"],
                ["Herbert von Karajan", "Berliner Philharmoniker"],
            )
            self.assertEqual(fl_after.tags["PRODUCER"], ["Bob", "Carol"])
            self.assertNotIn("JUNK", fl_after.tags)
            self.assertEqual(
                [audio_io.sha256_bytes(bytes(p.data)) for p in fl_after.pictures],
                [expected_pic_sha],
            )

    def test_flac_strip_id3_wrapper_flag_respected(self) -> None:
        from mutagen.flac import FLAC
        from mutagen.id3 import ID3, TIT2, Encoding

        with tempfile.TemporaryDirectory() as tmp:
            flac_path = Path(tmp) / "wrapped.flac"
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
            fl = FLAC(flac_path)
            fl.tags["ARTIST"] = ["Alice"]
            fl.save()

            # Prepend an illegal ID3v2 header and append a trailing ID3v1 tag.
            id3 = ID3()
            id3.add(TIT2(encoding=Encoding.UTF8, text=["Illegal ID3"]))
            id3.save(flac_path, v2_version=4)
            with open(flac_path, "ab") as fh:
                fh.write(b"TAG" + b"\x00" * 125)

            self.assertTrue(apply_enrichment.has_illegal_flac_id3_wrapper(flac_path))

            # Default / explicit strip_id3_wrapper=False must leave the ID3 wrapper untouched
            # and never invoke id3_delete (unstripped wrapper still fails real `flac -t`).
            with mock.patch.object(apply_enrichment, "id3_delete", wraps=apply_enrichment.id3_delete) as mock_del:
                with self.assertRaises(RuntimeError) as ctx:
                    apply_enrichment.apply_flac_file(
                        flac_path,
                        [_op("ALBUM", "ALBUM", "Test Album")],
                        strip_id3_wrapper=False,
                    )
                self.assertIn("flac -t failed", str(ctx.exception))
                mock_del.assert_not_called()
            self.assertTrue(apply_enrichment.has_illegal_flac_id3_wrapper(flac_path))

            with mock.patch.object(apply_enrichment, "verify_flac_stream", return_value=True):
                res_keep = apply_enrichment.apply_flac_file(
                    flac_path,
                    [_op("ALBUM", "ALBUM", "Test Album")],
                    strip_id3_wrapper=False,
                )
            self.assertFalse(res_keep["stripped_id3_wrapper"])
            self.assertTrue(apply_enrichment.has_illegal_flac_id3_wrapper(flac_path))
            self.assertEqual(FLAC(flac_path).tags["ALBUM"], ["Test Album"])

            # strip_id3_wrapper=True must remove both ID3v2 and ID3v1 wrappers.
            res_strip = apply_enrichment.apply_flac_file(
                flac_path,
                [_op("TITLE", "TITLE", "Clean Title")],
                strip_id3_wrapper=True,
            )
            self.assertTrue(res_strip["stripped_id3_wrapper"])
            self.assertFalse(apply_enrichment.has_illegal_flac_id3_wrapper(flac_path))
            self.assertEqual(FLAC(flac_path).tags["TITLE"], ["Clean Title"])
            self.assertTrue(audio_io.verify_flac_stream(flac_path))


class TestApplyAlacToFlacFile(unittest.TestCase):
    def test_archive_collision_refuses_without_modifying_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            m4a_path = root / "track.m4a"
            archive_path = root / "archive" / "track.m4a"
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
                    "alac",
                    str(m4a_path),
                ],
                check=True,
                capture_output=True,
            )
            archive_path.parent.mkdir(parents=True, exist_ok=True)
            archive_path.write_bytes(b"existing-archive-sentinel")
            orig_m4a_bytes = m4a_path.read_bytes()

            with self.assertRaises(RuntimeError) as ctx:
                apply_enrichment.apply_alac_to_flac_file(
                    m4a_path,
                    [_op("ALBUMARTIST", "ALBUMARTIST", "Alice")],
                    archive_path=archive_path,
                )

            self.assertIn("Archive path already exists", str(ctx.exception))
            self.assertEqual(archive_path.read_bytes(), b"existing-archive-sentinel")
            self.assertTrue(m4a_path.exists())
            self.assertEqual(m4a_path.read_bytes(), orig_m4a_bytes)
            self.assertFalse(m4a_path.with_suffix(".flac").exists())


class TestApplyDsfId3v24File(unittest.TestCase):
    def test_dsf_multivalue_apic_and_bit_exact_sha256(self) -> None:
        from mutagen.dsf import DSF
        from mutagen.id3 import APIC, TIT2, Encoding

        with tempfile.TemporaryDirectory() as tmp:
            dsf_path = Path(tmp) / "test.dsf"
            raw_payload = _write_raw_dsf_no_meta(dsf_path)
            expected_payload_sha = audio_io.sha256_bytes(raw_payload)

            jpeg_bytes = _minimal_jpeg(300, 300)
            expected_apic_sha = audio_io.sha256_bytes(jpeg_bytes)

            d_init = DSF(dsf_path)
            d_init.add_tags()
            d_init.tags.add(TIT2(encoding=Encoding.UTF8, text=["DSF Track"]))
            d_init.tags.add(
                APIC(encoding=Encoding.UTF8, mime="image/jpeg", type=3, desc="Front", data=jpeg_bytes)
            )
            d_init.save(v2_version=4)

            res = apply_enrichment.apply_dsf_id3v24_file(
                dsf_path,
                [
                    _op("ALBUMARTIST", "TPE2", "Herbert von Karajan / Berliner Philharmoniker"),
                    _op("ARTIST", "TPE1", "伍佰 & China Blue; Miles Davis / John Coltrane"),
                    _op("PRODUCER", "PRODUCER", "Alice; Bob"),
                    _op("INVOLVEDPEOPLE", "TMCL", "Jane Doe"),
                    _op("MOVEMENTNUMBER", "MVIN", "1"),
                    _op("MOVEMENTTOTAL", "MVIN", "3"),
                ],
            )

            self.assertEqual(res["format"], "DSF")
            self.assertEqual(res["id3_version_after"][:2], [2, 4])
            self.assertEqual(res["pre_audio_md5"], expected_payload_sha)
            self.assertEqual(res["post_audio_md5"], expected_payload_sha)
            self.assertEqual(res["apic_preserved"], 1)
            self.assertTrue(res["dsd_audio_intact"])

            d_after = DSF(dsf_path)
            self.assertEqual(d_after.tags["TPE2"].encoding, Encoding.UTF8)
            self.assertEqual(
                [str(x) for x in d_after.tags["TPE2"].text],
                ["Herbert von Karajan", "Berliner Philharmoniker"],
            )
            self.assertEqual(d_after.tags["TPE1"].encoding, Encoding.UTF8)
            self.assertEqual(
                [str(x) for x in d_after.tags["TPE1"].text],
                ["伍佰 & China Blue", "Miles Davis", "John Coltrane"],
            )
            self.assertEqual(
                [str(x) for x in d_after.tags["TXXX:PRODUCER"].text],
                ["Alice", "Bob"],
            )
            self.assertEqual(
                d_after.tags["TMCL"].people,
                [["musician", "Jane Doe"]],
            )
            self.assertEqual([str(x) for x in d_after.tags["MVIN"].text], ["1/3"])
            self.assertEqual(
                [audio_io.sha256_bytes(bytes(f.data)) for f in d_after.tags.getall("APIC")],
                [expected_apic_sha],
            )

    def test_dsf_raw_zero_meta_offset_adds_tags_bit_exact(self) -> None:
        from mutagen.dsf import DSF

        with tempfile.TemporaryDirectory() as tmp:
            dsf_path = Path(tmp) / "nometa.dsf"
            raw_payload = _write_raw_dsf_no_meta(dsf_path)
            expected_payload_sha = audio_io.sha256_bytes(raw_payload)

            res = apply_enrichment.apply_dsf_id3v24_file(
                dsf_path,
                [_op("ALBUMARTIST", "TPE2", "Herbert von Karajan / Berliner Philharmoniker")],
            )
            self.assertEqual(res["pre_audio_md5"], expected_payload_sha)
            self.assertEqual(res["post_audio_md5"], expected_payload_sha)
            self.assertIsNone(res["id3_version_before"])
            self.assertEqual(res["id3_version_after"][:2], [2, 4])

            d_after = DSF(dsf_path)
            self.assertEqual(
                [str(x) for x in d_after.tags["TPE2"].text],
                ["Herbert von Karajan", "Berliner Philharmoniker"],
            )


class TestApplyMp4AacFile(unittest.TestCase):
    def test_mp4_stays_single_value_and_preserves_cover(self) -> None:
        from mutagen.mp4 import MP4, MP4Cover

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

            jpeg_bytes = _minimal_jpeg(250, 250)
            m_init = MP4(m4a_path)
            m_init["covr"] = [MP4Cover(jpeg_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            m_init.save()

            res = apply_enrichment.apply_mp4_aac_file(
                m4a_path,
                [
                    _op("ALBUMARTIST", "aART", "Herbert von Karajan / Berliner Philharmoniker"),
                    _op("PRODUCER", "----:com.apple.iTunes:PRODUCER", "Alice; Bob"),
                ],
            )
            expected_pcm = audio_io.decoded_pcm_md5(m4a_path)
            self.assertEqual(res["format"], "MP4_AAC")
            self.assertEqual(res["pre_audio_md5"], expected_pcm)
            self.assertEqual(res["post_audio_md5"], expected_pcm)
            self.assertTrue(res["mp4_verified"])

            m_after = MP4(m4a_path)
            self.assertEqual(m_after["aART"], ["Herbert von Karajan / Berliner Philharmoniker"])
            self.assertEqual(
                bytes(m_after["----:com.apple.iTunes:PRODUCER"][0]).decode("utf-8"),
                "Alice; Bob",
            )
            self.assertEqual(
                [audio_io.sha256_bytes(bytes(c)) for c in m_after["covr"]],
                [audio_io.sha256_bytes(jpeg_bytes)],
            )

    def test_mp4_empty_trkn_disk_and_pcm_md5_mismatch_assertion(self) -> None:
        from mutagen.mp4 import MP4

        with tempfile.TemporaryDirectory() as tmp:
            m4a_path = Path(tmp) / "empty_trkn_disk.m4a"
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

            # Simulate an existing file whose loaded MP4 tags contain empty trkn/disk lists.
            real_mp4 = MP4
            first_call = True

            def mp4_with_empty_lists(path: Path) -> MP4:
                nonlocal first_call
                obj = real_mp4(path)
                if first_call:
                    first_call = False
                    if obj.tags is None:
                        obj.add_tags()
                    obj.tags["trkn"] = []
                    obj.tags["disk"] = []
                return obj

            with mock.patch.object(apply_enrichment, "MP4", side_effect=mp4_with_empty_lists):
                res = apply_enrichment.apply_mp4_aac_file(
                    m4a_path,
                    [
                        _op("TRACKNUMBER", "trkn", "3"),
                        _op("DISCNUMBER", "disk", "2"),
                    ],
                )
            self.assertEqual(res["pre_audio_md5"], res["post_audio_md5"])
            m_after = MP4(m4a_path)
            self.assertEqual(m_after["trkn"], [(3, 0)])
            self.assertEqual(m_after["disk"], [(2, 0)])

            with mock.patch.object(
                apply_enrichment,
                "decoded_pcm_md5",
                side_effect=["deadbeef000000000000000000000001", "deadbeef000000000000000000000002"],
            ):
                with self.assertRaises(AssertionError):
                    apply_enrichment.apply_mp4_aac_file(
                        m4a_path,
                        [_op("ALBUM", "©alb", "Mismatch Test")],
                    )


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    unittest.main()
