---
name: music-enrichment
description: >-
  Runbook for enriching, verifying, and organizing local lossless music libraries
  (FLAC, DSF/DSD, ALAC, AAC M4A) with this repository's pipeline. Use when the
  user asks to ingest CD rips or digital downloads (single or batch), enrich or
  audit music tags, fix classical WORK/PART hierarchy or artist separation in
  Roon, convert or repair multi-disc box sets, backfill Roon metadata into files,
  or roll back tag writes.
---

# Music Tags Enrichment Workflow

Use this repository's consolidated scripts via `.venv/bin/python` from the repository root. Refer to [README.md](../../../README.md) for installation and full CLI flags.

## Non-Negotiable Safety Invariants

1. **Confirm local files exist first.** Before proposing edits for an album, verify audio files exist on disk in `<music_dir>` or `<music_dir>_incoming`. Streaming-only Roon favorites (Qobuz/TIDAL with no local files) cannot be edited by this pipeline—report that and stop.
2. **Never write without dry-run and explicit human approval.** Every write path must run read-only preflight (`--dry-run`) first and write only approved rows (`review_decision = 'approved'`).
3. **Never write to a watched `<music_dir>` while `roonserver` is active.** Do not pass `--allow-roon-running` for live library writes; reserve it strictly for unwatched staging folders (`<music_dir>_incoming`).
4. **Reuse core modules—do not spawn one-off scripts.** Use `ingest_incoming.py`, `boxset_tool.py`, `apply_enrichment.py`, `catalog_music.py --only-dir`, and `audio_io.py`. If a genuine reusable gap exists, patch the core module and add a test under `tests/`.
5. **Preserve bit-exact audio and secrets hygiene.**
   - Never transcode native 1-bit DSD (`.dsf`). Verify DSD payload integrity with `audio_io.dsf_audio_fingerprint`.
   - Verify FLAC integrity with `audio_io.verify_flac_stream` (`flac -t --silent`) and unchanged audio MD5.
   - Verify ALAC→FLAC and MP4 audio with `audio_io.decoded_pcm_md5` (`ffmpeg -map 0:a:0 -f md5`, which ignores attached cover art).
   - Pass optional API keys (`DISCOGS_TOKEN`, `ACOUSTID_API_KEY`, `GEMINI_API_KEY`) only via environment variables—never hardcode or persist them on disk.

## Task Router

Select the narrowest workflow that fits the user's request:

### 1. Ingest CD Rips or Digital Downloads (Single or Batch)
Use `ingest_incoming.py` against an unwatched staging folder (`<music_dir>_incoming`, kept strictly outside `<music_dir>`):

1. Check that `<music_dir>_incoming` contains album subfolders (never loose audio files at root). For multi-disc CD rips, ensure each disc sits in `CD01/`, `CD02/`, … subfolders.
2. Stage the batch:
   ```bash
   .venv/bin/python ingest_incoming.py stage \
     --incoming-dir <music_dir>_incoming --music-dir <music_dir> \
     [--with-roon] [--offline] [--skip-acoustid] [--skip-gemini]
   ```
   - Use `--with-roon` if a streaming twin already exists in local Roon Core.
   - Use `--offline` for zero-network local hygiene, credit separation, and classical parsing.
3. Have the user review and approve changes in the web UI:
   ```bash
   .venv/bin/python ingest_incoming.py review
   ```
4. Preflight (`--dry-run` default), then apply after confirmation:
   ```bash
   .venv/bin/python ingest_incoming.py apply [--albums 1,3] [--phase all]
   .venv/bin/python ingest_incoming.py apply --execute [--albums 1,3] [--phase all]
   ```
5. Preview promotion, then promote verified albums atomically into `<music_dir>`:
   ```bash
   .venv/bin/python ingest_incoming.py promote --approved-only
   .venv/bin/python ingest_incoming.py promote --approved-only --execute [--cleanup-appledouble]
   ```
   - For multi-album batches reviewed in waves, always prefer `--approved-only` (or `--albums <ids>`) so pending, `needs_edit`, and partially approved multi-disc sets remain safely in staging.

### 2. Post-Import Roon Classical Backfill (Pass 2)
When complex classical albums need Roon Core's editorial `WORK`/`SECTION`/`PART`, bare-movement `TITLE` expansions, or per-track composer/conductor credits written permanently into local files *after* Roon imports and identifies them:

1. Run a scoped backfill batch (scans only the promoted or `--target` subfolder(s), never the entire library):
   ```bash
   .venv/bin/python ingest_incoming.py backfill-roon \
     --music-dir <music_dir> [--target "Artist/Album"] [--review]
   ```
2. Run preflight (`ingest_incoming.py apply`), confirm the user has stopped `roonserver`, then execute and restart `roonserver`:
   ```bash
   sudo systemctl stop roonserver
   .venv/bin/python ingest_incoming.py apply --execute
   sudo systemctl start roonserver
   ```

### 3. Multi-Disc Box-Set Standardization
Use `boxset_tool.py` for flattening/splitting (`flat_split`), merging legacy folders (`consolidate`), or retagging (`in_place`) across FLAC, DSF, and MP4/M4A:

1. Generate a starter spec with `--print-example-spec`, populate discs/tags/covers/optional MusicBrainz JSON, and preview:
   ```bash
   .venv/bin/python boxset_tool.py --spec <spec.json> --dry-run [--verify-acoustid "$ACOUSTID_API_KEY"]
   ```
2. After user approval (and pausing `roonserver` if targeting `<music_dir>`), apply with backups outside `<music_dir>`:
   ```bash
   .venv/bin/python boxset_tool.py --spec <spec.json> --apply --backup-dir backups/<run> [--cleanup-appledouble]
   ```

### 4. Full-Library Enrichment & Classical Work/Part Polish Pass
Run when auditing or enriching an entire `<music_dir>` — always **capture full cloud data from all sources (including Roon) first, enrich & verify accuracy second, and switch Roon Import Settings last**:
1. **Temporarily switch Roon to Full Cloud (`Prefer Roon`):** Have the user set Roon **Settings → Library → Import Settings** (Album/Track titles, Composition/part grouping, Dates, Credits) to `Prefer Roon` and let Roon reindex so Roon Browse returns true cloud metadata rather than echoing local file tags.
2. **Capture full cloud data (strictly read-only):**
   - `catalog_music.py --music-dir <music_dir> --db music_catalog.db`
   - `reconcile_catalogs.py` (`--sources none` for offline) → optional `reconcile_acoustid.py` → `reconcile_roon.py` (or targeted `RoonBrowseClient` snapshot against live Roon Full Cloud) → optional `adjudicate_gemini_decision.py`.
3. **Stage, cross-check, & ensure accuracy:**
   - `build_proposed_enrichment.py` (add `--polish-classical-works` alongside full enrichment, or `--classical-polish-only` for a focused classical `WORK`/`SECTION`/`PART`/`TITLE` + Roon-native `RECORDINGDATE`/`RECORDINGLOCATION`/`LIVE`/`DISCSUBTITLE`/`ARRANGER` batch; `--no-preserve-nicknames` disables nickname preservation).
   - Cross-check staged proposals against Roon Full Cloud + external sources (catching wrong composers, catalog IDs, or missing arrangers while rejecting Roon Cloud errors/typos), and audit **Roon UI multi-part visibility** (0 unexpected work splits; no lost `(Live)`, arrangement qualifiers, or recording context hidden in `TITLE`-only fields).
   - Review and approve in `review_ui.py`.
4. **Preflight & live apply:** `apply_enrichment.py --dry-run` → optional `--sandbox-dir` pilot → stop `roonserver` → phased `--apply-live --i-have-confirmed-live-writes --backup-dir <dir> --ledger-db <path>` → verify `0` failures & bit-exact hashes → restart `roonserver` → re-catalog into `music_catalog_post.db`.
5. **Final step — Switch Roon Import Settings & spot-check:** Have the user switch Roon **Settings → Library → Import Settings** to the production `Prefer file` + `Merge Roon and file` profile (below), wait ~15–30s, and run a read-only Roon Browse spot-check on updated albums and composer composition counts.

### 5. Debugging Single-Album Tag or Roon Issues
1. Inspect the album strictly read-only on disk (or via `catalog_music.py --only-dir <album_dir> --db <tmp.db>`).
2. Check live Roon Browse API (`http://127.0.0.1:9335`, read-only isolated `multi_session_key`) if Roon display differs from embedded tags; verify whether the mismatch comes from Roon cloud metadata or file tags before editing anything.
3. Verify root causes against these project tagging policies before patching:
   - `DATE` = edition release/reissue date (unified across box-set discs); `ORIGINALDATE` = original recording/first-release year; per-track performance metadata uses Roon-native `RECORDINGDATE`, `RECORDINGLOCATION`, `LIVE=1`, and `DISCSUBTITLE`.
   - Performers in `ARTIST`/`ALBUMARTIST`; non-performing composers strictly in per-track `COMPOSER`; production and arrangement roles separated into `PRODUCER`/`ENGINEER`/`ARRANGER`.
   - Native multi-value fields on Vorbis and ID3v2.4, respecting `audio_io.NEVER_SPLIT`.
   - Dual classical schema: `WORK`, `SECTION`, numbered `PART` (Roon) + unnumbered `MOVEMENTNAME`, `MOVEMENTNUMBER`, `MOVEMENTTOTAL`, `GROUPING` (Apple/Picard).
   - **Roon UI multi-part visibility rule:** When both `WORK` and `PART` are present, Roon displays `WORK` → `SECTION` → `PART` and **hides `TITLE`** on the album tracklist. Never drop meaningful performance/arrangement context (e.g., `(Live)` on mixed studio/live albums, or orchestral arrangement qualifiers) solely into `TITLE` without keeping it visible in `WORK`/`PART` or Roon-native tags.
   - **Recommended Roon Import Settings:** `Prefer file` for Album Title/Artist/Composition grouping/Dates/Labels/Disc title & year/Track title/Recording location & start date/Main performer/Composer/Conductor; `Prefer best` for Artwork; `Merge Roon and file` for Other performer/Ensemble/Production credits.

## Validation & Rollback

- **Before and after code edits:** run `.venv/bin/python -m unittest discover -s tests -v` and confirm all tests pass.
- **After live apply:** confirm `0` failed files in `execution_ledger.db` and `flac -t --silent` / PCM MD5 / DSD SHA-256 verification passed.
- **Rollback:** restore via `ingest_incoming.py rollback --batch-dir <path>` or `apply_enrichment.py --rollback --ledger-db <path> [--albums ...] [--mirror-dir ...]`.
