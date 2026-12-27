"""Comprehensive synthetic-media and CLI tests for boxset_tool.py."""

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
import boxset_tool

REPO_ROOT = Path(__file__).resolve().parent.parent


def _minimal_jpeg(width: int = 320, height: int = 240) -> bytes:
    """Construct minimal valid JPEG bytes containing SOI, APP0, SOF0, and EOI."""
    app0 = b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    sof0_payload = struct.pack(">BHHB", 8, height, width, 3) + b"\x01\x11\x00\x02\x11\x00\x03\x11\x00"
    sof0 = b"\xff\xc0" + struct.pack(">H", len(sof0_payload) + 2) + sof0_payload
    return b"\xff\xd8" + app0 + sof0 + b"\xff\xd9"


def _make_flac(path: Path, duration: float = 0.2) -> None:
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
            str(duration),
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _make_m4a(path: Path, duration: float = 0.2) -> None:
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
            str(duration),
            "-c:a",
            "aac",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _make_png(path: Path, size: str = "64x64") -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=blue:s={size}",
            "-frames:v",
            "1",
            str(path),
        ],
        check=True,
        capture_output=True,
    )


def _build_raw_dsf_and_tag(path: Path, title: str, artist: str = "Legacy Artist") -> bytes:
    """Create raw valid DSD+fmt+data with meta_offset=0, then add ID3v2.4 via DSF.add_tags()."""
    from mutagen.dsf import DSF
    from mutagen.id3 import TIT2, TPE1, Encoding

    block_size = 4096
    channels = 2
    audio_bytes = b"\x69\x96" * block_size
    sample_count = (len(audio_bytes) // channels) * 8

    fmt_body = struct.pack(
        "<IIIIIIQII",
        1,
        0,
        2,
        channels,
        2822400,
        1,
        sample_count,
        block_size,
        0,
    )
    fmt_chunk = b"fmt " + struct.pack("<Q", 12 + len(fmt_body)) + fmt_body
    data_chunk = b"data" + struct.pack("<Q", 12 + len(audio_bytes)) + audio_bytes
    payload = fmt_chunk + data_chunk

    file_size = 28 + len(payload)
    hdr = b"DSD " + struct.pack("<QQQ", 28, file_size, 0)
    path.write_bytes(hdr + payload)

    dsf = DSF(str(path))
    dsf.add_tags()
    dsf.tags.add(TIT2(encoding=Encoding.UTF8, text=[title]))
    dsf.tags.add(TPE1(encoding=Encoding.UTF8, text=[artist]))
    dsf.save(v2_version=4)
    return payload


class TestHelpersAndCLI(unittest.TestCase):
    def test_cli_help_and_example_spec(self) -> None:
        res_help = subprocess.run(
            [sys.executable, str(REPO_ROOT / "boxset_tool.py"), "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_help.returncode, 0, res_help.stderr)
        self.assertIn("--spec", res_help.stdout)
        self.assertIn("--print-example-spec", res_help.stdout)
        self.assertIn("--verify-acoustid", res_help.stdout)

        res_ex = subprocess.run(
            [sys.executable, str(REPO_ROOT / "boxset_tool.py"), "--print-example-spec"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_ex.returncode, 0, res_ex.stderr)
        parsed = json.loads(res_ex.stdout)
        self.assertIn("boxsets", parsed)
        self.assertIn("example_box", parsed["boxsets"])

    def test_parse_disc_selection(self) -> None:
        self.assertEqual(boxset_tool.parse_disc_selection("1-3,8,9"), {1, 2, 3, 8, 9})
        self.assertEqual(boxset_tool.parse_disc_selection("2"), {2})
        with self.assertRaises(ValueError):
            boxset_tool.parse_disc_selection("5-2")
        with self.assertRaises(ValueError):
            boxset_tool.parse_disc_selection("abc")

    def test_extract_track_sort_key_and_discover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("02 Track B.flac", "01 Track A.flac", "._01 Track A.flac", "10 Track J.flac"):
                (root / name).write_bytes(b"")
            found = boxset_tool.discover_audio_files(root, "flac")
            self.assertEqual([p.name for p in found], ["01 Track A.flac", "02 Track B.flac", "10 Track J.flac"])

            self.assertEqual(boxset_tool.extract_track_sort_key(Path("1-02 Foo.flac")), (1, 2, "1-02 Foo.flac"))
            self.assertEqual(boxset_tool.extract_track_sort_key(Path("2-01 Bar.flac")), (2, 1, "2-01 Bar.flac"))

    def test_ensure_jpeg_cover_converts_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            png_path = tdir / "cover.png"
            out_jpg = tdir / "sub" / "folder.jpg"
            _make_png(png_path, size="80x60")
            raw_jpg = boxset_tool.ensure_jpeg_cover(png_path, out_jpg)
            self.assertTrue(out_jpg.is_file())
            self.assertEqual(raw_jpg[:2], b"\xff\xd8")
            self.assertEqual(audio_io.get_jpeg_dimensions(raw_jpg), (80, 60))


class TestFlatSplitFlac(unittest.TestCase):
    def test_dry_run_and_discs_filter_and_apply_flat_split(self) -> None:
        from mutagen.flac import FLAC

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            box_root = base / "BoxFlat"
            box_root.mkdir()
            backup_dir = base / "backups"
            archive_dir = base / "archive"

            # 4 flat FLAC tracks across 2 discs (2 + 2)
            track_names = [
                "1-01 Prelude.flac",
                "1-02 Fugue.flac",
                "2-01 Aria.flac",
                "2-02 Finale.flac",
            ]
            pre_md5s: dict[str, str] = {}
            for idx, tname in enumerate(track_names, start=1):
                fp = box_root / tname
                _make_flac(fp, duration=0.2)
                fl = FLAC(str(fp))
                fl.tags.clear()
                fl.tags["title"] = [f"Title {idx}"]
                fl.tags["artist"] = ["Legacy Performer"]
                fl.tags["year"] = ["1998"]
                fl.tags["disctotal"] = ["2"]
                fl.save()
                pre_md5s[tname] = f"{fl.info.md5_signature:032x}"

            # Legacy .jpg + cover.jpg + AppleDouble clutter
            cover_bytes = _minimal_jpeg(300, 300)
            cover_sha = audio_io.sha256_bytes(cover_bytes)
            (box_root / "cover.jpg").write_bytes(cover_bytes)
            (box_root / "legacy_back.jpg").write_bytes(_minimal_jpeg(100, 100))
            (box_root / "._1-01 Prelude.flac").write_bytes(b"appledouble")
            (box_root / ".DS_Store").write_bytes(b"dsstore")

            # MB JSON for 2 discs x 2 tracks
            mb_path = base / "mb.json"
            mb_payload = {
                "media": [
                    {
                        "position": 1,
                        "tracks": [
                            {"id": "rt-1-1", "length": 200, "recording": {"id": "rec-1-1", "length": 200}},
                            {"id": "rt-1-2", "length": 200, "recording": {"id": "rec-1-2", "length": 200}},
                        ],
                    },
                    {
                        "position": 2,
                        "tracks": [
                            {"id": "rt-2-1", "length": 200, "recording": {"id": "rec-2-1", "length": 200}},
                            {"id": "rt-2-2", "length": 200, "recording": {"id": "rec-2-2", "length": 200}},
                        ],
                    },
                ]
            }
            mb_path.write_text(json.dumps(mb_payload), encoding="utf-8")

            spec_path = base / "spec.json"
            spec_obj = {
                "backup_dir": str(backup_dir),
                "archive_dir": str(archive_dir),
                "boxsets": {
                    "flat_test": {
                        "name": "Flat Test Box",
                        "format": "flac",
                        "mode": "flat_split",
                        "root": str(box_root),
                        "mb_json": str(mb_path),
                        "cover": {"src": "cover.jpg", "embed": "missing", "folder_jpg": True},
                        "box_tags": {
                            "ALBUM": "Box Album",
                            "ALBUMARTIST": ["Box Artist"],
                            "TOTALDISCS": "2",
                            "MEDIA": "CD",
                            "DATE": "2025-01-01",
                        },
                        "delete_keys": ["DISCTOTAL", "YEAR"],
                        "move_year_to_originaldate": True,
                        "discs": [
                            {"disc": 1, "folder": "CD01 - First", "subtitle": "First Half", "tracks": 2},
                            {"disc": 2, "folder": "CD02 - Second", "subtitle": "Second Half", "tracks": 2},
                        ],
                    }
                },
            }
            spec_path.write_text(json.dumps(spec_obj), encoding="utf-8")

            # 1. Dry-run via CLI with --discs 2: must mutate zero files and create zero dirs
            before_files = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
            rc_dry = boxset_tool.main(["--spec", str(spec_path), "--discs", "2"])
            self.assertEqual(rc_dry, 0)
            after_files = sorted(str(p.relative_to(base)) for p in base.rglob("*"))
            self.assertEqual(before_files, after_files)
            self.assertFalse(backup_dir.exists())
            self.assertFalse(archive_dir.exists())
            self.assertFalse((box_root / "CD01 - First").exists())
            self.assertFalse((box_root / "CD02 - Second").exists())

            # Verify --discs 2 plan selects only disc 2 tracks (indices 2..3)
            plan_d2 = boxset_tool.plan_boxset(
                "flat_test",
                spec_obj["boxsets"]["flat_test"],
                selected_discs={2},
            )
            self.assertEqual([t["src"].name for t in plan_d2["tracks"]], ["2-01 Aria.flac", "2-02 Finale.flac"])

            # 2. Apply full box set with --cleanup-appledouble
            rc_apply = boxset_tool.main(["--spec", str(spec_path), "--apply", "--cleanup-appledouble"])
            self.assertEqual(rc_apply, 0)

            # Backup JSON created
            backups = list(backup_dir.glob("tags_backup_flat_test_*.json"))
            self.assertEqual(len(backups), 1)
            bdata = json.loads(backups[0].read_text(encoding="utf-8"))
            self.assertEqual(len(bdata["files"]), 4)

            # folder.jpg installed in root + CD01 + CD02
            for fj in (
                box_root / "folder.jpg",
                box_root / "CD01 - First" / "folder.jpg",
                box_root / "CD02 - Second" / "folder.jpg",
            ):
                self.assertTrue(fj.is_file(), f"Missing {fj}")
                self.assertEqual(audio_io.sha256_bytes(fj.read_bytes()), cover_sha)

            # Legacy jpg archived, AppleDouble removed
            self.assertFalse((box_root / "legacy_back.jpg").exists())
            self.assertTrue((archive_dir / "flat_test" / "legacy_back.jpg").is_file())
            self.assertFalse((box_root / "._1-01 Prelude.flac").exists())
            self.assertFalse((box_root / ".DS_Store").exists())

            # Verify each FLAC: flac -t, MD5 bit-exact, uppercase tags, promoted ORIGINALDATE, deleted YEAR/DISCTOTAL
            expected_paths = [
                (box_root / "CD01 - First" / "1-01 Prelude.flac", "1", "01", "First Half", "rec-1-1"),
                (box_root / "CD01 - First" / "1-02 Fugue.flac", "1", "02", "First Half", "rec-1-2"),
                (box_root / "CD02 - Second" / "2-01 Aria.flac", "2", "01", "Second Half", "rec-2-1"),
                (box_root / "CD02 - Second" / "2-02 Finale.flac", "2", "02", "Second Half", "rec-2-2"),
            ]
            for dst, disc_s, trk_s, sub_s, rec_id in expected_paths:
                self.assertTrue(dst.is_file())
                self.assertTrue(audio_io.verify_flac_stream(dst))
                fl = FLAC(str(dst))
                self.assertEqual(f"{fl.info.md5_signature:032x}", pre_md5s[dst.name])
                for raw_k, _ in list(fl.tags):
                    self.assertEqual(raw_k, raw_k.upper())
                self.assertEqual(fl.get("album"), ["Box Album"])
                self.assertEqual(fl.get("discnumber"), [disc_s])
                self.assertEqual(fl.get("tracknumber"), [trk_s])
                self.assertEqual(fl.get("totaldiscs"), ["2"])
                self.assertEqual(fl.get("totaltracks"), ["2"])
                self.assertEqual(fl.get("discsubtitle"), [sub_s])
                self.assertEqual(fl.get("originaldate"), ["1998"])
                self.assertEqual(fl.get("musicbrainz_trackid"), [rec_id])
                self.assertNotIn("year", fl)
                self.assertNotIn("disctotal", fl)
                self.assertEqual([audio_io.sha256_bytes(bytes(p.data)) for p in fl.pictures], [cover_sha])

            # Idempotency check
            self.assertTrue(
                boxset_tool.is_already_converted(
                    box_root,
                    [1, 2],
                    spec_obj["boxsets"]["flat_test"]["box_tags"],
                )
            )


class TestConsolidateDsf(unittest.TestCase):
    def test_consolidate_dsf_two_legacy_dirs(self) -> None:
        from mutagen.dsf import DSF
        from mutagen.id3 import Encoding

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            leg1 = base / "Legacy_SACD_1"
            leg2 = base / "Legacy_SACD_2"
            box_root = base / "DSF_Box"
            leg1.mkdir()
            leg2.mkdir()
            box_root.mkdir()
            backup_dir = base / "backups"
            archive_dir = base / "archive"

            cover_bytes = _minimal_jpeg(256, 256)
            (box_root / "cover.jpg").write_bytes(cover_bytes)
            (leg1 / "booklet_scan.jpg").write_bytes(_minimal_jpeg(100, 100))

            dsf_files = [
                (leg1 / "01 Movement I.dsf", "Movement I"),
                (leg1 / "02 Movement II.dsf", "Movement II"),
                (leg2 / "01 Movement III.dsf", "Movement III"),
                (leg2 / "02 Movement IV.dsf", "Movement IV"),
            ]
            pre_shas: dict[str, str] = {}
            for fp, title in dsf_files:
                payload = _build_raw_dsf_and_tag(fp, title)
                pre_shas[fp.name + "_" + fp.parent.name] = audio_io.sha256_bytes(payload)

            spec_obj = {
                "backup_dir": str(backup_dir),
                "archive_dir": str(archive_dir),
                "boxsets": {
                    "dsf_box": {
                        "name": "DSF Consolidation Test",
                        "format": "dsf",
                        "mode": "consolidate",
                        "root": str(box_root),
                        "cover": {"src": "cover.jpg", "embed": "replace", "folder_jpg": True},
                        "box_tags": {
                            "ALBUM": "DSF Symphony Cycle",
                            "ALBUMARTIST": ["Conductor Name"],
                            "ARTIST": ["Conductor Name"],
                            "TOTALDISCS": "2",
                            "MEDIA": "SACD",
                            "LABEL": "Tower Records",
                            "CATALOGNUMBER": "PROC-2164",
                            "DATE": "2018-06-20",
                        },
                        "delete_keys": [],
                        "move_year_to_originaldate": False,
                        "discs": [
                            {
                                "disc": 1,
                                "folder": "CD01 - SACD 1",
                                "subtitle": "Symphonies 1-4",
                                "originaldate": "1972",
                                "src_dir": str(leg1),
                                "tracks": 2,
                            },
                            {
                                "disc": 2,
                                "folder": "CD02 - SACD 2",
                                "subtitle": "Symphonies 5-9",
                                "originaldate": "1973",
                                "src_dir": str(leg2),
                                "tracks": 2,
                            },
                        ],
                    }
                },
            }
            spec_path = base / "dsf_spec.json"
            spec_path.write_text(json.dumps(spec_obj), encoding="utf-8")

            rc = boxset_tool.main(["--spec", str(spec_path), "--apply"])
            self.assertEqual(rc, 0)

            # Backup JSON written
            backups = list(backup_dir.glob("tags_backup_dsf_box_*.json"))
            self.assertEqual(len(backups), 1)
            bdata = json.loads(backups[0].read_text(encoding="utf-8"))
            self.assertEqual(len(bdata["files"]), 4)

            # Legacy non-audio archived and empty legacy dirs removed
            self.assertTrue((archive_dir / "dsf_box" / "Legacy_SACD_1" / "booklet_scan.jpg").is_file())
            self.assertFalse(leg1.exists())
            self.assertFalse(leg2.exists())

            # Verify moved DSFs
            checks = [
                (box_root / "CD01 - SACD 1" / "01 Movement I.dsf", "1/2", "1/2", "Symphonies 1-4", "1972", "01 Movement I.dsf_Legacy_SACD_1"),
                (box_root / "CD01 - SACD 1" / "02 Movement II.dsf", "1/2", "2/2", "Symphonies 1-4", "1972", "02 Movement II.dsf_Legacy_SACD_1"),
                (box_root / "CD02 - SACD 2" / "01 Movement III.dsf", "2/2", "1/2", "Symphonies 5-9", "1973", "01 Movement III.dsf_Legacy_SACD_2"),
                (box_root / "CD02 - SACD 2" / "02 Movement IV.dsf", "2/2", "2/2", "Symphonies 5-9", "1973", "02 Movement IV.dsf_Legacy_SACD_2"),
            ]
            cover_sha = audio_io.sha256_bytes(cover_bytes)
            for dst, exp_tpos, exp_trck, exp_tsst, exp_tdor, sha_key in checks:
                self.assertTrue(dst.is_file())
                afp = audio_io.dsf_audio_fingerprint(dst)
                self.assertEqual(afp["audio_sha256"], pre_shas[sha_key])
                dsf = DSF(str(dst))
                self.assertEqual(tuple(dsf.tags.version), (2, 4, 0))
                self.assertEqual(audio_io.id3_text(dsf.tags, "TPOS"), [exp_tpos])
                self.assertEqual(audio_io.id3_text(dsf.tags, "TRCK"), [exp_trck])
                self.assertEqual(audio_io.id3_text(dsf.tags, "TSST"), [exp_tsst])
                self.assertEqual(audio_io.id3_text(dsf.tags, "TDOR"), [exp_tdor])
                self.assertEqual(audio_io.id3_text(dsf.tags, "TALB"), ["DSF Symphony Cycle"])
                self.assertEqual(audio_io.id3_text(dsf.tags, "TXXX:CATALOGNUMBER"), ["PROC-2164"])
                self.assertEqual(dsf.tags["TPOS"].encoding, Encoding.UTF8)
                self.assertEqual(dsf.tags["TSST"].encoding, Encoding.UTF8)
                self.assertEqual(
                    [audio_io.sha256_bytes(bytes(a.data)) for a in dsf.tags.getall("APIC")],
                    [cover_sha],
                )


class TestInPlaceMp4AndSafety(unittest.TestCase):
    def test_in_place_mp4_bit_exact_and_atoms(self) -> None:
        from mutagen.mp4 import MP4, MP4FreeForm

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            box_root = base / "MP4_Box"
            cd1 = box_root / "CD01 - Part 1"
            cd1.mkdir(parents=True)
            backup_dir = base / "backups"
            archive_dir = base / "archive"

            cover_bytes = _minimal_jpeg(200, 200)
            cover_sha = audio_io.sha256_bytes(cover_bytes)
            (box_root / "cover.jpg").write_bytes(cover_bytes)

            m4a1 = cd1 / "01 Intro.m4a"
            m4a2 = cd1 / "02 Act One.m4a"
            _make_m4a(m4a1)
            _make_m4a(m4a2)

            for idx, fp in enumerate((m4a1, m4a2), start=1):
                m = MP4(str(fp))
                m.tags["\xa9nam"] = [f"Track {idx}"]
                m.tags["----:com.apple.iTunes:DISCOGS_RELEASE_ID"] = [MP4FreeForm(b"99999")]
                m.save()

            pre_md5s = {fp: audio_io.decoded_pcm_md5(fp) for fp in (m4a1, m4a2)}

            spec_obj = {
                "backup_dir": str(backup_dir),
                "archive_dir": str(archive_dir),
                "boxsets": {
                    "mp4_box": {
                        "name": "MP4 In-Place Test",
                        "format": "mp4",
                        "mode": "in_place",
                        "root": str(box_root),
                        "cover": {"src": "cover.jpg", "embed": "missing", "folder_jpg": True},
                        "box_tags": {
                            "ALBUM": "相聲經典",
                            "ALBUMARTIST": ["表演工作坊"],
                            "TOTALDISCS": "1",
                            "CATALOGNUMBER": "UFO-8514",
                            "MEDIA": "CD",
                        },
                        "delete_keys": ["DISCOGS_RELEASE_ID"],
                        "move_year_to_originaldate": False,
                        "discs": [
                            {"disc": 1, "folder": "CD01 - Part 1", "subtitle": "上集", "tracks": 2},
                        ],
                    }
                },
            }
            spec_path = base / "mp4_spec.json"
            spec_path.write_text(json.dumps(spec_obj), encoding="utf-8")

            rc = boxset_tool.main(["--spec", str(spec_path), "--apply"])
            self.assertEqual(rc, 0)

            for idx, fp in enumerate((m4a1, m4a2), start=1):
                self.assertEqual(audio_io.decoded_pcm_md5(fp), pre_md5s[fp])
                m = MP4(str(fp))
                self.assertEqual(m.tags["\xa9alb"], ["相聲經典"])
                self.assertEqual(m.tags["aART"], ["表演工作坊"])
                self.assertEqual(m.tags["disk"], [(1, 1)])
                self.assertEqual(m.tags["trkn"], [(idx, 2)])
                self.assertEqual(
                    [bytes(x).decode("utf-8") for x in m.tags["----:com.apple.iTunes:DISCSUBTITLE"]],
                    ["上集"],
                )
                self.assertEqual(
                    [bytes(x).decode("utf-8") for x in m.tags["----:com.apple.iTunes:CATALOGNUMBER"]],
                    ["UFO-8514"],
                )
                self.assertNotIn("----:com.apple.iTunes:DISCOGS_RELEASE_ID", m.tags)
                self.assertEqual([audio_io.sha256_bytes(bytes(c)) for c in m.tags["covr"]], [cover_sha])

    def test_destination_collision_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            box_root = base / "CollisionBox"
            cd1 = box_root / "CD01 - Disc 1"
            box_root.mkdir()
            cd1.mkdir()

            _make_flac(box_root / "01 Track.flac")
            # Pre-existing destination file with the same name -> must refuse to overwrite
            _make_flac(cd1 / "01 Track.flac")

            spec = {
                "name": "Collision Box",
                "format": "flac",
                "mode": "flat_split",
                "root": str(box_root),
                "cover": {"src": None, "embed": "preserve", "folder_jpg": False},
                "box_tags": {"ALBUM": "Test", "TOTALDISCS": "1"},
                "discs": [{"disc": 1, "folder": "CD01 - Disc 1", "tracks": 1}],
            }
            with self.assertRaises(FileExistsError):
                boxset_tool.plan_boxset("collision", spec)


if __name__ == "__main__":
    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    unittest.main()
