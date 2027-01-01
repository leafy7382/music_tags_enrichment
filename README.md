# Music Tags Enrichment

Metadata enrichment, box-set standardization, and daily ingest tooling for local lossless music libraries (FLAC, DSF/DSD, ALAC, and AAC M4A) managed with Roon. *(MP3/podcast files are cataloged read-only and excluded from tag writes; streaming-only Roon favorites must be edited inside the Roon app.)*

## The Problem

Auto-taggers fail on mixed Hi-Fi libraries (classical, jazz, East Asian editions; FLAC, DSD, ALAC, AAC) for five structural reasons:

- **Flat tags vs. relational metadata.** Classical works have composers, soloists, conductors, orchestras, and nested movements (e.g., Debussy's *Préludes*: Work → Book → Movement). Slash-joined artists (`Herbert von Karajan / Berliner Philharmoniker`) read as one artist in Roon, while naive splitting breaks ensembles like `Louis Armstrong & His All Stars`.
- **No single source of truth.** MusicBrainz and Discogs know pressings (dates, labels, catalog numbers, barcodes) but miss classical structure and regional releases. iTunes leans toward original years. Roon has strong classical work trees and credits but exposes no dates/labels/barcodes, echoes local typos, and confuses recordings of the same piece (Bruno Walter 1958 vs. Otto Klemperer 1962 *Mahler 2*; Glenn Gould 1981 vs. 1955 *Goldberg Variations*).
- **Container & encoding drift.** Untagged `.dsf` rips (Michelangeli's Beethoven concertos), FLACs hiding legacy non-Latin tags and cover art inside RIFF/AIFF wrappers (including bilingual Discogs titles and mojibake), illegal ID3 wrappers breaking `flac -t` (*The Cranberries — In the End*, *Joe Hisaishi — Kikujiro*), lossless ALAC `.m4a`, and 1-bit DSD that must never be transcoded.
- **Fragile multi-disc structure.** Inconsistent titles shattered Pollini's 62-CD DG box into dozens of albums; flat folders with `1..176` tracks (Samson François's Chopin box) erase disc boundaries; album-wide track totals break disc ordering.
- **High cost of silent errors.** Mis-tagging out-of-print regional pressings (Yvonne Lefébure's Bach/Beethoven recital, audiophile CD issues), re-encoding audio, or modifying files while a media server watches them is hard to spot and undo.

## Thought Process → Current Solution

1. **Read-only inventory first** — Scan the music directory into SQLite (`catalog_music.py`), exposing untagged files and hidden foreign FLAC blocks before changing anything.
2. **Multi-source fusion + AI referee** — Combine Deezer (ISRC → barcode), MusicBrainz, authenticated Discogs, regional iTunes, AcoustID fingerprinting (FLAC/DSF), and auction/storefront fallbacks, gated by a closed-ended Gemini Decisions pass to reject wrong recordings of the same work.
3. **Split authority with Roon** — External catalogs own edition facts (`DATE`, `ORIGINALDATE`, label, catalog number, barcode); verified Roon owns classical `WORK`/`SECTION`/`PART` and per-track credits (after fixing track inversions and duplicated work prefixes).
4. **Stage policies + calm human review** — Stage proposals in a separate database (`proposed_enrichment.db`) and review them in an album-grouped web UI (`review_ui.py`), which caught real edge cases (`Yundi` vs. `Yundi Li`, dropped `Siggi String Quartet`, `Classique` → `Classical`).
5. **Verified, resumable rollout** — Back up the library, pause the media server, run a sandbox pilot and micro-canary, then apply with a fail-fast ledger (`apply_enrichment.py`)—catching 255-byte backup filename limits and illegal FLAC ID3 wrappers cleanly.
6. **Iterate against live Roon behavior** — Live browsing uncovered gaps between disk tags and player UI: native multi-value artists, tuned Roon import settings, `CD01`–`CDnn` box-set standardization while keeping standalone series separate (Jacques Loussier's *Play Bach*), DSF work triggers (Kubelík Dvořák), untagged multi-disc ordering (Michelangeli), numeric vs. alphabetical track sorting (*Carmen-Fantasie* Intro numbered 5), and audio-only hashing.
7. **Consolidate into tested core modules** — Fold all fixes from 20 one-off scripts into `audio_io.py`, `build_proposed_enrichment.py`, `apply_enrichment.py`, and spec-driven `boxset_tool.py`, plus a reusable classical per-work polish pass (`--polish-classical-works` / `--classical-polish-only`) audited against live Roon Cloud metadata and Roon UI multi-part display rules.
8. **Day-2 quarantine ingest** — Rip/download into an unwatched staging directory (`abcde` + `ingest_incoming.py`), closing the pre-import Roon gap via `--with-roon` (existing streaming twins) and a scoped `backfill-roon` second pass after import.

---

## Rules & Safety Model

### Metadata Sources & Pipeline Flow

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/pipeline-flow-dark.webp">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/pipeline-flow-light.webp">
  <img alt="Metadata sources and enrichment pipeline flow" src="docs/diagrams/pipeline-flow-light.webp">
</picture>

### Tagging Conventions
- **Dates & Performance Context:** `DATE` is the release/reissue date of this edition (unified across discs of a box set); `ORIGINALDATE` is the original recording or first-release year. Per-track performance details use Roon-native tags: `RECORDINGDATE` (exact ISO recording date or year), `RECORDINGLOCATION` (concert city/venue), `LIVE=1`, and `DISCSUBTITLE` (for multi-disc dated recitals).
- **Roles & Multi-Value:** Performers go in `ARTIST` / `ALBUMARTIST`; non-performing composers go strictly in `COMPOSER`; role-tagged credits (`Name (producer)`, `engineer: Name`) and explicit arrangement/orchestration/edition credits (`Arr.`, `Orch.`, `Transcr.`, `Ed.`, `Revised by`) map into `PRODUCER`, `ENGINEER`, and `ARRANGER`. Vorbis (FLAC) and ID3v2.4 (DSF) use native multi-value fields while protecting ensembles listed in `audio_io.NEVER_SPLIT` (disable with `--no-split-multivalue`).
- **Hygiene:** NFC Unicode normalization, ISO date cleanup (including swapped `YYYY-DD-MM`), barcode/catalog-number validation, genre normalization, double-parenthesis `ALBUM` cleanup (`((Remastered))` → `(Remastered)`), and canonical entity/label names.
- **Classical Hierarchy & Roon UI Visibility:** Dual-compatible tags for Roon (`WORK`, `SECTION`, numbered `PART`) and Apple/Picard (`WORK`, unnumbered `MOVEMENTNAME`, `MOVEMENTNUMBER`, `MOVEMENTTOTAL`, `GROUPING`), with normalized `WORK: PART` (or `WORK — SECTION: PART`) `TITLE`s, preserved nicknames, normalized `- attacca` markings, and zero-information-loss safeguards. Because Roon's album screen renders `WORK` → `SECTION` → `PART` and hides `TITLE` on multi-part tracks, `(Live)` on mixed studio/live albums and essential arrangement qualifiers (e.g., Webern's 1929 orchestral arrangement of Op. 5) stay visible in `WORK`/`PART` rather than `TITLE`-only:

  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/classical-hierarchy-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/classical-hierarchy-light.webp">
    <img alt="Dual-compatible classical hierarchy tags for Roon and Apple Music / Picard" src="docs/diagrams/classical-hierarchy-light.webp">
  </picture>

### Write Guards & Verification
- Everything up through `review_ui.py` is read-only toward audio files. `apply_enrichment.py` writes **only** rows marked `review_decision = 'approved'` (preferring `reviewer_override` when set).
- Every file write checks `file_size` and `mtime_ns`, writes pre-write JSON snapshots (plus raw pre-strip FLAC backups) outside the music root, records status in `execution_ledger.db`, stops on first error (`--max-errors 1`), and supports `--rollback`.
- Live writes against a watched library abort if `roonserver` is active (override with `--allow-roon-running` only for unwatched staging directories).
- Post-write checks verify audio integrity per format:
  - **FLAC (`phase1_flac`):** unchanged audio MD5 + `flac -t --silent` + tag/cover read-back (after foreign tag/cover promotion and optional `riff`/`aiff` block strip).
  - **ALAC → FLAC (`phase2_alac_to_flac`):** audio-only `ffmpeg -map 0:a:0 -f md5` bit-exact PCM match + `flac -t`, archiving original `.m4a` files instead of deleting them.
  - **DSF (`phase2_dsf_id3v24`):** unchanged DSD payload (`fmt ` + `data`) SHA-256 + ID3v2.4 UTF-8 + APIC hashes.
  - **AAC M4A (`phase2_m4a_aac`):** MP4 + freeform iTunes atoms without re-encoding, audio-only PCM MD5 verified.

---

## Installation & Setup

### 1. System Tools (Debian / Ubuntu)
```bash
# Required: flac (includes metaflac), ffmpeg (Chromaprint + PCM MD5), python3-venv
sudo apt update && sudo apt install -y flac ffmpeg python3-venv

# Optional: CD ripping with MusicBrainz DiscID + cover art
sudo apt install -y abcde cdparanoia cd-discid glyrc \
  libmusicbrainz-discid-perl libwebservice-musicbrainz-perl
cp examples/abcde.conf ~/.abcde.conf
```

### 2. Python Virtual Environment & Directories
```bash
python3 -m venv .venv
.venv/bin/pip install mutagen          # required
.venv/bin/pip install google-genai     # optional: only for adjudicate_gemini_decision.py

# Create an unwatched sibling staging folder outside your library (<music_dir>)
mkdir -p <music_dir>_incoming

# Verify the install
.venv/bin/python -m unittest discover -s tests -v
```
`<music_dir>` (`--music-dir`) and `<music_dir>_incoming` (`--incoming-dir`) are both configurable on the CLI.

### 3. Optional API Keys

| Env Variable | Script(s) | Purpose |
| --- | --- | --- |
| `DISCOGS_TOKEN` | `reconcile_catalogs.py` | Authenticated Discogs lookups (Deezer, MusicBrainz, iTunes need no keys) |
| `ACOUSTID_API_KEY` | `reconcile_acoustid.py`, `boxset_tool.py` | Chromaprint waveform matching for untagged/unmatched tracks |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | `adjudicate_gemini_decision.py` | Gemini Decisions (`gemini-decision-2`) release gating & QA flags |

All keys are optional. When `acoustid_fingerprints`, `gemini_adjudications`, or `roon_track_reconciliation` tables are absent, `build_proposed_enrichment.py` and `review_ui.py` fall back to heuristic review mode (never auto-approving without adjudication).

---

## Usage

### 1. Daily & Batch Ingest — CD Rips & Downloads (`ingest_incoming.py`)

Stage one album—or an entire batch of CD rips and digital downloads (mixing FLAC, DSF, ALAC, AAC, `<Artist>/<Album>/`, `<Album>/`, and `<Boxset>/CD01/` layouts)—outside the watched music directory so reconciliation, review, and tagging finish before Roon sees the files.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/ingest-workflow-dark.webp">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/ingest-workflow-light.webp">
  <img alt="Quarantine ingest, wave promotion, and optional Pass 2 Roon backfill workflow" src="docs/diagrams/ingest-workflow-light.webp">
</picture>

1. **Acquire into the staging folder (`<music_dir>_incoming`):**
   - **CD rip:** Run `abcde` (`~/.abcde.conf` rips verified `-8 --verify` FLACs into `<music_dir>_incoming/<Artist>/<Album>/`, fetches/embeds `folder.jpg`, and writes `MEDIA=CD`, `MUSICBRAINZ_DISCID`, and `MUSICBRAINZ_ALBUMID`). For multi-disc CD sets, move each disc into `CD01/`, `CD02/`, … inside the album folder before ripping the next disc. If a printed barcode/catalog number isn't tagged, pre-tagging it locks onto the exact pressing:
     ```bash
     metaflac --set-tag="BARCODE=0028948674050" --set-tag="CATALOGNUMBER=486 7405" <music_dir>_incoming/"<Artist>/<Album>"/*.flac
     ```
   - **Digital download:** Unpack one or more album folders (keeping `CD01/`, `CD02/`, … for multi-disc sets) and leave vendor tags, ALAC `.m4a`, DSF `.dsf`, and foreign-tagged FLAC blocks intact for the pipeline to clean/convert.

2. **Run the guided flow** (`stage` → `review_ui.py` → `apply` → `promote`):
   ```bash
   .venv/bin/python ingest_incoming.py run               # online catalogs + AcoustID/Gemini if keys set
   .venv/bin/python ingest_incoming.py run --with-roon   # also match against local Roon (e.g. existing streaming twin)
   .venv/bin/python ingest_incoming.py run --offline     # zero-network local hygiene & classical parsing only
   ```
   When reviewing a multi-album batch in `run`, if you approve only part of the batch, `promote` automatically holds back unapproved albums in `<music_dir>_incoming` so you can finish them later.

   Or run individual subcommands in waves (writes and moves default to `--dry-run` until `--execute` is passed):
   ```bash
   .venv/bin/python ingest_incoming.py stage [--with-roon] [--offline] [--skip-acoustid] [--skip-gemini] [--review]
   .venv/bin/python ingest_incoming.py review [--batch-dir <path>] [--port 8780]
   .venv/bin/python ingest_incoming.py apply [--execute] [--albums 1,3] [--phase all]
   .venv/bin/python ingest_incoming.py promote [--execute] [--approved-only] [--albums 1,3] [--cleanup-appledouble]
   .venv/bin/python ingest_incoming.py rollback [--batch-dir <path>]
   ```
   `ingest_incoming.py` refuses overlapping incoming/library paths, loose audio files directly in the staging root, destination overwrites, and promoting units with unapplied approved edits; `--approved-only` (or `--albums`) lets you promote finished albums in waves while keeping pending or `needs_edit` albums (and partially approved multi-disc sets) safely in staging. It merges `<Artist>/<Album>` trees cleanly into existing artist folders and runs `flac -t --silent` before moving.

3. **Optional Pass 2 — Post-import Roon backfill (`backfill-roon`):**  
   For complex classical albums where you want Roon Core's editorial `WORK`/`SECTION`/`PART` and per-track credits baked back into the files after Roon identifies them:
   ```bash
   # Auto-targets albums from the latest `promote --execute` (or pass repeatable --target "Artist/Album")
   .venv/bin/python ingest_incoming.py backfill-roon [--target "Artist/Album"] [--review]

   # Preflight, then stop RoonServer before applying live edits inside the watched library
   .venv/bin/python ingest_incoming.py apply
   sudo systemctl stop roonserver
   .venv/bin/python ingest_incoming.py apply --execute
   sudo systemctl start roonserver
   ```
   `backfill-roon` scans only the target subfolder(s) via `catalog_music.py --only-dir` and marks the batch `is_live_library: true` so `apply --execute` enforces that `roonserver` is stopped.

---

### 2. Full Library Enrichment & Audit Lifecycle

To ensure cross-checks compare against **true cloud metadata from every source (including Roon)** rather than local file echoes, follow this end-to-end order — switching Roon's Import Settings to `Prefer file` **only as the final step** after the files are verified and written:

1. **Temporarily set Roon to Full Cloud (`Prefer Roon`):** In Roon **Settings → Library → Import Settings**, set album/track titles, composition/part grouping, dates, and credits to **Prefer Roon** and wait for Roon to reindex. *(When `Prefer file` is active, Roon's Browse API echoes local tags instead of exposing Roon's cloud TiVo/AllMusic/MusicBrainz metadata.)*
2. **Capture full cloud data from all sources (read-only):** Catalog the local library, reconcile external catalogs (Deezer, MusicBrainz, iTunes, Discogs) + AcoustID + Gemini Decisions, and snapshot **live Roon Full Cloud** (`reconcile_roon.py`).
3. **Stage, cross-check, and verify accuracy (read-only):** Build `proposed_enrichment.db`, cross-check proposals against Roon Full Cloud and external sources (catching real local errors like wrong composers, wrong catalog numbers, or missing arrangers while rejecting Roon Cloud errors/typos), audit **Roon UI multi-part visibility** (ensuring zero work splits and no hidden `(Live)` / arrangement / recording context), and review/approve in `review_ui.py`.
4. **Preflight & apply live:** Run `apply_enrichment.py --dry-run` (and optional `--sandbox-dir` pilot), stop `roonserver`, apply with backups and `execution_ledger.db`, verify `0` failures and bit-exact audio hashes, restart `roonserver`, and refresh `music_catalog_post.db`.
5. **Final step — Switch Roon Import Settings to production (`Prefer file` + `Merge`) & spot-check:** Flip Roon Import Settings to the curated profile in [Section 4](#4-recommended-roon-import-settings), let Roon re-apply (~15–30s), and spot-check live albums and composer composition counts via Roon Browse.

```bash
# 1. Read-only catalog (with Roon temporarily on Full Cloud / Prefer Roon)
.venv/bin/python catalog_music.py --music-dir <music_dir> --db music_catalog.db

# 2. Gather full cloud data from all sources (use --sources none on reconcile_catalogs.py for offline mode)
.venv/bin/python reconcile_catalogs.py --db music_catalog.db --cache reconcile_cache.db
ACOUSTID_API_KEY=... .venv/bin/python reconcile_acoustid.py --db music_catalog.db --cache reconcile_cache.db --mode untagged_and_unmatched
.venv/bin/python reconcile_roon.py --db music_catalog.db          # captures live Roon Full Cloud metadata
GEMINI_API_KEY=... .venv/bin/python adjudicate_gemini_decision.py --db music_catalog.db --cache reconcile_cache.db

# 3. Stage proposals, cross-check accuracy + Roon UI visibility, & review at http://127.0.0.1:8780
#    Add --polish-classical-works to fold in per-work classical normalization, or
#    use --classical-polish-only for a focused classical WORK/PART/TITLE polish batch
#    (pass --no-preserve-nicknames to omit copying quoted nicknames from TITLE).
.venv/bin/python build_proposed_enrichment.py --source-db music_catalog.db --cache-db reconcile_cache.db --out-db proposed_enrichment.db [--polish-classical-works]
.venv/bin/python build_proposed_enrichment.py --source-db music_catalog.db --out-db proposed_classical_polish.db --classical-polish-only
.venv/bin/python review_ui.py --orig-db music_catalog.db --prop-db proposed_enrichment.db --bind 127.0.0.1 --port 8780

# 4. Preflight, optional isolated sandbox pilot, then phased live apply
#    --phase: all | phase1_flac | phase2_alac_to_flac | phase2_dsf_id3v24 | phase2_m4a_aac
.venv/bin/python apply_enrichment.py --prop-db proposed_enrichment.db --dry-run
.venv/bin/python apply_enrichment.py --prop-db proposed_enrichment.db --sandbox-dir /tmp/enrichment_sandbox --pilot-albums 410,427

sudo systemctl stop roonserver
.venv/bin/python apply_enrichment.py \
  --prop-db proposed_enrichment.db \
  --phase phase1_flac \
  --apply-live --i-have-confirmed-live-writes \
  --backup-dir backups/live_run \
  --ledger-db backups/live_run/execution_ledger.db
sudo systemctl start roonserver

# 5. Post-apply verification snapshot (or rollback if needed), then switch Roon Import Settings (Section 4)
.venv/bin/python catalog_music.py --music-dir <music_dir> --db music_catalog_post.db
.venv/bin/python apply_enrichment.py --rollback --ledger-db backups/live_run/execution_ledger.db [--albums 101,102] [--mirror-dir /path/to/mirror]
```

---

### 3. Multi-Disc Box Sets (`boxset_tool.py`)

Spec-driven organizer for FLAC, DSF, and MP4/M4A supporting `flat_split`, `consolidate`, and `in_place` layouts, MusicBrainz track alignment, JPEG cover conversion/embedding (`missing` / `replace` / `preserve`) + `folder.jpg`, non-audio archiving, and AppleDouble cleanup. Already-converted box sets are skipped unless `--include-done` is set.

```bash
.venv/bin/python boxset_tool.py --print-example-spec > boxset_spec.json
.venv/bin/python boxset_tool.py --spec boxset_spec.json --dry-run [--verify-acoustid "$ACOUSTID_API_KEY"]
.venv/bin/python boxset_tool.py --spec boxset_spec.json --apply --backup-dir backups/boxset_run \
  [--only box_key] [--discs 1-3,8] [--skip-embed-art] [--cleanup-appledouble] [--include-done]
```

---

### 4. Recommended Roon Import Settings

Apply this profile as the **final step** after enrichment and verification are complete (during step 1–2 above, temporarily set Roon to **Prefer Roon** so Roon Browse returns true cloud data instead of echoing local tags). In Roon **Settings → Library → Import Settings**:

- **Prefer file:** Album `Title`, `Album artist`, `Composition/part grouping`, `Original release date`, `Release date`, `Labels`, `Product code`, `Catalog number`; Disc `Disc title`, `Disc year` (with `Display disc metadata: Display`); Track `Track's title`, `Media number`, `Track number`, `Recording location`, `Recording start date`, `Main performer credits`, `Composer credits`, `Conductor credits`.
- **Prefer best:** Album `Artwork`, Disc `Disc artwork`.
- **Merge Roon and file:** Track `Other performer credits`, `Ensemble credits`, `Production credits` (merges embedded `ARRANGER`/`PRODUCER`/`ENGINEER` with Roon's studio credits).
- **Prefer Roon:** `Country`, `Lyrics`, `Timecode lyrics`.
- **Delimiters:** `;` for artist/composer/label tags; `; ,` for genre tags.

---

## Repository Files

| File | Purpose |
| --- | --- |
| `audio_io.py` | Shared hygiene, multi-value splitting, cover helpers, FLAC/DSF/MP4 tagging, snapshots, and audio verification |
| `catalog_music.py` | Read-only library scanner to SQLite (supports repeatable `--only-dir` scoped scans) |
| `reconcile_catalogs.py` | Deezer, MusicBrainz, iTunes, and optional Discogs reconciler (`reconcile_cache.db`) |
| `reconcile_acoustid.py` | Read-only `ffmpeg` Chromaprint + AcoustID v2 matcher |
| `reconcile_roon.py` | Read-only Roon Core matcher via local `roon-remote` Browse API (`http://127.0.0.1:9335`) |
| `adjudicate_gemini_decision.py` | Batched Gemini Decisions API adjudication pass |
| `build_proposed_enrichment.py` | Staging database builder (`proposed_enrichment.db`) |
| `review_ui.py` + `review_ui_static/` | Local web UI (`http://127.0.0.1:8780`) for human review and overrides |
| `apply_enrichment.py` | Dry-run, sandbox pilot, phased live writer, and ledger rollback |
| `boxset_tool.py` | Spec-driven multi-disc box-set organizer |
| `ingest_incoming.py` | Quarantine-first CD/download ingest wrapper + `backfill-roon` |
| `examples/abcde.conf` | Portable `abcde` CD-ripping config template (MusicBrainz DiscID/AlbumID, `folder.jpg`, verified FLAC) |
| `docs/diagrams/` | Light and dark architecture/workflow diagrams embedded in `README.md` |
| `_agents/skills/music-enrichment/SKILL.md` | Portable agent skill encoding the workflow router, safety invariants, and verification checklist |
| `tests/` | Unit and synthetic-media test suite (`test_audio_io`, `test_build_proposed`, `test_apply_enrichment`, `test_boxset_tool`, `test_ingest_incoming`) |

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
