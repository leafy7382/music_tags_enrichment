#!/usr/bin/env python3
"""Quarantine-first ingest wrapper for ripping CDs and importing digital downloads.

Stages new albums in an isolated directory outside `$HOME/Music` (default:
`~/Music_Incoming`), runs the consolidated enrichment pipeline on just that
batch, opens the local review UI, applies approved changes with pre-write
backups and bit-exact verification, and promotes finished albums into
`$HOME/Music`.

Subcommands:
  stage         Catalog, reconcile, optionally fingerprint/Roon-match/adjudicate,
                and build `proposed_enrichment.db` for `~/Music_Incoming`.
  review        Open `review_ui.py` for the latest (or specified) batch.
  apply         Run preflight `--dry-run` (default) or `--execute` approved
                changes (enforces `roonserver` stopped on live `~/Music` batches).
  promote       Verify FLAC integrity and move finished album folders from
                `~/Music_Incoming` into `~/Music` (`--dry-run` default; `--execute`
                to move).
  backfill-roon Targeted Pass 2 inside `~/Music` after Roon Core has identified
                newly promoted (or specified `--target`) albums: catalogs only
                those folders, runs `reconcile_roon.py` + optional Gemini, and
                stages Roon editorial `WORK`/`SECTION`/`PART` & credits for review.
  rollback      Roll back files applied in a batch using its `execution_ledger.db`.
  run           Interactive end-to-end flow: stage -> review -> apply -> promote.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import audio_io

BASE_DIR = Path(__file__).resolve().parent
DEFAULT_INCOMING_DIR = Path.home() / "Music_Incoming"
DEFAULT_MUSIC_DIR = Path.home() / "Music"
DEFAULT_CACHE_DB = BASE_DIR / "reconcile_cache.db"
DEFAULT_BATCHES_ROOT = BASE_DIR / "backups"
DEFAULT_ROON_URL = "http://127.0.0.1:9335"
_BATCH_PREFIXES: tuple[str, ...] = ("incoming_", "backfill_roon_")

AUDIO_EXTENSIONS: frozenset[str] = frozenset({
    ".flac", ".dsf", ".dff", ".mp3", ".m4a", ".m4b", ".mp4", ".aac",
    ".ogg", ".oga", ".opus", ".wav", ".aiff", ".aif", ".wv", ".ape", ".wma",
})
_APPLEDOUBLE_PREFIX = "._"
_DS_STORE = ".DS_Store"
_DISC_FOLDER_RE = re.compile(r"^(?:cd|disc)\s*0*\d+(?:\b|[-_\s])", re.IGNORECASE)

VALID_PHASES: tuple[str, ...] = (
    "all",
    "phase1_flac",
    "phase2_alac_to_flac",
    "phase2_dsf_id3v24",
    "phase2_m4a_aac",
)


def paths_overlap(a: Path, b: Path) -> bool:
    """Return True if resolved paths `a` and `b` are equal or one contains the other."""
    ra = a.expanduser().resolve()
    rb = b.expanduser().resolve()
    return ra == rb or ra.is_relative_to(rb) or rb.is_relative_to(ra)


def _is_appledouble(name: str) -> bool:
    return name.startswith(_APPLEDOUBLE_PREFIX) or name == _DS_STORE


def _is_audio_file(path: Path) -> bool:
    return (
        path.is_file()
        and not _is_appledouble(path.name)
        and path.suffix.lower() in AUDIO_EXTENSIONS
    )


def find_audio_files(root: Path) -> list[Path]:
    """Recursively list non-AppleDouble audio files under `root`."""
    if not root.is_dir():
        return []
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not _is_appledouble(d))
        dp = Path(dirpath)
        for fn in sorted(filenames):
            p = dp / fn
            if _is_audio_file(p):
                out.append(p)
    return out


def validate_staging_dirs(
    incoming_dir: Path,
    music_dir: Path,
    batch_dir: Path | None = None,
) -> None:
    """Ensure `incoming_dir` is strictly outside `music_dir` and non-overlapping with `batch_dir`."""
    inc = incoming_dir.expanduser().resolve()
    mus = music_dir.expanduser().resolve()
    if paths_overlap(inc, mus):
        raise SystemExit(
            f"SAFETY ABORT: --incoming-dir ({inc}) must NOT overlap --music-dir ({mus}). "
            "Use a staging directory outside your watched Roon library (e.g. ~/Music_Incoming)."
        )
    if batch_dir is not None:
        bd = batch_dir.expanduser().resolve()
        if paths_overlap(bd, inc) or paths_overlap(bd, mus):
            raise SystemExit(
                f"SAFETY ABORT: --batch-dir ({bd}) overlaps incoming_dir or music_dir."
            )


def _run_step(
    label: str,
    cmd: list[str],
    *,
    extra_env: dict[str, str] | None = None,
    allow_keyboard_interrupt: bool = False,
) -> int:
    print(f"\n==> [{label}]", flush=True)
    env = os.environ.copy()
    if extra_env:
        env.update(extra_env)
    try:
        res = subprocess.run(cmd, cwd=str(BASE_DIR), env=env, check=False)
        return res.returncode
    except KeyboardInterrupt:
        if allow_keyboard_interrupt:
            print(f"\n==> [{label}] stopped by user.", flush=True)
            return 0
        raise


def _manifest_sort_key(batch_dir: Path) -> tuple[str, float, str]:
    mpath = batch_dir / "batch_manifest.json"
    created = ""
    try:
        created = str(json.loads(mpath.read_text(encoding="utf-8")).get("created_at") or "")
    except Exception:
        pass
    return (created, mpath.stat().st_mtime, batch_dir.name)


def resolve_batch_dir(
    batch_dir: Path | None,
    batches_root: Path,
    *,
    prefixes: tuple[str, ...] = _BATCH_PREFIXES,
) -> Path:
    """Return explicit `batch_dir` or the newest batch directory under `batches_root`."""
    if batch_dir is not None:
        bd = batch_dir.expanduser().resolve()
        if not bd.is_dir():
            raise SystemExit(f"Error: batch directory does not exist: {bd}")
        return bd

    root = batches_root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Error: no batch directories found under {root}. Run `ingest_incoming.py stage` first.")
    candidates = sorted(
        (
            p
            for p in root.iterdir()
            if p.is_dir()
            and any(p.name.startswith(pref) for pref in prefixes)
            and (p / "batch_manifest.json").is_file()
        ),
        key=_manifest_sort_key,
        reverse=True,
    )
    if not candidates:
        raise SystemExit(
            f"Error: no batches ({', '.join(f'{p}*' for p in prefixes)}) with batch_manifest.json found under {root}."
        )
    return candidates[0]


def resolve_latest_promoted_batch(batches_root: Path) -> tuple[Path, dict[str, Any]]:
    """Find the most recent `incoming_*` batch that recorded `promoted_units`."""
    root = batches_root.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Error: no batch directories found under {root}. Pass `--target <dir>` explicitly.")
    candidates = sorted(
        (
            p
            for p in root.iterdir()
            if p.is_dir() and p.name.startswith("incoming_") and (p / "batch_manifest.json").is_file()
        ),
        key=_manifest_sort_key,
        reverse=True,
    )
    for cand in candidates:
        manifest = load_manifest(cand)
        if manifest.get("promoted_units"):
            return cand, manifest
    raise SystemExit(
        f"Error: no promoted `incoming_*` batch found under {root}. "
        "Pass one or more `--target <album_dir>` paths inside ~/Music (or `--from-batch <batch_dir>`)."
    )


def load_manifest(batch_dir: Path) -> dict[str, Any]:
    """Load `batch_manifest.json` from `batch_dir`."""
    mpath = batch_dir / "batch_manifest.json"
    if not mpath.is_file():
        raise SystemExit(f"Error: missing {mpath}. Run `ingest_incoming.py stage` first.")
    return json.loads(mpath.read_text(encoding="utf-8"))


def save_manifest(batch_dir: Path, manifest: dict[str, Any]) -> Path:
    """Persist `batch_manifest.json` inside `batch_dir`."""
    batch_dir.mkdir(parents=True, exist_ok=True)
    mpath = batch_dir / "batch_manifest.json"
    mpath.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return mpath


def summarize_proposed_db(prop_db: Path) -> dict[str, Any]:
    """Return album & decision counts from `proposed_enrichment.db`."""
    c = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    c.row_factory = sqlite3.Row
    try:
        albums = [
            dict(r)
            for r in c.execute(
                """
                SELECT source_album_id, dir_path, track_count, formats, rollout_phase,
                       enrichment_gate, review_priority, review_status,
                       proposed_tag_change_count, proposed_artwork_count,
                       classical_work_issue_count
                FROM proposed_albums
                ORDER BY source_album_id
                """
            )
        ]
        approved_tags = c.execute(
            "SELECT COUNT(*) FROM proposed_file_tags WHERE review_decision = 'approved'"
        ).fetchone()[0]
        pending_tags = c.execute(
            "SELECT COUNT(*) FROM proposed_file_tags WHERE review_decision = 'pending'"
        ).fetchone()[0]
        approved_art = c.execute(
            "SELECT COUNT(*) FROM proposed_artwork_promotions WHERE review_decision = 'approved'"
        ).fetchone()[0]
        approved_strips = c.execute(
            "SELECT COUNT(*) FROM proposed_foreign_block_strips WHERE review_decision = 'approved'"
        ).fetchone()[0]
        approved_alac = c.execute(
            "SELECT COUNT(*) FROM proposed_alac_to_flac_conversions WHERE review_decision = 'approved'"
        ).fetchone()[0]
        return {
            "album_count": len(albums),
            "albums": albums,
            "approved_tags": approved_tags,
            "pending_tags": pending_tags,
            "approved_total_actions": approved_tags + approved_art + approved_strips + approved_alac,
        }
    finally:
        c.close()


def print_batch_summary(batch_dir: Path, prop_db: Path) -> dict[str, Any]:
    summary = summarize_proposed_db(prop_db)
    print(f"\n=== Staged Batch: {batch_dir} ===")
    print(
        f"Albums: {summary['album_count']} | "
        f"Pending tags: {summary['pending_tags']} | "
        f"Approved actions: {summary['approved_total_actions']}"
    )
    for alb in summary["albums"]:
        print(
            f"  [#{alb['source_album_id']:>3}] {alb['dir_path']} "
            f"({alb['track_count']} tracks, {alb['formats']}, gate={alb['enrichment_gate']}, "
            f"tags={alb['proposed_tag_change_count']}, status={alb['review_status']})"
        )
    return summary


def discover_promotion_units(incoming_dir: Path) -> list[tuple[Path, Path]]:
    """Return `[(src_dir, relative_target_path), ...]` for album/boxset units inside `incoming_dir`.

    Handles both single-level album/boxset directories (`<incoming>/<Album>` or
    `<incoming>/<Boxset>/CD01`) and two-level `abcde` trees (`<incoming>/<Artist>/<Album>`).
    Refuses loose audio files sitting directly in `incoming_dir`.
    """
    root = incoming_dir.expanduser().resolve()
    if not root.is_dir():
        raise SystemExit(f"Error: incoming directory does not exist: {root}")

    loose_audio = [p for p in sorted(root.iterdir()) if _is_audio_file(p)]
    if loose_audio:
        raise SystemExit(
            f"SAFETY ABORT: Found {len(loose_audio)} loose audio file(s) directly in {root} "
            f"(e.g. {loose_audio[0].name}). Place tracks inside an album folder before promoting."
        )

    units: list[tuple[Path, Path]] = []
    for entry in sorted(root.iterdir()):
        if not entry.is_dir() or _is_appledouble(entry.name):
            continue
        if not find_audio_files(entry):
            continue

        direct_audio = [p for p in entry.iterdir() if _is_audio_file(p)]
        child_dirs = sorted(
            d for d in entry.iterdir()
            if d.is_dir() and not _is_appledouble(d.name) and find_audio_files(d)
        )
        has_disc_subdirs = any(_DISC_FOLDER_RE.match(d.name) for d in child_dirs)

        if direct_audio or has_disc_subdirs or not child_dirs:
            units.append((entry, Path(entry.name)))
        else:
            # Two-level `<Artist>/<Album>` layout (such as abcde output):
            # promote each album folder under `<music_dir>/<Artist>/<Album>` so an
            # existing `<music_dir>/<Artist>` directory is never treated as a collision.
            for child in child_dirs:
                units.append((child, Path(entry.name) / child.name))
    return units


def parse_album_id_set(raw: str | None) -> set[int] | None:
    """Parse a comma-separated list of integer `source_album_id`s."""
    if not raw or not raw.strip():
        return None
    out: set[int] = set()
    for part in raw.split(","):
        s = part.strip()
        if not s:
            continue
        if not s.isdigit():
            raise SystemExit(f"Error: invalid album ID in --albums: {s!r}")
        out.add(int(s))
    return out or None


def load_unit_batch_status(
    prop_db: Path,
    ledger_db: Path,
    units: list[tuple[Path, Path]],
) -> tuple[dict[str, dict[str, Any]], set[int]]:
    """Map each promotion unit's POSIX relative path to its staged album IDs, review statuses, and unapplied approved files."""
    if not prop_db.is_file():
        return {}, set()

    p = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    p.row_factory = sqlite3.Row
    try:
        alb_rows = [
            dict(r)
            for r in p.execute(
                "SELECT source_album_id, dir_path, review_status FROM proposed_albums ORDER BY source_album_id"
            )
        ]
        all_album_ids = {int(r["source_album_id"]) for r in alb_rows}

        approved_fids_by_album: dict[int, set[int]] = {}
        for tbl in (
            "proposed_file_tags",
            "proposed_artwork_promotions",
            "proposed_foreign_block_strips",
            "proposed_alac_to_flac_conversions",
        ):
            for row in p.execute(
                f"SELECT DISTINCT source_album_id, source_file_id FROM {tbl} WHERE review_decision = 'approved'"
            ):
                approved_fids_by_album.setdefault(int(row[0]), set()).add(int(row[1]))
    finally:
        p.close()

    passed_fids: set[int] = set()
    if ledger_db.is_file():
        lconn = sqlite3.connect(f"file:{ledger_db}?mode=ro", uri=True, timeout=30)
        try:
            has_tbl = lconn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'file_executions'"
            ).fetchone()
            if has_tbl:
                for (fid,) in lconn.execute("SELECT source_file_id FROM file_executions WHERE status = 'PASSED'"):
                    passed_fids.add(int(fid))
        finally:
            lconn.close()

    status_by_rel: dict[str, dict[str, Any]] = {}
    for _, rel in units:
        rel_posix = rel.as_posix()
        matched = [
            r for r in alb_rows
            if r["dir_path"] == rel_posix or r["dir_path"].startswith(rel_posix + "/")
        ]
        m_ids = [int(r["source_album_id"]) for r in matched]
        m_statuses = sorted({str(r["review_status"]) for r in matched})
        approved_fids: set[int] = set()
        for aid in m_ids:
            approved_fids.update(approved_fids_by_album.get(aid, set()))
        unapplied = len(approved_fids - passed_fids)
        status_by_rel[rel_posix] = {
            "album_ids": m_ids,
            "statuses": m_statuses,
            "all_approved": bool(m_ids) and all(r["review_status"] == "approved" for r in matched),
            "unapplied_approved_files": unapplied,
        }
    return status_by_rel, all_album_ids


def count_unapplied_approved_files(prop_db: Path, ledger_db: Path) -> int:
    """Count distinct files with `review_decision = 'approved'` not yet `PASSED` in `ledger_db`."""
    if not prop_db.is_file():
        return 0
    approved_fids: set[int] = set()
    p = sqlite3.connect(f"file:{prop_db}?mode=ro", uri=True, timeout=30)
    try:
        for tbl in (
            "proposed_file_tags",
            "proposed_artwork_promotions",
            "proposed_foreign_block_strips",
            "proposed_alac_to_flac_conversions",
        ):
            for (fid,) in p.execute(f"SELECT DISTINCT source_file_id FROM {tbl} WHERE review_decision = 'approved'"):
                approved_fids.add(int(fid))
    finally:
        p.close()

    if not approved_fids:
        return 0
    if not ledger_db.is_file():
        return len(approved_fids)

    passed_fids: set[int] = set()
    lconn = sqlite3.connect(f"file:{ledger_db}?mode=ro", uri=True, timeout=30)
    try:
        has_tbl = lconn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'file_executions'"
        ).fetchone()
        if has_tbl:
            for (fid,) in lconn.execute("SELECT source_file_id FROM file_executions WHERE status = 'PASSED'"):
                passed_fids.add(int(fid))
    finally:
        lconn.close()
    return len(approved_fids - passed_fids)


# ---------- Subcommand Implementations ----------


def cmd_stage(args: argparse.Namespace) -> Path:
    incoming_dir = args.incoming_dir.expanduser().resolve()
    music_dir = args.music_dir.expanduser().resolve()
    cache_db = args.cache_db.expanduser().resolve()
    batches_root = args.batches_root.expanduser().resolve()

    if args.batch_dir is not None:
        batch_dir = args.batch_dir.expanduser().resolve()
    else:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_dir = batches_root / f"incoming_{stamp}"

    validate_staging_dirs(incoming_dir, music_dir, batch_dir)

    if not incoming_dir.is_dir():
        raise SystemExit(f"Error: incoming directory does not exist: {incoming_dir}")
    audio_files = find_audio_files(incoming_dir)
    if not audio_files:
        raise SystemExit(f"No audio files found under {incoming_dir}. Rip a CD or unpack a download there first.")

    batch_dir.mkdir(parents=True, exist_ok=True)
    catalog_db = batch_dir / "incoming_catalog.db"
    prop_db = batch_dir / "proposed_enrichment.db"
    backup_dir = batch_dir / "backups"
    ledger_db = batch_dir / "execution_ledger.db"

    py = sys.executable
    steps_run: list[str] = []

    # 1. Read-only catalog of incoming directory
    rc = _run_step(
        "1/6 Catalog incoming audio",
        [py, str(BASE_DIR / "catalog_music.py"), "--music-dir", str(incoming_dir), "--db", str(catalog_db)],
    )
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append("catalog_music")

    # 2. Online catalog reconciliation (or local-only album grouping in --offline mode)
    sources = "none" if args.offline else args.sources
    recon_cmd = [
        py,
        str(BASE_DIR / "reconcile_catalogs.py"),
        "--db", str(catalog_db),
        "--cache", str(cache_db),
        "--sources", sources,
    ]
    recon_env: dict[str, str] = {}
    discogs_tok = args.discogs_token or os.environ.get("DISCOGS_TOKEN")
    if discogs_tok and not args.offline:
        recon_env["DISCOGS_TOKEN"] = discogs_tok
    rc = _run_step(
        f"2/6 Reconcile catalogs (sources={sources})",
        recon_cmd,
        extra_env=recon_env,
    )
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append(f"reconcile_catalogs:{sources}")

    # 3. Optional AcoustID waveform reconciliation
    acoustid_key = args.acoustid_key or os.environ.get("ACOUSTID_API_KEY")
    if args.offline or args.skip_acoustid:
        print("\n==> [3/6 AcoustID] skipped by flag.", flush=True)
    elif not acoustid_key:
        print("\n==> [3/6 AcoustID] skipped (ACOUSTID_API_KEY not set).", flush=True)
    else:
        rc = _run_step(
            "3/6 AcoustID waveform reconciliation",
            [
                py,
                str(BASE_DIR / "reconcile_acoustid.py"),
                "--db", str(catalog_db),
                "--cache", str(cache_db),
                "--mode", "untagged_and_unmatched",
            ],
            extra_env={"ACOUSTID_API_KEY": acoustid_key},
        )
        if rc != 0:
            raise SystemExit(rc)
        steps_run.append("reconcile_acoustid")

    # 4. Optional local Roon Core reconciliation (useful when a Qobuz/TIDAL twin is already in Roon)
    if getattr(args, "with_roon", False):
        roon_url = getattr(args, "roon_url", DEFAULT_ROON_URL) or DEFAULT_ROON_URL
        rc = _run_step(
            f"4/6 Reconcile against local Roon Core ({roon_url})",
            [
                py,
                str(BASE_DIR / "reconcile_roon.py"),
                "--db", str(catalog_db),
                "--roon-url", roon_url,
            ],
        )
        if rc != 0:
            raise SystemExit(rc)
        steps_run.append("reconcile_roon")
    else:
        print("\n==> [4/6 Roon reconciliation] skipped (pass --with-roon if album already exists in Roon).", flush=True)

    # 5. Optional Gemini Decisions API adjudication
    gemini_key = args.gemini_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if args.offline or args.skip_gemini:
        print("\n==> [5/6 Gemini adjudication] skipped by flag (heuristic review mode).", flush=True)
    elif not gemini_key:
        print("\n==> [5/6 Gemini adjudication] skipped (GEMINI_API_KEY not set; heuristic review mode).", flush=True)
    else:
        gem_cmd = [
            py,
            str(BASE_DIR / "adjudicate_gemini_decision.py"),
            "--db", str(catalog_db),
            "--cache", str(cache_db),
        ]
        if args.gemini_model:
            gem_cmd.extend(["--model", args.gemini_model])
        rc = _run_step(
            "5/6 Gemini Decisions adjudication",
            gem_cmd,
            extra_env={"GEMINI_API_KEY": gemini_key},
        )
        if rc != 0:
            raise SystemExit(rc)
        steps_run.append("adjudicate_gemini_decision")

    # 6. Build staged proposals
    rc = _run_step(
        "6/6 Build proposed_enrichment.db",
        [
            py,
            str(BASE_DIR / "build_proposed_enrichment.py"),
            "--source-db", str(catalog_db),
            "--cache-db", str(cache_db),
            "--out-db", str(prop_db),
            *(["--short-titles"] if getattr(args, "short_titles", False) else []),
        ],
    )
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append("build_proposed_enrichment")

    manifest = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "batch_type": "incoming",
        "is_live_library": False,
        "incoming_dir": str(incoming_dir),
        "music_dir": str(music_dir),
        "batch_dir": str(batch_dir),
        "catalog_db": str(catalog_db),
        "prop_db": str(prop_db),
        "cache_db": str(cache_db),
        "backup_dir": str(backup_dir),
        "ledger_db": str(ledger_db),
        "offline": bool(args.offline),
        "with_roon": bool(getattr(args, "with_roon", False)),
        "roon_url": getattr(args, "roon_url", DEFAULT_ROON_URL) or DEFAULT_ROON_URL,
        "steps_run": steps_run,
    }
    save_manifest(batch_dir, manifest)
    print_batch_summary(batch_dir, prop_db)

    if getattr(args, "review", False):
        _launch_review(batch_dir, manifest, bind=args.bind, port=args.port)
    else:
        print(
            f"\nNext steps:\n"
            f"  1) Review:  {py} {BASE_DIR / 'ingest_incoming.py'} review --batch-dir {batch_dir}\n"
            f"  2) Apply:   {py} {BASE_DIR / 'ingest_incoming.py'} apply --batch-dir {batch_dir} [--execute]\n"
            f"  3) Promote: {py} {BASE_DIR / 'ingest_incoming.py'} promote --batch-dir {batch_dir} [--execute]",
            flush=True,
        )
    return batch_dir


def _launch_review(batch_dir: Path, manifest: dict[str, Any], *, bind: str, port: int) -> None:
    print(
        f"\nOpen http://{bind}:{port} in your browser to review & approve changes.\n"
        f"Press Ctrl-C when finished reviewing.",
        flush=True,
    )
    cmd = [
        sys.executable,
        str(BASE_DIR / "review_ui.py"),
        "--orig-db", manifest["catalog_db"],
        "--prop-db", manifest["prop_db"],
        "--bind", bind,
        "--port", str(port),
    ]
    if manifest.get("roon_url"):
        cmd.extend(["--roon-url", str(manifest["roon_url"])])
    _run_step(
        f"Review UI ({batch_dir.name})",
        cmd,
        allow_keyboard_interrupt=True,
    )


def cmd_review(args: argparse.Namespace) -> None:
    batch_dir = resolve_batch_dir(args.batch_dir, args.batches_root)
    manifest = load_manifest(batch_dir)
    _launch_review(batch_dir, manifest, bind=args.bind, port=args.port)


def cmd_apply(args: argparse.Namespace) -> int:
    batch_dir = resolve_batch_dir(args.batch_dir, args.batches_root)
    manifest = load_manifest(batch_dir)
    is_live_library = bool(manifest.get("is_live_library", False))
    music_dir = Path(manifest["music_dir"])
    prop_db = Path(manifest["prop_db"])
    backup_dir = Path(manifest["backup_dir"])
    ledger_db = Path(manifest["ledger_db"])

    if is_live_library:
        target_label = str(music_dir)
        if paths_overlap(batch_dir, music_dir):
            raise SystemExit(f"SAFETY ABORT: batch_dir ({batch_dir}) overlaps music_dir ({music_dir}).")
    else:
        incoming_dir = Path(manifest["incoming_dir"])
        validate_staging_dirs(incoming_dir, music_dir, batch_dir)
        target_label = str(incoming_dir)

    summary = print_batch_summary(batch_dir, prop_db)

    common = [
        sys.executable,
        str(BASE_DIR / "apply_enrichment.py"),
        "--prop-db", str(prop_db),
        "--phase", args.phase,
    ]
    if args.albums:
        common.extend(["--albums", args.albums])
    if args.no_split_multivalue:
        common.append("--no-split-multivalue")

    # Always run zero-write preflight first
    rc = _run_step("Preflight dry-run", common + ["--dry-run"])
    if rc != 0:
        raise SystemExit(rc)

    if not args.execute:
        hint = (
            " Stop roonserver (`sudo systemctl stop roonserver`) before re-running with `--execute`."
            if is_live_library
            else f" Re-run with `--execute` to apply changes to {target_label}."
        )
        print(
            f"\nDry-run preflight passed ({summary['approved_total_actions']} approved actions).{hint}",
            flush=True,
        )
        return 0

    if summary["approved_total_actions"] == 0:
        print("\nNo approved actions to apply; nothing modified.", flush=True)
        return 0

    live_cmd = common + [
        "--apply-live",
        "--i-have-confirmed-live-writes",
        "--backup-dir", str(backup_dir),
        "--ledger-db", str(ledger_db),
        "--max-errors", str(args.max_errors),
    ]
    # Only auto-allow Roon running when strictly writing to an isolated staging directory.
    # Live ~/Music backfill batches require roonserver stopped unless explicitly overridden.
    if (not is_live_library) or getattr(args, "allow_roon_running", False):
        live_cmd.append("--allow-roon-running")

    rc = _run_step(f"Apply approved enrichments to {target_label}", live_cmd)
    if rc != 0:
        raise SystemExit(rc)

    if is_live_library:
        print(
            f"\nApplied cleanly to live library {target_label}. "
            "Restart RoonServer (`sudo systemctl start roonserver`) when ready.",
            flush=True,
        )
    else:
        print(
            f"\nApplied cleanly to {target_label}. Next:\n"
            f"  {sys.executable} {BASE_DIR / 'ingest_incoming.py'} promote --batch-dir {batch_dir} [--execute]",
            flush=True,
        )
    return 0


def cmd_promote(args: argparse.Namespace) -> dict[str, Any]:
    manifest: dict[str, Any] | None = None
    batch_dir: Path | None = None
    if args.batch_dir is not None:
        batch_dir = resolve_batch_dir(args.batch_dir, args.batches_root)
        manifest = load_manifest(batch_dir)
    else:
        try:
            batch_dir = resolve_batch_dir(None, args.batches_root, prefixes=("incoming_",))
            manifest = load_manifest(batch_dir)
        except SystemExit:
            manifest = None

    if manifest and manifest.get("is_live_library"):
        raise SystemExit(
            f"Error: batch {batch_dir} is already a live-library backfill batch (nothing to promote)."
        )

    incoming_dir = (
        args.incoming_dir.expanduser().resolve()
        if args.incoming_dir is not None
        else Path(manifest["incoming_dir"]).expanduser().resolve()
        if manifest
        else DEFAULT_INCOMING_DIR.expanduser().resolve()
    )
    music_dir = (
        args.music_dir.expanduser().resolve()
        if args.music_dir is not None
        else Path(manifest["music_dir"]).expanduser().resolve()
        if manifest
        else DEFAULT_MUSIC_DIR.expanduser().resolve()
    )
    validate_staging_dirs(incoming_dir, music_dir)

    selected_album_ids = parse_album_id_set(getattr(args, "albums", None))
    approved_only = bool(getattr(args, "approved_only", False))
    if (selected_album_ids is not None or approved_only) and (manifest is None or not Path(manifest["prop_db"]).is_file()):
        raise SystemExit(
            "Error: --approved-only and --albums require a staged batch with proposed_enrichment.db."
        )

    units = discover_promotion_units(incoming_dir)
    if not units:
        print(f"No album directories with audio files found in {incoming_dir}.", flush=True)
        return {"mode": "dry_run" if not args.execute else "execute", "promoted": 0, "held_back": 0, "units": []}

    unit_meta: dict[str, dict[str, Any]] = {}
    if manifest is not None and Path(manifest["prop_db"]).is_file():
        unit_meta, all_album_ids = load_unit_batch_status(
            Path(manifest["prop_db"]),
            Path(manifest["ledger_db"]),
            units,
        )
        if selected_album_ids is not None:
            unknown_ids = sorted(selected_album_ids - all_album_ids)
            if unknown_ids:
                raise SystemExit(f"Error: unknown source_album_id(s) in --albums: {unknown_ids}")

    selected_units: list[tuple[Path, Path]] = []
    held_back: list[dict[str, Any]] = []
    for src, rel in units:
        rel_posix = rel.as_posix()
        meta = unit_meta.get(rel_posix)
        if selected_album_ids is not None:
            u_ids = set(meta["album_ids"]) if meta else set()
            if not (u_ids & selected_album_ids):
                held_back.append({"rel": rel_posix, "reason": "not_in_albums_filter"})
                continue
        if approved_only:
            if not meta or not meta["album_ids"]:
                held_back.append({"rel": rel_posix, "reason": "unstaged"})
                continue
            if not meta["all_approved"]:
                held_back.append({
                    "rel": rel_posix,
                    "album_ids": meta["album_ids"],
                    "reason": f"not_approved({','.join(meta['statuses'])})",
                })
                continue
        selected_units.append((src, rel))

    if manifest and not args.force:
        unapplied_units = [
            (rel.as_posix(), unit_meta[rel.as_posix()]["unapplied_approved_files"])
            for _, rel in selected_units
            if rel.as_posix() in unit_meta and unit_meta[rel.as_posix()]["unapplied_approved_files"] > 0
        ]
        if unapplied_units:
            total_unapplied = sum(cnt for _, cnt in unapplied_units)
            sample = ", ".join(f"{r} ({c})" for r, c in unapplied_units[:5])
            raise SystemExit(
                f"SAFETY ABORT: Selected promotion unit(s) still have {total_unapplied} file(s) with approved changes "
                f"that have not been applied yet ({sample}). Run `ingest_incoming.py apply --execute` first "
                "(or pass `--force` to promote anyway)."
            )

    if not selected_units:
        print(f"No album directories eligible for promotion in {incoming_dir} (held_back={len(held_back)}).", flush=True)
        for hb in held_back:
            print(f"  HELD BACK {hb['rel']} ({hb['reason']})", flush=True)
        return {
            "mode": "dry_run" if not args.execute else "execute",
            "promoted": 0,
            "held_back": len(held_back),
            "units": [],
        }

    planned: list[dict[str, Any]] = []
    for src, rel in selected_units:
        dst = music_dir / rel
        if dst.exists():
            raise SystemExit(
                f"SAFETY ABORT: Destination already exists, refusing to overwrite: {dst}"
            )
        flacs = [p for p in find_audio_files(src) if p.suffix.lower() == ".flac"]
        if not args.skip_verify:
            for flac_p in flacs:
                if not audio_io.verify_flac_stream(flac_p):
                    raise SystemExit(f"SAFETY ABORT: FLAC integrity check failed before promote: {flac_p}")

        ad_files = [
            Path(dp) / fn
            for dp, _, fns in os.walk(src)
            for fn in fns
            if _is_appledouble(fn)
        ]
        meta = unit_meta.get(rel.as_posix()) or {}
        planned.append({
            "src": src,
            "dst": dst,
            "rel": rel.as_posix(),
            "album_ids": meta.get("album_ids", []),
            "statuses": meta.get("statuses", ["unstaged"]),
            "flac_verified": len(flacs) if not args.skip_verify else 0,
            "appledouble_files": ad_files,
        })

    if not args.execute:
        print(f"\n=== Promote Preview (DRY-RUN) : {incoming_dir} -> {music_dir} ===")
        for item in planned:
            st_label = ",".join(item["statuses"]) if item["statuses"] else "unstaged"
            print(
                f"  MOVE {item['src']} -> {item['dst']} "
                f"(albums={item['album_ids']}, status={st_label}, "
                f"verified_flacs={item['flac_verified']}, appledouble={len(item['appledouble_files'])})"
            )
        for hb in held_back:
            print(f"  HELD BACK {hb['rel']} ({hb['reason']})")
        print("\nRe-run with `--execute` to perform atomic moves into your library.", flush=True)
        return {
            "mode": "dry_run",
            "promoted": 0,
            "held_back": len(held_back),
            "units": [{"src": str(x["src"]), "dst": str(x["dst"])} for x in planned],
        }

    appledouble_removed = 0
    promoted_list: list[dict[str, str]] = []
    parents_to_prune: set[Path] = set()
    for item in planned:
        src: Path = item["src"]
        dst: Path = item["dst"]
        if args.cleanup_appledouble:
            for ad in item["appledouble_files"]:
                if ad.exists():
                    ad.unlink()
                    appledouble_removed += 1
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.parent.resolve() != incoming_dir.resolve():
            parents_to_prune.add(src.parent.resolve())
        shutil.move(str(src), str(dst))
        promoted_list.append({"src": str(src), "dst": str(dst)})
        print(f"  MOVED {src} -> {dst}", flush=True)

    # Prune empty intermediate artist folders left in incoming_dir
    for parent in sorted(parents_to_prune, key=lambda p: len(p.parts), reverse=True):
        if parent.is_dir() and parent.is_relative_to(incoming_dir) and parent != incoming_dir:
            if not any(parent.iterdir()):
                parent.rmdir()

    # Record promoted destination paths on the batch manifest so `backfill-roon` can target them directly
    if manifest is not None and batch_dir is not None and promoted_list:
        existing_promoted = list(manifest.get("promoted_units") or [])
        for entry in promoted_list:
            if entry["dst"] not in existing_promoted:
                existing_promoted.append(entry["dst"])
        manifest["promoted_units"] = existing_promoted
        manifest["promoted_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
        save_manifest(batch_dir, manifest)

    report = {
        "mode": "execute",
        "promoted": len(promoted_list),
        "held_back": len(held_back),
        "appledouble_removed": appledouble_removed,
        "units": promoted_list,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return report


def cmd_backfill_roon(args: argparse.Namespace) -> Path:
    """Targeted Pass 2 inside `~/Music` to pull Roon Core's editorial WORK/PART & credits into tags."""
    music_dir = args.music_dir.expanduser().resolve()
    cache_db = args.cache_db.expanduser().resolve()
    batches_root = args.batches_root.expanduser().resolve()

    if not music_dir.is_dir():
        raise SystemExit(f"Error: --music-dir does not exist: {music_dir}")

    raw_targets: list[Path] = []
    source_batch_ref: str | None = None
    if args.target:
        raw_targets = list(args.target)
    elif args.from_batch is not None:
        src_bd = resolve_batch_dir(args.from_batch, batches_root)
        src_m = load_manifest(src_bd)
        promoted = src_m.get("promoted_units") or []
        if not promoted:
            raise SystemExit(
                f"Error: batch {src_bd} has no recorded promoted_units. "
                "Promote it with `--execute` first, or pass `--target <album_dir>`."
            )
        raw_targets = [Path(p) for p in promoted]
        source_batch_ref = str(src_bd)
        if args.music_dir == DEFAULT_MUSIC_DIR and src_m.get("music_dir"):
            music_dir = Path(src_m["music_dir"]).expanduser().resolve()
    else:
        src_bd, src_m = resolve_latest_promoted_batch(batches_root)
        raw_targets = [Path(p) for p in src_m["promoted_units"]]
        source_batch_ref = str(src_bd)
        if args.music_dir == DEFAULT_MUSIC_DIR and src_m.get("music_dir"):
            music_dir = Path(src_m["music_dir"]).expanduser().resolve()

    resolved_targets: list[Path] = []
    seen_targets: set[Path] = set()
    for t in raw_targets:
        cand = t.expanduser()
        rt = cand.resolve() if cand.is_absolute() else (music_dir / cand).resolve()
        if not rt.is_dir():
            raise SystemExit(f"Error: backfill target directory does not exist: {rt}")
        if not rt.is_relative_to(music_dir) or rt == music_dir:
            raise SystemExit(
                f"SAFETY ABORT: backfill target ({rt}) must be a specific album subdirectory inside --music-dir ({music_dir})."
            )
        if not find_audio_files(rt):
            raise SystemExit(f"Error: no audio files found under target directory: {rt}")
        if rt not in seen_targets:
            seen_targets.add(rt)
            resolved_targets.append(rt)

    if args.batch_dir is not None:
        batch_dir = args.batch_dir.expanduser().resolve()
    else:
        stamp = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        batch_dir = batches_root / f"backfill_roon_{stamp}"

    if paths_overlap(batch_dir, music_dir):
        raise SystemExit(f"SAFETY ABORT: --batch-dir ({batch_dir}) overlaps --music-dir ({music_dir}).")

    batch_dir.mkdir(parents=True, exist_ok=True)
    catalog_db = batch_dir / "backfill_catalog.db"
    prop_db = batch_dir / "proposed_enrichment.db"
    backup_dir = batch_dir / "backups"
    ledger_db = batch_dir / "execution_ledger.db"

    py = sys.executable
    steps_run: list[str] = []

    # 1. Scoped read-only catalog of ONLY the target album folder(s) inside ~/Music
    cat_cmd = [
        py,
        str(BASE_DIR / "catalog_music.py"),
        "--music-dir", str(music_dir),
        "--db", str(catalog_db),
    ]
    for rt in resolved_targets:
        cat_cmd.extend(["--only-dir", str(rt)])
    rc = _run_step(f"1/5 Scoped catalog ({len(resolved_targets)} target folder(s) under {music_dir})", cat_cmd)
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append("catalog_music:scoped")

    # 2. Build albums table (+ optional online sources; default `none` since Pass 1 already reconciled online IDs)
    sources = "none" if args.offline else args.sources
    recon_cmd = [
        py,
        str(BASE_DIR / "reconcile_catalogs.py"),
        "--db", str(catalog_db),
        "--cache", str(cache_db),
        "--sources", sources,
    ]
    recon_env: dict[str, str] = {}
    discogs_tok = args.discogs_token or os.environ.get("DISCOGS_TOKEN")
    if discogs_tok and not args.offline:
        recon_env["DISCOGS_TOKEN"] = discogs_tok
    rc = _run_step(f"2/5 Build albums & catalog matches (sources={sources})", recon_cmd, extra_env=recon_env)
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append(f"reconcile_catalogs:{sources}")

    # 3. Live Roon Core reconciliation against local roon-remote Browse API
    roon_url = args.roon_url or DEFAULT_ROON_URL
    if not args.skip_roon:
        rc = _run_step(
            f"3/5 Reconcile against local Roon Core ({roon_url})",
            [
                py,
                str(BASE_DIR / "reconcile_roon.py"),
                "--db", str(catalog_db),
                "--roon-url", roon_url,
            ],
        )
        if rc != 0:
            raise SystemExit(rc)
        steps_run.append("reconcile_roon")
    else:
        print("\n==> [3/5 Roon reconciliation] skipped by --skip-roon.", flush=True)

    # 4. Optional Gemini Decisions API adjudication
    gemini_key = args.gemini_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if args.offline or args.skip_gemini:
        print("\n==> [4/5 Gemini adjudication] skipped by flag (heuristic review mode).", flush=True)
    elif not gemini_key:
        print("\n==> [4/5 Gemini adjudication] skipped (GEMINI_API_KEY not set; heuristic review mode).", flush=True)
    else:
        gem_cmd = [
            py,
            str(BASE_DIR / "adjudicate_gemini_decision.py"),
            "--db", str(catalog_db),
            "--cache", str(cache_db),
        ]
        if args.gemini_model:
            gem_cmd.extend(["--model", args.gemini_model])
        rc = _run_step(
            "4/5 Gemini Decisions adjudication",
            gem_cmd,
            extra_env={"GEMINI_API_KEY": gemini_key},
        )
        if rc != 0:
            raise SystemExit(rc)
        steps_run.append("adjudicate_gemini_decision")

    # 5. Build staged proposals with Roon WORK/SECTION/PART & per-track credits
    rc = _run_step(
        "5/5 Build proposed_enrichment.db",
        [
            py,
            str(BASE_DIR / "build_proposed_enrichment.py"),
            "--source-db", str(catalog_db),
            "--cache-db", str(cache_db),
            "--out-db", str(prop_db),
            *(["--short-titles"] if getattr(args, "short_titles", False) else []),
        ],
    )
    if rc != 0:
        raise SystemExit(rc)
    steps_run.append("build_proposed_enrichment")

    manifest = {
        "created_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "batch_type": "backfill_roon",
        "is_live_library": True,
        "music_dir": str(music_dir),
        "target_dirs": [str(rt) for rt in resolved_targets],
        "source_incoming_batch": source_batch_ref,
        "batch_dir": str(batch_dir),
        "catalog_db": str(catalog_db),
        "prop_db": str(prop_db),
        "cache_db": str(cache_db),
        "backup_dir": str(backup_dir),
        "ledger_db": str(ledger_db),
        "offline": bool(args.offline),
        "with_roon": not bool(args.skip_roon),
        "roon_url": roon_url,
        "steps_run": steps_run,
    }
    save_manifest(batch_dir, manifest)
    print_batch_summary(batch_dir, prop_db)

    if args.review:
        _launch_review(batch_dir, manifest, bind=args.bind, port=args.port)
    else:
        print(
            f"\nNext steps (LIVE library backfill — stop roonserver before `--execute`):\n"
            f"  1) Review:   {py} {BASE_DIR / 'ingest_incoming.py'} review --batch-dir {batch_dir}\n"
            f"  2) Preflight:{py} {BASE_DIR / 'ingest_incoming.py'} apply --batch-dir {batch_dir}\n"
            f"  3) Apply:    sudo systemctl stop roonserver && "
            f"{py} {BASE_DIR / 'ingest_incoming.py'} apply --batch-dir {batch_dir} --execute && "
            f"sudo systemctl start roonserver",
            flush=True,
        )
    return batch_dir


def cmd_rollback(args: argparse.Namespace) -> int:
    batch_dir = resolve_batch_dir(args.batch_dir, args.batches_root)
    manifest = load_manifest(batch_dir)
    is_live_library = bool(manifest.get("is_live_library", False))
    if not is_live_library:
        validate_staging_dirs(Path(manifest["incoming_dir"]), Path(manifest["music_dir"]), batch_dir)

    cmd = [
        sys.executable,
        str(BASE_DIR / "apply_enrichment.py"),
        "--rollback",
        "--ledger-db", manifest["ledger_db"],
    ]
    if (not is_live_library) or getattr(args, "allow_roon_running", False):
        cmd.append("--allow-roon-running")
    if args.albums:
        cmd.extend(["--albums", args.albums])
    rc = _run_step(f"Rollback batch {batch_dir.name}", cmd)
    if rc != 0:
        raise SystemExit(rc)
    return 0


def _prompt_yes_no(prompt: str) -> bool:
    try:
        ans = input(f"{prompt} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return ans in ("y", "yes")


def cmd_run(args: argparse.Namespace) -> int:
    args.review = True
    batch_dir = cmd_stage(args)
    manifest = load_manifest(batch_dir)
    summary = print_batch_summary(batch_dir, Path(manifest["prop_db"]))

    if summary["approved_total_actions"] > 0:
        apply_ns = argparse.Namespace(
            batch_dir=batch_dir,
            batches_root=args.batches_root,
            phase=args.phase,
            albums=None,
            no_split_multivalue=args.no_split_multivalue,
            max_errors=args.max_errors,
            execute=False,
        )
        cmd_apply(apply_ns)
        if _prompt_yes_no(f"Apply {summary['approved_total_actions']} approved action(s) to {manifest['incoming_dir']}?"):
            apply_ns.execute = True
            cmd_apply(apply_ns)
        else:
            print("Stopped before live apply. Resume anytime with `ingest_incoming.py apply --execute`.", flush=True)
            return 0
    else:
        print("\nNo changes were approved in the review UI; skipping apply.", flush=True)

    approved_album_cnt = sum(1 for a in summary["albums"] if a["review_status"] == "approved")
    partial_batch = 0 < approved_album_cnt < summary["album_count"]
    if partial_batch:
        print(
            f"\nPartial batch review detected ({approved_album_cnt}/{summary['album_count']} albums approved); "
            "promoting approved albums only and keeping the rest in staging.",
            flush=True,
        )

    promote_ns = argparse.Namespace(
        batch_dir=batch_dir,
        batches_root=args.batches_root,
        incoming_dir=None,
        music_dir=None,
        albums=None,
        approved_only=partial_batch,
        execute=False,
        cleanup_appledouble=args.cleanup_appledouble,
        skip_verify=args.skip_verify,
        force=False,
    )
    cmd_promote(promote_ns)
    if _prompt_yes_no(f"Move verified album(s) into {manifest['music_dir']}?"):
        promote_ns.execute = True
        cmd_promote(promote_ns)
    else:
        print("Albums left in staging. Promote anytime with `ingest_incoming.py promote --execute`.", flush=True)
    return 0


def _add_stage_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--incoming-dir", type=Path, default=DEFAULT_INCOMING_DIR, help="Staging directory outside ~/Music (default: ~/Music_Incoming).")
    p.add_argument("--music-dir", type=Path, default=DEFAULT_MUSIC_DIR, help="Target Roon library directory (default: ~/Music).")
    p.add_argument("--batch-dir", type=Path, default=None, help="Explicit output directory for batch DBs & backups.")
    p.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT, help="Parent directory for auto-named incoming_* batches.")
    p.add_argument("--cache-db", type=Path, default=DEFAULT_CACHE_DB, help="Shared HTTP/AcoustID/Gemini cache SQLite DB.")
    p.add_argument("--offline", action="store_true", help="Zero-network mode: local album grouping + hygiene rules only (no online APIs).")
    p.add_argument("--sources", default="deezer,musicbrainz,itunes,discogs", help="Comma-separated online sources for reconcile_catalogs.py.")
    p.add_argument("--discogs-token", default=None, help="Optional Discogs token (or set DISCOGS_TOKEN).")
    p.add_argument("--acoustid-key", default=None, help="Optional AcoustID key (or set ACOUSTID_API_KEY).")
    p.add_argument("--skip-acoustid", action="store_true", help="Skip AcoustID even if ACOUSTID_API_KEY is set.")
    p.add_argument(
        "--with-roon",
        action="store_true",
        help="Also run reconcile_roon.py against local Roon Core (useful if a Qobuz/TIDAL twin is already in Roon).",
    )
    p.add_argument("--roon-url", default=DEFAULT_ROON_URL, help=f"Local roon-remote daemon URL (default: {DEFAULT_ROON_URL}).")
    p.add_argument("--gemini-key", default=None, help="Optional Gemini API key (or set GEMINI_API_KEY).")
    p.add_argument("--gemini-model", default=None, help="Optional Gemini Decision model override.")
    p.add_argument("--skip-gemini", action="store_true", help="Skip Gemini adjudication even if GEMINI_API_KEY is set.")
    p.add_argument("--short-titles", action="store_true", help="Propose short classical TITLEs for small displays; WORK and PART keep the full names.")
    p.add_argument("--bind", default="127.0.0.1", help="Review UI bind address (default: 127.0.0.1).")
    p.add_argument("--port", type=int, default=8780, help="Review UI HTTP port (default: 8780).")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Quarantine-first CD rip & digital download ingest wrapper for ~/Music_Incoming."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_stage = sub.add_parser("stage", help="Catalog, reconcile, and build proposed_enrichment.db for ~/Music_Incoming.")
    _add_stage_args(p_stage)
    p_stage.add_argument("--review", action="store_true", help="Open review_ui.py immediately after staging.")

    p_rev = sub.add_parser("review", help="Launch review_ui.py for the latest (or specified) batch.")
    p_rev.add_argument("--batch-dir", type=Path, default=None)
    p_rev.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT)
    p_rev.add_argument("--bind", default="127.0.0.1")
    p_rev.add_argument("--port", type=int, default=8780)

    p_app = sub.add_parser("apply", help="Preflight (--dry-run default) or --execute approved edits in ~/Music_Incoming.")
    p_app.add_argument("--batch-dir", type=Path, default=None)
    p_app.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT)
    p_app.add_argument("--phase", choices=VALID_PHASES, default="all")
    p_app.add_argument("--albums", default=None, help="Optional comma-separated source_album_ids filter.")
    p_app.add_argument("--no-split-multivalue", action="store_true")
    p_app.add_argument("--max-errors", type=int, default=1)
    p_app.add_argument("--execute", action="store_true", help="Execute live writes (default is dry-run).")
    p_app.add_argument(
        "--allow-roon-running",
        action="store_true",
        help="Bypass roonserver inactive check on live ~/Music backfill batches (NOT recommended).",
    )

    p_pro = sub.add_parser("promote", help="Verify and move finished album folders into ~/Music (--dry-run default).")
    p_pro.add_argument("--batch-dir", type=Path, default=None)
    p_pro.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT)
    p_pro.add_argument("--incoming-dir", type=Path, default=None)
    p_pro.add_argument("--music-dir", type=Path, default=None)
    p_pro.add_argument("--albums", default=None, help="Optional comma-separated source_album_ids filter to promote a subset of a batch.")
    p_pro.add_argument(
        "--approved-only",
        action="store_true",
        help="Promote only album/box-set units whose staged rows are all review_status='approved' (hold back pending/unreviewed albums in staging).",
    )
    p_pro.add_argument("--execute", action="store_true", help="Actually move album folders into ~/Music (default is dry-run).")
    p_pro.add_argument("--cleanup-appledouble", action="store_true", help="Delete macOS ._* and .DS_Store files on --execute.")
    p_pro.add_argument("--skip-verify", action="store_true", help="Skip `flac -t --silent` integrity check before move.")
    p_pro.add_argument("--force", action="store_true", help="Allow promote even if approved tags have not been applied yet.")

    p_bf = sub.add_parser(
        "backfill-roon",
        help="Targeted Pass 2 inside ~/Music to bake Roon editorial WORK/SECTION/PART & credits back into tags.",
    )
    p_bf.add_argument(
        "--target",
        action="append",
        type=Path,
        default=None,
        help="Specific album subdirectory inside --music-dir (repeatable; defaults to promoted units from latest incoming batch).",
    )
    p_bf.add_argument("--from-batch", type=Path, default=None, help="Incoming batch directory whose promoted_units should be backfilled.")
    p_bf.add_argument("--music-dir", type=Path, default=DEFAULT_MUSIC_DIR, help="Roon library root (default: ~/Music).")
    p_bf.add_argument("--batch-dir", type=Path, default=None, help="Explicit output directory for backfill DBs & backups.")
    p_bf.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT)
    p_bf.add_argument("--cache-db", type=Path, default=DEFAULT_CACHE_DB)
    p_bf.add_argument("--roon-url", default=DEFAULT_ROON_URL, help=f"Local roon-remote daemon URL (default: {DEFAULT_ROON_URL}).")
    p_bf.add_argument("--skip-roon", action="store_true", help="Skip reconcile_roon.py (mainly for offline/test runs).")
    p_bf.add_argument(
        "--sources",
        default="none",
        help="Online sources for reconcile_catalogs.py during backfill (default: none; pass deezer,musicbrainz,itunes to re-query).",
    )
    p_bf.add_argument("--offline", action="store_true", help="Skip external online sources & Gemini (still queries local Roon unless --skip-roon).")
    p_bf.add_argument("--discogs-token", default=None)
    p_bf.add_argument("--gemini-key", default=None)
    p_bf.add_argument("--gemini-model", default=None)
    p_bf.add_argument("--skip-gemini", action="store_true")
    p_bf.add_argument("--short-titles", action="store_true", help="Propose short classical TITLEs for small displays; WORK and PART keep the full names.")
    p_bf.add_argument("--review", action="store_true", help="Open review_ui.py immediately after staging the backfill batch.")
    p_bf.add_argument("--bind", default="127.0.0.1")
    p_bf.add_argument("--port", type=int, default=8780)

    p_rb = sub.add_parser("rollback", help="Roll back files applied in a batch via execution_ledger.db.")
    p_rb.add_argument("--batch-dir", type=Path, default=None)
    p_rb.add_argument("--batches-root", type=Path, default=DEFAULT_BATCHES_ROOT)
    p_rb.add_argument("--albums", default=None)
    p_rb.add_argument(
        "--allow-roon-running",
        action="store_true",
        help="Bypass roonserver inactive check when rolling back a live ~/Music backfill batch.",
    )

    p_run = sub.add_parser("run", help="Guided end-to-end flow: stage -> review -> apply -> promote.")
    _add_stage_args(p_run)
    p_run.add_argument("--phase", choices=VALID_PHASES, default="all")
    p_run.add_argument("--no-split-multivalue", action="store_true")
    p_run.add_argument("--max-errors", type=int, default=1)
    p_run.add_argument("--cleanup-appledouble", action="store_true")
    p_run.add_argument("--skip-verify", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "stage":
        cmd_stage(args)
        return 0
    if args.command == "review":
        cmd_review(args)
        return 0
    if args.command == "apply":
        return cmd_apply(args)
    if args.command == "promote":
        cmd_promote(args)
        return 0
    if args.command == "backfill-roon":
        cmd_backfill_roon(args)
        return 0
    if args.command == "rollback":
        return cmd_rollback(args)
    if args.command == "run":
        return cmd_run(args)
    parser.error(f"Unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    sys.exit(main())
