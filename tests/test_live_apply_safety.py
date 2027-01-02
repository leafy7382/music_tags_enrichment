"""Safety tests for live writes. They need neither `flac` nor `ffmpeg`."""

from __future__ import annotations

import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from mutagen.flac import FLAC

import apply_enrichment


def _write_minimal_flac(path: Path, title: str) -> None:
    """Write a FLAC with only a STREAMINFO block (44.1 kHz, stereo, 16-bit, no frames)."""
    packed = (44100 << 44) | (1 << 41) | (15 << 36)
    streaminfo = b"\x10\x00\x10\x00" + b"\x00" * 6 + packed.to_bytes(8, "big") + b"\x00" * 16
    path.write_bytes(b"fLaC" + b"\x80" + len(streaminfo).to_bytes(3, "big") + streaminfo)
    audio = FLAC(path)
    audio["TITLE"] = title
    audio.save()


class TestLiveApplySafety(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.track = self.root / "music" / "01.flac"
        self.track.parent.mkdir()
        _write_minimal_flac(self.track, "ORIGINAL")
        self.original = self.track.read_bytes()
        self.in_flight = self.root / "backup" / "in_flight"

        self.prop_db = self.root / "proposed.db"
        conn = sqlite3.connect(self.prop_db)
        conn.execute("CREATE TABLE source_db_metadata (id INTEGER, music_root_dir TEXT)")
        conn.execute("INSERT INTO source_db_metadata VALUES (1, ?)", (str(self.track.parent),))
        conn.commit()
        conn.close()

        st = self.track.stat()
        item = {
            "source_file_id": 1, "source_album_id": 1, "rel_path": "01.flac", "abs_path": str(self.track),
            "file_size": st.st_size, "mtime_ns": st.st_mtime_ns,
            "audio_format": "FLAC", "rollout_phase": "phase1_flac",
            "art_ops": [], "strip_op": None, "alac_op": None,
            "tag_ops": [{"tag_key": "TITLE", "target_field": "TITLE", "action": "enrich", "final_value": "CHANGED"}],
        }
        self._patch("load_approved_work_plan", return_value=[item])

    def _patch(self, name: str, **kwargs: Any) -> mock.Mock:
        patcher = mock.patch.object(apply_enrichment, name, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def _tools_installed(self, installed: bool) -> None:
        patcher = mock.patch.object(
            apply_enrichment.shutil, "which", return_value="/usr/bin/tool" if installed else None
        )
        self.addCleanup(patcher.stop)
        patcher.start()

    def _apply(self) -> dict[str, Any]:
        return apply_enrichment.run_live_apply(
            self.prop_db, phase="all", album_ids=None,
            backup_dir=self.root / "backup", archive_dir=self.root / "archive",
            ledger_db=self.root / "ledger.db", allow_roon_running=True,
        )

    def test_missing_tool_aborts_before_any_write(self) -> None:
        self._tools_installed(False)
        with self.assertRaisesRegex(SystemExit, "flac"):
            self._apply()
        self.assertEqual(self.track.read_bytes(), self.original)

        report = apply_enrichment.run_dry_run_preflight(self.prop_db)
        self.assertEqual(report["total_errors"], 1)
        self.assertIn("flac", report["errors"][0]["error"])

    def test_failed_verification_restores_file_and_allows_retry(self) -> None:
        self._tools_installed(True)
        verify = self._patch("verify_flac_stream", return_value=False)
        summary = self._apply()
        self.assertEqual((summary["passed"], summary["failed"]), (0, 1))
        self.assertIn("original file restored", summary["errors"][0]["error"])
        self.assertEqual(self.track.read_bytes(), self.original)
        self.assertEqual(list(self.in_flight.iterdir()), [])

        verify.return_value = True
        self.assertEqual(self._apply()["passed"], 1)
        self.assertEqual(FLAC(self.track)["TITLE"], ["CHANGED"])
        self.assertEqual(list(self.in_flight.iterdir()), [])

    def test_interrupt_restores_file(self) -> None:
        self._tools_installed(True)
        self._patch("verify_flac_stream", side_effect=KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            self._apply()
        self.assertEqual(self.track.read_bytes(), self.original)

    def test_original_left_by_a_killed_run_is_never_overwritten(self) -> None:
        self._tools_installed(True)
        self._patch("verify_flac_stream", return_value=True)
        leftover = apply_enrichment.save_in_flight_copy(self.track, self.root / "backup")
        leftover.write_bytes(b"the only intact original")
        summary = self._apply()
        self.assertIn(str(leftover), summary["errors"][0]["error"])
        self.assertEqual(leftover.read_bytes(), b"the only intact original")
        self.assertEqual(self.track.read_bytes(), self.original)


class TestRoonCheck(unittest.TestCase):
    def _check(self, service: str | None, processes: list[str] | None) -> bool:
        with (
            mock.patch.object(apply_enrichment, "_roonserver_service_status", return_value=service),
            mock.patch.object(apply_enrichment, "running_roon_processes", return_value=processes),
        ):
            return apply_enrichment.check_roonserver_inactive()[0]

    def test_service_and_processes_are_both_checked(self) -> None:
        self.assertFalse(self._check("active", []))
        self.assertFalse(self._check(None, ["RoonServer"]))
        self.assertFalse(self._check("inactive", ["RoonAppliance"]))
        self.assertTrue(self._check(None, []))
        self.assertTrue(self._check("inactive", None))

    def test_unknown_state_is_not_treated_as_stopped(self) -> None:
        self.assertFalse(self._check(None, None))

    def test_process_listing(self) -> None:
        def result(code: int, out: str = "") -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess([], code, stdout=out, stderr="")

        with mock.patch.object(apply_enrichment.subprocess, "run") as run:
            run.return_value = result(0, "11 RoonServer\n12 RoonAppliance\n")
            self.assertEqual(apply_enrichment.running_roon_processes(), ["RoonAppliance", "RoonServer"])
            run.return_value = result(1)
            self.assertEqual(apply_enrichment.running_roon_processes(), [])
            run.return_value = result(3)
            self.assertIsNone(apply_enrichment.running_roon_processes())
            run.side_effect = FileNotFoundError
            self.assertIsNone(apply_enrichment.running_roon_processes())


if __name__ == "__main__":
    unittest.main()
