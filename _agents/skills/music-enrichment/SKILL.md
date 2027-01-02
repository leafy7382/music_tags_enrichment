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

# Music Tags Enrichment Runbook

Run all scripts with `.venv/bin/python` from the repository root. See [README.md](../../../README.md) for installation and full CLI flags.

## Safety Invariants

1. **Confirm local files exist first.** Verify audio files exist in `<music_dir>` or `<music_dir>_incoming` before proposing edits. Streaming-only Roon favorites (Qobuz/TIDAL) cannot be edited—report that and stop.
2. **Dry-run and human approval before every write.** Always run `--dry-run` first and write only rows with `review_decision = 'approved'`.
3. **Never write to `<music_dir>` while `roonserver` is active.** Reserve `--allow-roon-running` strictly for unwatched staging folders (`<music_dir>_incoming`).
4. **Reuse core modules.** Use `ingest_incoming.py`, `boxset_tool.py`, `apply_enrichment.py`, `catalog_music.py --only-dir`, `build_proposed_enrichment.py`, and `audio_io.py` instead of writing one-off scripts. When fixing a reusable gap, patch the core module and add tests under `tests/`.
5. **Keep audio bit-exact and secrets out of files.**
   - Never transcode `.dsf`; verify DSD payload with `audio_io.dsf_audio_fingerprint`.
   - Verify FLAC with `audio_io.verify_flac_stream` (`flac -t --silent`) and unchanged audio MD5.
   - Verify ALAC→FLAC and MP4 audio with `audio_io.decoded_pcm_md5` (`ffmpeg -map 0:a:0 -f md5`).
   - Pass API keys (`DISCOGS_TOKEN`, `ACOUSTID_API_KEY`, `GEMINI_API_KEY`) only via environment variables.

## Workflows

### 1. Ingest CD Rips or Digital Downloads (`ingest_incoming.py`)
Use against an unwatched staging folder (`<music_dir>_incoming`, outside `<music_dir>`):

1. Confirm `<music_dir>_incoming` contains album subfolders (no loose audio files at root; multi-disc sets in `CD01/`, `CD02/`, …).
2. Stage:
   ```bash
   .venv/bin/python ingest_incoming.py stage \
     --incoming-dir <music_dir>_incoming --music-dir <music_dir> \
     [--with-roon] [--offline] [--skip-acoustid] [--skip-gemini]
   ```
   - `--with-roon`: match against a streaming twin already in local Roon Core (streaming albums have no file tags, so Roon returns Roon Cloud metadata even while global Import Settings stay on `Prefer file`).
   - `--offline`: local hygiene, credit splitting, and classical parsing only.
3. Review and approve in the web UI:
   ```bash
   .venv/bin/python ingest_incoming.py review
   ```
4. Preflight (`--dry-run` default), then execute:
   ```bash
   .venv/bin/python ingest_incoming.py apply [--albums 1,3] [--phase all]
   .venv/bin/python ingest_incoming.py apply --execute [--albums 1,3] [--phase all]
   ```
5. Preview and promote approved albums into `<music_dir>`:
   ```bash
   .venv/bin/python ingest_incoming.py promote --approved-only
   .venv/bin/python ingest_incoming.py promote --approved-only --execute [--cleanup-appledouble]
   ```
   - Prefer `--approved-only` (or `--albums <ids>`) for multi-album batches so pending, `needs_edit`, or partially approved multi-disc sets stay in staging.

### 2. Post-Import Roon Classical Backfill (Pass 2)
Use when newly imported local classical albums need Roon Cloud's `WORK`/`SECTION`/`PART` and per-track credits written into files **without changing global Import Settings**:

1. Have the user select the new album(s) in Roon **Recently Added** / **Albums** (multi-select works for batches) → **Edit → Metadata Preference** → set **Title**, **Track's Title**, **Multi-Part Composition Grouping**, and **Credits** to **Prefer Roon** → **Save**. *(Updates only those albums in seconds; the rest of the library stays on `Prefer file`.)*
2. Run a scoped backfill batch (scans only promoted or `--target` subfolder(s); `reconcile_roon.py` warns automatically if Roon echoes local titles unchanged):
   ```bash
   .venv/bin/python ingest_incoming.py backfill-roon \
     --music-dir <music_dir> [--target "Artist/Album"] [--review]
   ```
3. Run preflight (`ingest_incoming.py apply`), stop `roonserver`, execute, and restart `roonserver`:
   ```bash
   sudo systemctl stop roonserver
   .venv/bin/python ingest_incoming.py apply --execute
   sudo systemctl start roonserver
   ```
4. Have the user select those same album(s) in Roon → **Edit → Metadata Preference** → revert to library defaults (`Prefer file` / `Merge`) → **Save**.

### 3. Multi-Disc Box Sets (`boxset_tool.py`)
Supports `flat_split`, `consolidate`, and `in_place` layouts across FLAC, DSF, and MP4/M4A:

1. Create a spec from `--print-example-spec` and preview:
   ```bash
   .venv/bin/python boxset_tool.py --spec <spec.json> --dry-run [--verify-acoustid "$ACOUSTID_API_KEY"]
   ```
2. After approval (with `roonserver` stopped if targeting `<music_dir>`), apply with backups outside `<music_dir>`:
   ```bash
   .venv/bin/python boxset_tool.py --spec <spec.json> --apply --backup-dir backups/<run> [--cleanup-appledouble]
   ```

### 4. Full-Library Enrichment & Classical Polish (6-Step Lifecycle)
Always gather full cloud data from all sources (including Roon) first, verify accuracy second, apply with `roonserver` stopped, and switch Roon Import Settings **last**:

1. **Catalog & gather cloud data (read-only):** Have the user temporarily set Roon **Settings → Library → Import Settings** (album/track titles, composition/part grouping, dates, credits) to **Prefer Roon** and wait for reindexing so Roon Browse returns true cloud data rather than echoing local tags. Run `catalog_music.py`, `reconcile_catalogs.py` (`--sources none` for offline), optional `reconcile_acoustid.py`, and `reconcile_roon.py` (or a targeted `RoonBrowseClient` snapshot).
2. **Release adjudication (optional):** Run `adjudicate_gemini_decision.py`.
3. **Stage & cross-check (read-only):** Run `build_proposed_enrichment.py` (`--polish-classical-works` alongside full enrichment, or `--classical-polish-only` for classical work/part/title and Roon-native tag cleanup; `--no-preserve-nicknames` omits copying quoted nicknames from `TITLE`; `--short-titles`, also on `ingest_incoming.py stage`, proposes short composer-first `TITLE`s and is opt-in). Approve a short `TITLE` only together with its `WORK` and `PART`. Cross-check against Roon Full Cloud and external catalogs (keep factual fixes, reject cloud errors/typos), and verify zero unexpected work splits and no lost Roon UI visibility on multi-part tracks.
4. **Human review:** Approve changes in `review_ui.py`.
5. **Apply & verify:** Run `apply_enrichment.py --dry-run` (and optional `--sandbox-dir` pilot) → stop `roonserver` → run `--apply-live --i-have-confirmed-live-writes --backup-dir <dir> --ledger-db <path>` → verify `0` failures and unchanged audio hashes → restart `roonserver` → re-catalog into `music_catalog_post.db`.
6. **Switch Roon Import Settings & spot-check:** Have the user switch Roon to the production profile below, wait ~15–30 seconds, and spot-check updated albums and composer composition counts via read-only Roon Browse.

### 5. Debugging Single-Album Tag or Roon Issues
1. Inspect files read-only on disk or via `catalog_music.py --only-dir <album_dir> --db <tmp.db>`.
2. Query live Roon Browse API (`http://127.0.0.1:9335`, isolated `multi_session_key`) to separate Roon cloud display from embedded tags before editing.
3. Check against project tagging rules:
   - `DATE` = edition release/reissue date (unified across box-set discs); `ORIGINALDATE` = original release/recording year; per-track performance metadata uses `RECORDINGDATE`, `RECORDINGLOCATION`, `LIVE=1`, and `DISCSUBTITLE`.
   - Performers in `ARTIST`/`ALBUMARTIST`; non-performing composers strictly in `COMPOSER`; production and arrangement roles in `PRODUCER`/`ENGINEER`/`ARRANGER`.
   - Native multi-value fields on Vorbis and ID3v2.4, respecting `audio_io.NEVER_SPLIT`.
   - Dual classical schema: `WORK`, `SECTION`, numbered `PART` (Roon) + unnumbered `MOVEMENTNAME`, `MOVEMENTNUMBER`, `MOVEMENTTOTAL`, `GROUPING` (Apple/Picard).
   - **Roon UI multi-part rule:** When both `WORK` and `PART` are set, Roon renders `WORK` → `SECTION` → `PART` and hides `TITLE` on the album screen. Keep `(Live)` on mixed studio/live albums and arrangement qualifiers visible in `WORK`/`PART` or Roon-native tags rather than `TITLE` alone.

## Recommended Roon Import Settings (Production)

Apply in Roon **Settings → Library → Import Settings** after enrichment is verified:

- **Prefer file:** Album `Title`, `Album artist`, `Composition/part grouping`, `Original release date`, `Release date`, `Labels`, `Product code`, `Catalog number`; Disc `Disc title`, `Disc year` (`Display disc metadata: Display`); Track `Track's title`, `Track's Media number`, `Track's Track number`, `Track's Recording location`, `Track's Recording start date`, `Track's main performer credits`, `Track's composer credits`, `Track's conductor credits`.
- **Prefer best:** Album `Artwork`, Disc `Disc artwork`.
- **Merge Roon and file:** `Track's other performer credits`, `Track's ensemble credits`, `Track's production credits`.
- **Prefer Roon:** `Country`, `Lyrics`, `Timecode lyrics`.
- **Delimiters:** `;` for artist/composer/label tags; `; ,` for genre tags.

## Validation & Rollback

- **Before and after code edits:** `.venv/bin/python -m unittest discover -s tests -v` must pass.
- **After live apply:** confirm `0` failed files in `execution_ledger.db` and `flac -t --silent` / PCM MD5 / DSD SHA-256 verification passed.
- **Rollback:** `ingest_incoming.py rollback --batch-dir <path>` or `apply_enrichment.py --rollback --ledger-db <path> [--albums ...] [--mirror-dir ...]` (FLAC restores from `--backup-dir` JSON snapshots; DSF/MP4 requires `--mirror-dir`).
