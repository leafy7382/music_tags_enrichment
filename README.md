# Music Tags Enrichment

Tag enrichment, box-set organization, and quarantine ingest tools for local lossless music libraries (`FLAC`, `DSF`/`DSD`, `ALAC`, `AAC M4A`) managed with Roon.

*MP3 and podcast files are scanned read-only and excluded from tag writes. Streaming-only Roon favorites (Qobuz/TIDAL with no local files) cannot be edited by these scripts.*

## Why This Exists

Standard auto-taggers break down on mixed classical and lossless libraries:

- **Classical structure and roles.** Classical works require `WORK`/`SECTION`/`PART` trees and separate `COMPOSER`, `CONDUCTOR`, `ARTIST`, and `ARRANGER` tags. Slash-joined artists read as a single artist in Roon, while naive splitting breaks ensemble names like `Louis Armstrong & His All Stars`.
- **Conflicting sources.** MusicBrainz, Discogs, Deezer, and iTunes track pressing metadata (release dates, labels, catalog numbers, barcodes) but lack consistent classical work trees. Roon has classical works and credits but exposes no labels/barcodes, echoes local tags when `Prefer file` is enabled, and can confuse different recordings of the same work.
- **Format edge cases.** Libraries mix native Vorbis FLAC, legacy FLAC with foreign RIFF/AIFF ID3 blocks or illegal ID3 wrappers, ALAC `.m4a`, AAC `.m4a`, and 1-bit `.dsf` (which must never be transcoded).
- **Multi-disc sets and live media servers.** Flat track numbering (`1..176`) or inconsistent disc titles splits box sets into fragments, and editing files while `roonserver` is watching can cause partial rescans.

---

## Architecture & Rules

### Pipeline Flow

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/pipeline-flow-dark.webp">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/pipeline-flow-light.webp">
  <img alt="Metadata sources and 6-step enrichment pipeline flow" src="docs/diagrams/pipeline-flow-light.webp">
</picture>

### Tagging Rules

- **Dates & Performance Context:** `DATE` is the edition release/reissue date (consistent across all discs of a box set). `ORIGINALDATE` is the original release or recording year. Per-track performance details use Roon-native tags: `RECORDINGDATE`, `RECORDINGLOCATION`, `LIVE=1`, and `DISCSUBTITLE` (for multi-disc dated recitals).
- **Credits & Multi-Value:** Performers go in `ARTIST` and `ALBUMARTIST`; non-performing composers go strictly in `COMPOSER`; production and arrangement credits go in `PRODUCER`, `ENGINEER`, and `ARRANGER`. FLAC (Vorbis) and DSF (ID3v2.4 UTF-8) use native multi-value tags while keeping entries in `audio_io.NEVER_SPLIT` intact (disable with `--no-split-multivalue`).
- **Text Hygiene:** NFC Unicode normalization, ISO date cleanup, barcode/catalog-number validation, genre normalization, double-parenthesis `ALBUM` cleanup (`((Remastered))` → `(Remastered)`), and canonical entity/label names.
- **Classical Hierarchy & Roon Display:** Dual tags for Roon (`WORK`, `SECTION`, numbered `PART`) and Apple Music / Picard (`MOVEMENTNAME`, `MOVEMENTNUMBER`, `MOVEMENTTOTAL`, `GROUPING`), plus synced `WORK: PART` (or `WORK — SECTION: PART`) `TITLE` tags, preserved nicknames, and normalized `- attacca` endings. Because Roon's album screen displays `WORK` → `SECTION` → `PART` and hides `TITLE` on multi-part tracks, `(Live)` on mixed studio/live albums and arrangement qualifiers (such as Webern's 1929 orchestral arrangement of Op. 5) stay in `WORK`/`PART` rather than `TITLE` alone. For players that show only `TITLE`, [short titles](#6-short-titles-for-small-displays) are available:

  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/classical-hierarchy-dark.webp">
    <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/classical-hierarchy-light.webp">
    <img alt="Dual classical hierarchy tags for Roon and Apple Music / Picard" src="docs/diagrams/classical-hierarchy-light.webp">
  </picture>

### Safety & Verification

- Every step through `review_ui.py` is read-only toward audio files. `apply_enrichment.py` writes only rows with `review_decision = 'approved'` (using `reviewer_override` when set).
- Every file write checks `file_size` and `mtime_ns`, saves a pre-write JSON tag snapshot (plus raw pre-strip FLAC backups) outside the music folder, logs results to `execution_ledger.db`, stops on the first error (`--max-errors 1`), and supports `--rollback`.
- Live writes abort if `roonserver` is active (`--allow-roon-running` is for unwatched staging folders only).
- Post-write audio verification by format:
  - **FLAC (`phase1_flac`):** unchanged audio MD5, `flac -t --silent`, and tag/cover read-back.
  - **ALAC → FLAC (`phase2_alac_to_flac`):** audio-only `ffmpeg -map 0:a:0 -f md5` bit-exact PCM match and `flac -t --silent`; original `.m4a` files are archived, not deleted.
  - **DSF (`phase2_dsf_id3v24`):** unchanged DSD payload (`fmt ` + `data`) SHA-256, ID3v2.4 UTF-8, and APIC hashes.
  - **AAC M4A (`phase2_m4a_aac`):** MP4 atoms written without re-encoding, audio-only PCM MD5 verified.

---

## Installation

### 1. System Packages (Debian / Ubuntu)
```bash
# Required: flac (with metaflac), ffmpeg (Chromaprint + PCM MD5), python3-venv
sudo apt update && sudo apt install -y flac ffmpeg python3-venv

# Optional: CD ripping with MusicBrainz DiscID and cover art
sudo apt install -y abcde cdparanoia cd-discid glyrc \
  libmusicbrainz-discid-perl libwebservice-musicbrainz-perl
cp examples/abcde.conf ~/.abcde.conf
```

### 2. Python Environment & Staging Folder
```bash
python3 -m venv .venv
.venv/bin/pip install mutagen          # required
.venv/bin/pip install google-genai     # optional: only for adjudicate_gemini_decision.py
.venv/bin/pip install requests         # optional: only for mb_workbench.py (Alpha)

# Create an unwatched staging folder outside your library (<music_dir>)
mkdir -p <music_dir>_incoming

# Run tests
.venv/bin/python -m unittest discover -s tests -v
```

### 3. Optional API Keys

| Env Variable | Script(s) | Purpose |
| --- | --- | --- |
| `DISCOGS_TOKEN` | `reconcile_catalogs.py` | Authenticated Discogs lookups (Deezer, MusicBrainz, and iTunes need no keys) |
| `ACOUSTID_API_KEY` | `reconcile_acoustid.py`, `boxset_tool.py` | Chromaprint waveform matching for untagged or unmatched tracks |
| `GEMINI_API_KEY` / `GOOGLE_API_KEY` | `adjudicate_gemini_decision.py` | Gemini Decisions (`gemini-decision-2`) release gating and QA flags |

When optional tables (`acoustid_fingerprints`, `gemini_adjudications`, `roon_track_reconciliation`) are absent, `build_proposed_enrichment.py` and `review_ui.py` fall back to manual review mode.

---

## Usage

### 1. Daily & Batch Ingest (`ingest_incoming.py`)

Stage CD rips or downloads in `<music_dir>_incoming` (outside Roon's watched library) so tagging finishes before Roon imports the files.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/diagrams/ingest-workflow-dark.webp">
  <source media="(prefers-color-scheme: light)" srcset="docs/diagrams/ingest-workflow-light.webp">
  <img alt="Quarantine ingest, wave promotion, and Pass 2 Roon backfill workflow" src="docs/diagrams/ingest-workflow-light.webp">
</picture>

1. **Place albums into `<music_dir>_incoming`:**
   - **CD rip:** Run `abcde` (`~/.abcde.conf` rips verified FLACs into `<music_dir>_incoming/<Artist>/<Album>/`, fetches `folder.jpg`, and tags `MEDIA=CD`, `MUSICBRAINZ_DISCID`, and `MUSICBRAINZ_ALBUMID`). Put multi-disc rips in `CD01/`, `CD02/`, … subfolders. Optionally pre-tag printed barcodes or catalog numbers to lock onto the exact pressing:
     ```bash
     metaflac --set-tag="BARCODE=0028948674050" --set-tag="CATALOGNUMBER=486 7405" <music_dir>_incoming/"<Artist>/<Album>"/*.flac
     ```
   - **Digital download:** Unpack album folders (keeping `CD01/`, `CD02/`, … for multi-disc sets) with no loose audio files directly in the staging root.

2. **Stage, review, apply, and promote:**
   ```bash
   # Guided end-to-end flow (stage -> review -> apply -> promote)
   .venv/bin/python ingest_incoming.py run               # online catalogs + AcoustID/Gemini if keys set
   .venv/bin/python ingest_incoming.py run --with-roon   # match a Qobuz/TIDAL twin already in Roon (no settings toggle needed)
   .venv/bin/python ingest_incoming.py run --offline     # local hygiene & classical parsing only
   ```
   *Tip (streaming twin):* If a Qobuz/TIDAL twin exists, add it to your Roon Library before running `stage --with-roon`. Streaming albums have no file tags, so Roon serves Roon Cloud metadata even while your global Import Settings stay on `Prefer file`.

   Or run each step individually (`apply` and `promote` default to dry-run until `--execute` is passed):
   ```bash
   .venv/bin/python ingest_incoming.py stage [--with-roon] [--offline] [--skip-acoustid] [--skip-gemini] [--short-titles] [--review]
   .venv/bin/python ingest_incoming.py review [--batch-dir <path>] [--port 8780]
   .venv/bin/python ingest_incoming.py apply [--execute] [--albums 1,3] [--phase all]
   .venv/bin/python ingest_incoming.py promote [--execute] [--approved-only] [--albums 1,3] [--cleanup-appledouble]
   .venv/bin/python ingest_incoming.py rollback [--batch-dir <path>]
   ```
   `--approved-only` (or `--albums`) promotes finished albums in waves while leaving pending, `needs_edit`, or partially approved multi-disc sets in staging. `promote` verifies FLACs with `flac -t --silent` before moving and refuses destination overwrites.

3. **Optional Pass 2 — Post-import Roon backfill (`backfill-roon`):**  
   To write Roon Cloud's `WORK`/`SECTION`/`PART` and per-track credits into newly promoted local files **without touching global Import Settings**:
   - In Roon **Albums** (sorted by **Date Added** / **Recently Added**), select the new album(s) (multi-select works for batches) → **Edit → Metadata Preference** → set **Title**, **Track's Title**, **Multi-Part Composition Grouping**, and **Credits** to **Prefer Roon** → **Save**. *(Updates only those albums in seconds; the rest of your library stays on `Prefer file`.)*
   - Run the scoped backfill (scans only promoted or `--target` subfolder(s); `reconcile_roon.py` warns automatically if Roon still echoes local titles):
     ```bash
     .venv/bin/python ingest_incoming.py backfill-roon [--target "Artist/Album"] [--review]
     .venv/bin/python ingest_incoming.py apply
     sudo systemctl stop roonserver
     .venv/bin/python ingest_incoming.py apply --execute
     sudo systemctl start roonserver
     ```
   - Select those same album(s) in Roon → **Edit → Metadata Preference** → revert to your library default (`Prefer file` / `Merge`) → **Save**.

---

### 2. Full Library Enrichment & Audit (6-Step Lifecycle)

Capture full cloud data from all sources (including Roon) first, verify accuracy second, write with Roon stopped, and switch Roon Import Settings to `Prefer file` **last**:

1. **Catalog & capture full cloud data (read-only):** Temporarily set Roon **Settings → Library → Import Settings** (album/track titles, composition/part grouping, dates, credits) to **Prefer Roon** and wait for Roon to reindex. Without this, Roon's Browse API echoes local tags instead of returning Roon Cloud data. Then run `catalog_music.py`, `reconcile_catalogs.py`, optional `reconcile_acoustid.py`, and `reconcile_roon.py`.
2. **Adjudicate releases (optional):** Run `adjudicate_gemini_decision.py` to gate wrong recordings of the same work.
3. **Stage & cross-check proposals (read-only):** Build `proposed_enrichment.db` with `build_proposed_enrichment.py` (`--polish-classical-works` alongside full enrichment, or `--classical-polish-only` for classical work/part/title and Roon-native performance tag cleanup; `--no-preserve-nicknames` omits copying quoted nicknames from `TITLE`; `--short-titles` proposes [short titles for small displays](#6-short-titles-for-small-displays)). Cross-check proposals against Roon Full Cloud and external catalogs (keeping real fixes, rejecting cloud errors/typos) and check Roon UI multi-part visibility (zero work splits; no hidden `(Live)` or arrangement info).
4. **Human review:** Inspect and approve changes in `review_ui.py` (`http://127.0.0.1:8780`).
5. **Apply & verify:** Run `apply_enrichment.py --dry-run` (and optional `--sandbox-dir` pilot), stop `roonserver`, run `--apply-live --i-have-confirmed-live-writes`, confirm `0` failures and unchanged audio hashes, restart `roonserver`, and re-catalog into `music_catalog_post.db`.
6. **Switch Roon Import Settings & spot-check:** Apply the production `Prefer file` + `Merge` profile in [Section 4](#4-recommended-roon-import-settings), wait ~15–30 seconds, and spot-check live albums and composer composition counts in Roon.

```bash
# 1. Catalog & gather full cloud data (with Roon temporarily set to Prefer Roon)
.venv/bin/python catalog_music.py --music-dir <music_dir> --db music_catalog.db
.venv/bin/python reconcile_catalogs.py --db music_catalog.db --cache reconcile_cache.db   # or --sources none
ACOUSTID_API_KEY=... .venv/bin/python reconcile_acoustid.py --db music_catalog.db --cache reconcile_cache.db --mode untagged_and_unmatched
.venv/bin/python reconcile_roon.py --db music_catalog.db                                 # or --realign-cached

# 2. Release adjudication (optional)
GEMINI_API_KEY=... .venv/bin/python adjudicate_gemini_decision.py --db music_catalog.db --cache reconcile_cache.db

# 3. Stage proposals & cross-check
.venv/bin/python build_proposed_enrichment.py --source-db music_catalog.db --cache-db reconcile_cache.db --out-db proposed_enrichment.db [--polish-classical-works] [--short-titles]
# Or classical polish only:
.venv/bin/python build_proposed_enrichment.py --source-db music_catalog.db --out-db proposed_classical_polish.db --classical-polish-only [--no-preserve-nicknames]

# 4. Human review at http://127.0.0.1:8780
.venv/bin/python review_ui.py --orig-db music_catalog.db --prop-db proposed_enrichment.db --bind 127.0.0.1 --port 8780

# 5. Preflight, optional sandbox pilot, live apply (--phase: all | phase1_flac | phase2_alac_to_flac | phase2_dsf_id3v24 | phase2_m4a_aac), & re-catalog
.venv/bin/python apply_enrichment.py --prop-db proposed_enrichment.db --dry-run
.venv/bin/python apply_enrichment.py --prop-db proposed_enrichment.db --sandbox-dir /tmp/enrichment_sandbox --pilot-albums 410,427

sudo systemctl stop roonserver
.venv/bin/python apply_enrichment.py \
  --prop-db proposed_enrichment.db \
  --phase all \
  --apply-live --i-have-confirmed-live-writes \
  --backup-dir backups/live_run \
  --ledger-db backups/live_run/execution_ledger.db
sudo systemctl start roonserver

.venv/bin/python catalog_music.py --music-dir <music_dir> --db music_catalog_post.db

# Rollback if needed (FLAC restores from --backup-dir JSON snapshots; DSF/MP4 requires --mirror-dir)
.venv/bin/python apply_enrichment.py --rollback --ledger-db backups/live_run/execution_ledger.db [--albums 101,102] [--mirror-dir /path/to/mirror]

# 6. Switch Roon Import Settings to production (Section 4) and spot-check live Roon UI
```

---

### 3. Multi-Disc Box Sets (`boxset_tool.py`)

Spec-driven organizer for `FLAC`, `DSF`, and `MP4`/`M4A` supporting `flat_split`, `consolidate`, and `in_place` layouts, MusicBrainz track alignment, JPEG cover embedding (`missing` / `replace` / `preserve`) + `folder.jpg`, non-audio archiving, and AppleDouble cleanup. Already-converted box sets are skipped unless `--include-done` is set.

```bash
.venv/bin/python boxset_tool.py --print-example-spec > boxset_spec.json
.venv/bin/python boxset_tool.py --spec boxset_spec.json --dry-run [--verify-acoustid "$ACOUSTID_API_KEY"]
.venv/bin/python boxset_tool.py --spec boxset_spec.json --apply --backup-dir backups/boxset_run \
  [--only box_key] [--discs 1-3,8] [--skip-embed-art] [--cleanup-appledouble] [--include-done]
```

---

### 4. Recommended Roon Import Settings

Apply this profile in Roon **Settings → Library → Import Settings** as Step 6 after file writes are verified:

- **Prefer file:**
  - Albums: `Title`, `Album artist`, `Composition/part grouping`, `Original release date`, `Release date`, `Labels`, `Product code`, `Catalog number`
  - Discs: `Disc title`, `Disc year` (with `Display disc metadata: Display`)
  - Tracks: `Track's title`, `Track's Media number`, `Track's Track number`, `Track's Recording location`, `Track's Recording start date`, `Track's main performer credits`, `Track's composer credits`, `Track's conductor credits`
- **Prefer best:** Album `Artwork`, Disc `Disc artwork`
- **Merge Roon and file:** `Track's other performer credits`, `Track's ensemble credits`, `Track's production credits`
- **Prefer Roon:** `Country`, `Lyrics`, `Timecode lyrics`
- **File tag delimiters:** `;` for artist/composer/label tags; `; ,` for genre tags

---

### 5. MusicBrainz Workbench (`mb_workbench.py`) — Alpha

> **Alpha:** Read-only against local audio files and `music_catalog.db`. The companion userscript hooks into MusicBrainz's internal frontend state (`MB.releaseEditor`, `MB.relationshipEditor`, `MB.linkedEntities`), which is unversioned and may break when MusicBrainz updates its UI. It never submits edits automatically; you review and click **Enter Edit** in your own logged-in browser.

Local Web UI (`http://127.0.0.1:8781`), CLI, and Tampermonkey/Violentmonkey userscript (`mb_workbench_static/mb_workbench.user.js`) for inspecting MusicBrainz data and preparing edits:

- **Label & artist MBID binding:** Resolves and caches MBIDs in `mb_workbench.db` (including `[no label]`) and seeds `labels.x.mbid` / binds via `/ws/js/entity/{mbid}` to avoid MusicBrainz's autocomplete stalling on label confirmation.
- **Title formatting & linting:** Formats and lints track/work titles offline (`classical_csg`, `english_title`, `sentence`, `german`, `preserve`) instead of using MusicBrainz's Guess Case. Checks `/ws/2/recording/{mbid}?inc=releases` before marking recording titles safe to sync.
- **`Work:Part` editor & release relationships:** Extracts `Parent Work → Ordered Parts` trees from local tags, searches existing composer works to reduce duplicates, queues seeded `/work/create` steps with parent MBID capture, stages `parts` links (`281`) on `/work/<parent>/edit`, and stages recording-to-work and credit relationships on `/release/<mbid>/edit-relationships`.
- **Direct WS/2 writes (OAuth2):** Supports dry-run XML preview and authenticated submission for the endpoints MusicBrainz exposes directly (`ISRC` and `barcode`).

```bash
# Start Web UI + userscript bridge (use --bind 0.0.0.0 for LAN access)
# Install userscript from http://<host>:8781/mb_workbench.user.js
.venv/bin/python mb_workbench.py serve --bind 127.0.0.1 --port 8781

# CLI subcommands
.venv/bin/python mb_workbench.py resolve-label "Deutsche Grammophon" --remember
.venv/bin/python mb_workbench.py inspect work <work-mbid>
.venv/bin/python mb_workbench.py format-titles <album_id_or_folder> --mode classical_csg
.venv/bin/python mb_workbench.py plan-works <album_id_or_folder> --match-mb --out work_plan.json
.venv/bin/python mb_workbench.py seed-release <album_id_or_folder> --out seed.html
```

---

### 6. Short Titles for Small Displays

Roon shows `WORK` and `PART`, but most car stereos, portable players, and phone apps show only `TITLE` and cut it off. Every movement of a concerto then looks the same: `Violin Concerto in D major, O…`.

`--short-titles` proposes a `TITLE` that starts with the composer and leaves out the key. `WORK` and `PART` keep the full names, so nothing is lost in Roon.

| `COMPOSER` | `WORK` | `PART` | Short `TITLE` |
| --- | --- | --- | --- |
| `Ludwig van Beethoven` | `Violin Concerto in D major, Op. 61` | `2. Larghetto` | `Beethoven: Violin Concerto op.61 - II` |
| `Ludwig van Beethoven` | `Symphony No. 6 in F major, Op. 68 "Pastoral"` | `5. Allegretto` | `Beethoven: Symphony 6 op.68 "Pastoral" - V` |
| `Ludwig van Beethoven` | `Sonata for Violin and Piano No. 2 in A major, Op. 12 No. 2` | `1. Allegro vivace` | `Beethoven: Violin Sonata 2 op.12 no.2 - I` |
| `Wolfgang Amadeus Mozart` | `Piano Sonata No. 2 in F major, K. 280 (K. 189e)` | `3. Presto` | `Mozart: Piano Sonata 2 K. 280 - III` |
| `Johann Sebastian Bach` | `Suite for Cello Solo No. 5 in C minor, BWV 1011` | `4. Sarabande` | `Bach: Cello Suite 5 BWV 1011 - 4. Sarabande` |
| `Franz Schubert` | `Winterreise, song cycle for voice & piano, D. 911 (Op. 89)` | `5. Der Lindenbaum` | `Schubert: Winterreise D. 911 - 5. Der Lindenbaum` |
| `Richard Strauss` | `Violin Sonata in E-flat major, Op. 18` | `2. Improvisation (Live)` | `R. Strauss: Violin Sonata op.18 - II (Live)` |
| `Carl Philipp Emanuel Bach` | `Flute Concerto in D minor, Wq. 22` | `3. Allegro di molto` | `C.P.E. Bach: Flute Concerto Wq. 22 - III` |

- **Composer:** The surname, with initials only for a less famous namesake: `Bach` is Johann Sebastian and `Schumann` is Robert, while every Strauss gets initials.
- **Work:** Number, catalog number, then nickname. English, German, French, Japanese, and Chinese keys are left out.
- **Movement:** Only the number in sonatas, concertos, symphonies, and chamber works such as quartets, whose movements are mostly named after a tempo. Songs, arias, dances, and variations keep their names.
- **Left alone:** Tracks without `COMPOSER`, `WORK`, or `PART`; titles with details that those tags lack, such as `(1962 Recording)`; and titles that would not be unique in their folder.

The option is off by default, and every title is a proposal that you review. Approve it together with `WORK` and `PART`, or the full names are lost. Once written, short titles are kept by later runs without the option, unless `--polish-classical-works` corrects the track's `WORK` or `PART`.

```bash
# New albums
.venv/bin/python ingest_incoming.py stage --short-titles

# Files that already have WORK and PART: classical tag cleanup and short titles only
.venv/bin/python build_proposed_enrichment.py --source-db music_catalog.db --out-db proposed_short_titles.db --classical-polish-only --short-titles
```

The movement comes last, so a display that fits fewer than about 40 characters may cut it off.

---

## Repository Files

| File | Purpose |
| --- | --- |
| `audio_io.py` | Shared text hygiene, multi-value splitting, cover helpers, FLAC/DSF/MP4 tagging, snapshots, and audio verification |
| `catalog_music.py` | Read-only library scanner to SQLite (supports repeatable `--only-dir`) |
| `reconcile_catalogs.py` | Deezer, MusicBrainz, iTunes, and optional Discogs reconciler (`reconcile_cache.db`) |
| `reconcile_acoustid.py` | Read-only `ffmpeg` Chromaprint + AcoustID v2 matcher |
| `reconcile_roon.py` | Read-only Roon Core matcher via local `roon-remote` Browse API (`http://127.0.0.1:9335`) |
| `adjudicate_gemini_decision.py` | Batched Gemini Decisions API adjudication pass |
| `build_proposed_enrichment.py` | Staging DB builder (`proposed_enrichment.db`) and classical work/part polish pass |
| `review_ui.py` + `review_ui_static/` | Local web UI (`http://127.0.0.1:8780`) for human review and overrides |
| `apply_enrichment.py` | Dry-run preflight, sandbox pilot, phased live writer, and ledger rollback |
| `boxset_tool.py` | Spec-driven multi-disc box-set organizer |
| `ingest_incoming.py` | Quarantine CD/download ingest wrapper and `backfill-roon` |
| `mb_workbench.py` + `mb_*.py` + `mb_workbench_static/` | **Alpha:** MusicBrainz WS/2 CLI, local Web UI (`http://127.0.0.1:8781`), `Work:Part` editor, OAuth2 ISRC/barcode writer, and userscript bridge |
| `examples/abcde.conf` | `abcde` CD-ripping config template (MusicBrainz DiscID/AlbumID, `folder.jpg`, verified FLAC) |
| `docs/diagrams/` | Light and dark diagrams embedded in `README.md` |
| `_agents/skills/music-enrichment/SKILL.md` | Agent runbook for this repository's workflows and safety checks |
| `tests/` | Unit and synthetic-media test suite (`test_audio_io`, `test_build_proposed`, `test_apply_enrichment`, `test_boxset_tool`, `test_ingest_incoming`, `test_reconcile_roon`, `test_mb_workbench`) |

## License

Licensed under the [GNU General Public License v3.0](LICENSE).
