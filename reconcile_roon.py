#!/usr/bin/env python3
"""Read-only Roon Core metadata reconciler via local `roon-remote` Browse API.

Connects politely to the user's sanctioned local `roon-remote` daemon
(`http://127.0.0.1:9335/api/browse` and `/api/browse/load`) using an isolated
`multi_session_key` so it never interferes with active playback or browser UI.
Never modifies `$HOME/Music` or Roon Core state.

Populates in `music_catalog.db`:
  - `catalog_sites` entry for `roon` (`reconciled_live = 1`)
  - `roon_library_albums` (full index of Roon Core Library -> Albums)
  - `roon_album_matches` & `catalog_matches` (`source = 'roon'`)
  - `roon_track_reconciliation` (track-by-track alignment between local `files`
    and Roon's canonical tracklist, including Roon's `Work: Movement` titles and
    performer/composer/engineer credit subtitles)
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import time
import unicodedata
import urllib.request
from collections import defaultdict
from pathlib import Path
from typing import Any

from reconcile_catalogs import (
    clean_album_for_search,
    clean_artist_for_search,
    confidence_tier,
    norm_text,
    save_match,
    score_candidate,
    text_similarity,
)

DEFAULT_ROON_URL = "http://127.0.0.1:9335"
SESSION_KEY = "music_tags_reconciler_ro"

ROON_SCHEMA_SQL = """
DROP VIEW IF EXISTS v_roon_reconciliation;
DROP TABLE IF EXISTS roon_track_reconciliation;
DROP TABLE IF EXISTS roon_library_tracks;
DROP TABLE IF EXISTS roon_library_albums;

CREATE TABLE roon_library_albums (
    roon_index      INTEGER PRIMARY KEY,
    title           TEXT NOT NULL,
    subtitle        TEXT,
    image_key       TEXT,
    track_count     INTEGER,
    disc_count      INTEGER,
    fetched_tracks  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE roon_library_tracks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    roon_index      INTEGER NOT NULL REFERENCES roon_library_albums(roon_index) ON DELETE CASCADE,
    track_order     INTEGER NOT NULL,
    disc_num        INTEGER,
    track_num       INTEGER,
    raw_title       TEXT NOT NULL,
    clean_title     TEXT NOT NULL,
    subtitle        TEXT,
    roon_work       TEXT,
    roon_movement   TEXT
);

CREATE TABLE roon_track_reconciliation (
    file_id             INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    album_id            INTEGER NOT NULL REFERENCES albums(id) ON DELETE CASCADE,
    roon_index          INTEGER NOT NULL REFERENCES roon_library_albums(roon_index),
    roon_album_title    TEXT NOT NULL,
    roon_album_subtitle TEXT,
    match_method        TEXT NOT NULL,
    title_similarity    REAL,
    local_title         TEXT,
    roon_raw_title      TEXT,
    roon_clean_title    TEXT,
    roon_work           TEXT,
    roon_movement       TEXT,
    roon_credits        TEXT,
    local_disc          TEXT,
    local_track         TEXT,
    roon_disc           INTEGER,
    roon_track          INTEGER,
    status              TEXT NOT NULL
);

CREATE INDEX idx_roon_tracks_album ON roon_library_tracks(roon_index);
CREATE INDEX idx_roon_tr_recon_album ON roon_track_reconciliation(album_id);
CREATE INDEX idx_roon_tr_recon_status ON roon_track_reconciliation(status);

CREATE VIEW v_roon_reconciliation AS
SELECT
    a.id AS album_id,
    a.dir_path,
    a.track_count AS local_tracks,
    a.group_track_count AS local_group_tracks,
    a.tag_origin,
    a.local_album,
    a.local_albumartist,
    m.remote_id AS roon_index,
    m.remote_title AS roon_title,
    m.remote_artist AS roon_artist,
    m.remote_track_count AS roon_tracks,
    m.remote_disc_count AS roon_discs,
    m.confidence_score AS roon_score,
    m.confidence_tier AS roon_tier,
    m.match_method AS roon_method,
    (SELECT COUNT(*) FROM roon_track_reconciliation r WHERE r.album_id = a.id AND r.status = 'matched') AS tracks_matched,
    (SELECT COUNT(*) FROM roon_track_reconciliation r WHERE r.album_id = a.id AND r.status = 'title_diff') AS tracks_title_diff,
    (SELECT COUNT(*) FROM roon_track_reconciliation r WHERE r.album_id = a.id AND r.status = 'missing_local_title') AS tracks_recovered_untagged,
    (SELECT COUNT(*) FROM roon_track_reconciliation r WHERE r.album_id = a.id AND r.status = 'unmatched_track') AS tracks_unmatched
FROM albums a
LEFT JOIN catalog_matches m ON m.album_id = a.id AND m.source = 'roon'
WHERE a.is_podcast = 0
ORDER BY a.dir_path;
"""

ROON_TRACK_PREFIX_RE = re.compile(r"^(?:(\d+)-(\d+)|(\d+)\.)\s+(.+)$")
CJK_KANA_HANGUL_RE = re.compile(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")
LATIN_RE = re.compile(r"[A-Za-z]")

# Classical composer names / surnames that must NEVER be misparsed as a `roon_work`
ROON_COMPOSER_NAMES = {
    "bach", "j s bach", "johann sebastian bach", "c p e bach", "j c bach",
    "beethoven", "ludwig van beethoven",
    "mozart", "wolfgang amadeus mozart", "w a mozart",
    "chopin", "frederic chopin", "frederic francois chopin",
    "schubert", "franz schubert", "franz peter schubert",
    "brahms", "johannes brahms",
    "schumann", "robert schumann", "clara schumann",
    "liszt", "franz liszt",
    "debussy", "claude debussy", "claude achille debussy",
    "ravel", "maurice ravel",
    "tchaikovsky", "tschaikowsky", "pyotr ilyich tchaikovsky", "piotr ilyich tchaikovsky", "peter ilyich tchaikovsky",
    "rachmaninoff", "rachmaninov", "sergei rachmaninoff", "sergei rachmaninov", "sergey rachmaninov",
    "dvorak", "antonin dvorak",
    "mahler", "gustav mahler",
    "strauss", "richard strauss", "johann strauss", "johann strauss ii",
    "grieg", "edvard grieg", "edvard hagerup grieg",
    "shostakovich", "dmitri shostakovich", "dmitry shostakovich", "dimitri chostakovitch",
    "prokofiev", "sergei prokofiev", "sergey prokofiev",
    "bartok", "bela bartok",
    "vivaldi", "antonio vivaldi",
    "mendelssohn", "felix mendelssohn", "mendelssohn bartholdy", "felix mendelssohn bartholdy",
    "weber", "carl maria von weber",
    "verdi", "giuseppe verdi",
    "paganini", "niccolo paganini", "nicolo paganini",
    "massenet", "jules massenet",
    "satie", "erik satie",
    "faure", "gabriel faure", "gabriel urbain faure",
    "granados", "enrique granados",
    "scriabin", "alexander scriabin",
    "haydn", "joseph haydn", "franz joseph haydn",
    "handel", "haendel", "george frideric handel", "georg friedrich handel",
    "couperin", "francois couperin",
    "gade", "niels gade", "niels w gade",
    "kreisler", "fritz kreisler",
    "elgar", "edward elgar",
    "saint saens", "camille saint saens",
    "berg", "alban berg",
    "mussorgsky", "modest mussorgsky", "modest petrovich mussorgsky", "moussorgsky",
    "rimsky korsakov", "rimsky korsakoff", "nikolai rimsky korsakov",
    "poulenc", "francis poulenc",
    "walton", "william walton",
    "villa lobos", "heitor villa lobos",
    "barber", "samuel barber",
    "vaughan williams", "ralph vaughan williams",
    "schoenberg", "arnold schoenberg",
    "webern", "anton webern",
    "nono", "luigi nono",
    "stockhausen", "karlheinz stockhausen",
    "boulez", "pierre boulez",
    "sibelius", "jean sibelius",
    "bruckner", "anton bruckner",
    "wagner", "richard wagner",
    "puccini", "giacomo puccini",
    "rossini", "gioachino rossini",
    "scarlatti", "domenico scarlatti", "alessandro scarlatti",
    "purcell", "henry purcell",
    "albeniz", "isaac albeniz",
    "falla", "manuel de falla", "de falla",
    "hahn", "reynaldo hahn",
    "szymanowski", "karol szymanowski",
    "orff", "carl orff",
    "britten", "benjamin britten",
    "rota", "nino rota",
    "stravinsky", "igor stravinsky",
    "chausson", "ernest chausson",
    "holst", "gustav holst",
    "part", "arvo part",
    "franck", "cesar franck",
    "janacek", "leos janacek",
    "smetana", "bedrich smetana",
    "berlioz", "hector berlioz",
    "bizet", "georges bizet",
    "gounod", "charles gounod",
    "delibes", "leo delibes",
    "offenbach", "jacques offenbach",
    "donizetti", "gaetano donizetti",
    "bellini", "vincenzo bellini",
    "gluck", "christoph willibald gluck",
    "pergolesi", "giovanni battista pergolesi",
    "albinoni", "tomaso albinoni",
    "pachelbel", "johann pachelbel",
    "telemann", "georg philipp telemann",
    "corelli", "arcangelo corelli",
    "monteverdi", "claudio monteverdi",
    "rameau", "jean philippe rameau",
    "lully", "jean baptiste lully",
    "boccherini", "luigi boccherini",
    "respighi", "ottorino respighi",
    "rodrigo", "joaquin rodrigo",
    "borodin", "alexander borodin",
    "glazunov", "alexander glazunov",
    "bruch", "max bruch",
    "sarasate", "pablo de sarasate",
    "wieniawski", "henri wieniawski",
    "lalo", "edouard lalo",
    "dukas", "paul dukas",
    "chabrier", "emmanuel chabrier",
    "milhaud", "darius milhaud",
    "messiaen", "olivier messiaen",
    "kodaly", "zoltan kodaly",
    "nielsen", "carl nielsen",
    "copland", "aaron copland",
    "gershwin", "george gershwin",
    "bernstein", "leonard bernstein",
    "rautavaara", "einojuhani rautavaara",
    "ysaye", "eugene ysaye",
    "tarrega", "francisco tarrega",
    "sor", "fernando sor",
    "giuliani", "mauro giuliani",
    "styne", "jule styne",
}

NON_WORK_PREFIX_RE = re.compile(
    r"^(?:part|act|acte|akt|scene|tableau|book|livre|heft|cd|disc|disk|vol\.?|side)\s+[IVX\d]+$",
    re.I,
)
MVT_START_RE = re.compile(
    r"^(?:(?:[IVX]{1,4}|\d{1,2}[a-z]?)\.\s+.+|(?:Part|Act|Acte|Akt|Scene|Tableau|Book)\s+[IVX\d]+.*|"
    r"(?:Overture|Prelude|Pr[eé]lude|Introduction|Finale|Intermezzo|Epilogue|Prologue)\b.*|\[Excerpt\].*)$",
    re.I,
)


def _norm_ascii(s: str) -> str:
    s = unicodedata.normalize("NFKD", s or "")
    s = "".join(ch for ch in s if not unicodedata.combining(ch))
    s = re.sub(r"[^a-z0-9]+", " ", s.lower())
    return " ".join(s.split())


def is_composer_token(s: str | None) -> bool:
    """Return True if `s` is solely a classical composer name/surname (never a Work title)."""
    key = _norm_ascii(s or "")
    if not key:
        return False
    if key in ROON_COMPOSER_NAMES:
        return True
    # Handle initialed composer variants like "R. Strauss", "W. A. Mozart", "J. S. Bach", "P. I. Tchaikovsky", "L. van Beethoven"
    stripped = re.sub(r"^(?:[a-z]\s+){1,3}(?:(?:van|von|de|di|da)\s+)?", "", key)
    if stripped and stripped != key and stripped in ROON_COMPOSER_NAMES:
        return True
    return False


def _is_pure_east_asian(s: str) -> bool:
    return bool(CJK_KANA_HANGUL_RE.search(s or "")) and not bool(LATIN_RE.search(s or ""))


def _is_cross_script(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return False
    a_cjk, b_cjk = bool(CJK_KANA_HANGUL_RE.search(a)), bool(CJK_KANA_HANGUL_RE.search(b))
    return a_cjk != b_cjk


class RoonBrowseClient:
    def __init__(self, base_url: str = DEFAULT_ROON_URL, session_key: str = SESSION_KEY) -> None:
        self.base_url = base_url.rstrip("/")
        self.session_key = session_key
        self._albums_item_key: str | None = None

    def _post(self, path: str, payload: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            self.base_url + path,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def navigate_to_albums_list(self) -> int:
        """Reset isolated browse session to Library -> Albums and return total album count."""
        self._post("/api/browse", {"hierarchy": "browse", "pop_all": True, "multi_session_key": self.session_key})
        l0 = self._post("/api/browse/load", {"hierarchy": "browse", "multi_session_key": self.session_key, "offset": 0, "count": 50})
        lib_key = next(i["item_key"] for i in l0.get("items", []) if i.get("title") == "Library")
        self._post("/api/browse", {"hierarchy": "browse", "item_key": lib_key, "multi_session_key": self.session_key})
        l1 = self._post("/api/browse/load", {"hierarchy": "browse", "multi_session_key": self.session_key, "offset": 0, "count": 50})
        alb_key = next(i["item_key"] for i in l1.get("items", []) if i.get("title") == "Albums")
        b = self._post("/api/browse", {"hierarchy": "browse", "item_key": alb_key, "multi_session_key": self.session_key})
        return int((b.get("list") or {}).get("count") or 0)

    def fetch_all_albums(self) -> list[dict[str, Any]]:
        total = self.navigate_to_albums_list()
        albums: list[dict[str, Any]] = []
        offset = 0
        page = 100
        while offset < total:
            res = self._post(
                "/api/browse/load",
                {"hierarchy": "browse", "multi_session_key": self.session_key, "offset": offset, "count": page},
            )
            items = res.get("items") or []
            if not items:
                break
            for i, item in enumerate(items):
                albums.append({
                    "roon_index": offset + i,
                    "title": item.get("title") or "",
                    "subtitle": item.get("subtitle"),
                    "image_key": item.get("image_key"),
                    "item_key": item.get("item_key"),
                })
            offset += len(items)
        return albums

    def fetch_album_tracks(self, roon_index: int) -> list[dict[str, Any]]:
        """Load the exact tracklist of Roon album at `roon_index` (must be at Albums level)."""
        page = self._post(
            "/api/browse/load",
            {"hierarchy": "browse", "multi_session_key": self.session_key, "offset": roon_index, "count": 1},
        )
        items = page.get("items") or []
        if not items or not items[0].get("item_key"):
            return []
        item_key = items[0]["item_key"]
        b = self._post("/api/browse", {"hierarchy": "browse", "item_key": item_key, "multi_session_key": self.session_key})
        count = int((b.get("list") or {}).get("count") or 0)

        tracks: list[dict[str, Any]] = []
        offset = 0
        order = 0
        while offset < count:
            res = self._post(
                "/api/browse/load",
                {"hierarchy": "browse", "multi_session_key": self.session_key, "offset": offset, "count": 100},
            )
            chunk = res.get("items") or []
            if not chunk:
                break
            for it in chunk:
                t = (it.get("title") or "").strip()
                if not t or t in ("Play Album", "Play Now", "Add Next", "Queue", "Start Radio"):
                    continue
                order += 1
                disc_num, track_num, clean_t = parse_roon_track_title(t)
                r_work, r_mvt = split_roon_work_movement(clean_t)
                tracks.append({
                    "track_order": order,
                    "disc_num": disc_num,
                    "track_num": track_num,
                    "raw_title": t,
                    "clean_title": clean_t,
                    "subtitle": it.get("subtitle"),
                    "roon_work": r_work,
                    "roon_movement": r_mvt,
                })
            offset += len(chunk)

        # Pop back to Albums list cleanly
        self._post("/api/browse", {"hierarchy": "browse", "pop_levels": 1, "multi_session_key": self.session_key})
        return tracks


def parse_roon_track_title(raw: str) -> tuple[int | None, int | None, str]:
    """Parse Roon Browse track prefix like '1-10 Apollon...' or '3. Track Name'."""
    m = ROON_TRACK_PREFIX_RE.match(raw.strip())
    if not m:
        return None, None, raw.strip()
    if m.group(1) and m.group(2):
        return int(m.group(1)), int(m.group(2)), m.group(4).strip()
    return 1, int(m.group(3)), m.group(4).strip()


def split_roon_work_movement(clean_title: str) -> tuple[str | None, str | None]:
    """Extract Roon's canonical 'Work: Movement' formatting safely.

    Fixes two Roon Browse API artifacts:
      1. Never misparse a leading composer prefix ('Beethoven: Violin Romance No. 1...')
         as `roon_work = 'Beethoven'`.
      2. Deduplicate Roon Browse's '<Work>: <Composer>: <Work>: <Movement>' concatenation
         (e.g., 'Symphony No. 1...: Beethoven: Symphony No. 1...: I. Adagio').
    """
    t = (clean_title or "").strip()
    if not t or ": " not in t:
        return None, None

    segs = [s.strip() for s in re.split(r":\s+", t) if s.strip()]
    if len(segs) < 2:
        return None, None

    # 1. Strip leading composer prefix ("Beethoven: ..." or "Rota: Romeo And Juliet: Love Theme")
    if is_composer_token(segs[0]):
        rem = ": ".join(segs[1:])
        if ": " in rem:
            return split_roon_work_movement(rem)
        return None, None

    # 2. Deduplicate Roon Browse's "<WorkA>: <Composer>: <WorkB>[: <Movement...>]" pattern
    if len(segs) >= 3 and is_composer_token(segs[1]):
        work_a = segs[0]
        if len(segs) >= 4:
            work_b = segs[2]
            mvt = ": ".join(segs[3:])
            # Prefer clean Western work over localized CJK/Hangul/Kana header or noisy '/ 5' header
            if _is_pure_east_asian(work_a) or re.search(r"\s/\s*\d+\b", work_a):
                work = work_b
            elif text_similarity(work_a, work_b) >= 0.55:
                work = work_a
            else:
                # e.g., "Funérailles: Liszt: Harmonies poétiques et religieuses, S. 173: VII. Funérailles"
                work = work_b if len(work_b) > len(work_a) else work_a
            if is_composer_token(work) or NON_WORK_PREFIX_RE.match(work):
                return None, None
            return work, mvt
        else:
            # Exactly 3 segments: "<Header>: <Composer>: <Rest>"
            rest = segs[2]
            if _is_pure_east_asian(work_a) and LATIN_RE.search(rest):
                # Localized header + Composer + standalone English title (e.g., "フナウタ: Chopin: Barcarolle...")
                return None, None
            if MVT_START_RE.match(rest):
                return (work_a, rest) if not is_composer_token(work_a) else (None, None)
            if text_similarity(work_a, rest) >= 0.60:
                return None, None
            return (work_a, rest) if not is_composer_token(work_a) else (None, None)

    # 3. Direct duplicated work prefix: "<Work>: <Work>: <Movement...>"
    if len(segs) >= 3 and len(segs[0]) >= 6 and text_similarity(segs[0], segs[1]) >= 0.72:
        work = segs[0]
        mvt = ": ".join(segs[2:])
        if not is_composer_token(work) and not NON_WORK_PREFIX_RE.match(work):
            return work, mvt

    # 4. Standard "Work: 1. Movement" / "Work: I. Movement" / "Work: Part 1..." / "Work: [Excerpt]"
    # Check rightmost segment boundary that begins a numbered/structured movement first
    for idx in range(len(segs) - 1, 0, -1):
        cand_mvt = ": ".join(segs[idx:])
        cand_work = ": ".join(segs[:idx])
        if len(cand_work) >= 4 and MVT_START_RE.match(cand_mvt):
            if not is_composer_token(cand_work) and not NON_WORK_PREFIX_RE.match(cand_work):
                return cand_work, cand_mvt

    # 5. Generic "Work: Movement" fallback (only when left side is NOT a composer or structural label)
    m2 = re.match(r"^(.{5,}?):\s+(.+)$", t)
    if m2:
        w, mv = m2.group(1).strip(), m2.group(2).strip()
        if not is_composer_token(w) and not NON_WORK_PREFIX_RE.match(w):
            return w, mv
    return None, None


def _strip_composer_prefix_for_sim(title: str) -> str:
    m = re.match(r"^\s*([^:\-–—]{3,45}?)\s*(?::|\s[-–—]\s)\s*(.+)$", title or "")
    if m and is_composer_token(m.group(1)):
        return m.group(2).strip()
    return (title or "").strip()


def _track_pair_similarity(local_cmp: str, rt: dict[str, Any]) -> float:
    """Compute robust title similarity between a local track title and a Roon track."""
    if not local_cmp:
        return 0.0
    loc_stripped = _strip_composer_prefix_for_sim(local_cmp)
    cands = [rt["clean_title"] or ""]
    if rt.get("roon_movement"):
        cands.append(rt["roon_movement"])
    if rt.get("roon_work") and rt.get("roon_movement"):
        cands.append(f"{rt['roon_work']}: {rt['roon_movement']}")
    best = 0.0
    for c in cands:
        if not c:
            continue
        s1 = text_similarity(local_cmp, c)
        if s1 > best:
            best = s1
        if loc_stripped != local_cmp:
            s2 = text_similarity(loc_stripped, c)
            if s2 > best:
                best = s2
    return best


def align_album_tracks(
    alb: dict[str, Any],
    lfiles: list[dict[str, Any]],
    best_rtracks: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any] | None, str, float | None, str]]:
    """Align local files in one album dir to Roon's tracklist without track-order inversion.

    3-pass global algorithm:
      Pass 1: Exact (disc, track) positional match ONLY when title similarity >= 0.45 AND
              no other Roon track matches the local title substantially better (+0.18).
      Pass 2: Global best-first title match across remaining unmatched tracks (sim >= 0.50),
              with a small (+0.05) positional tie-breaker for repeated movement names.
      Pass 3: Safe positional fallback ONLY for untagged tracks, cross-script (CJK<->Latin)
              translations, or same-order albums (>=70% positional agreement in Pass 1 & sim>=0.30).
    """
    discs = {t["disc_num"] for t in best_rtracks if t.get("disc_num")}
    m_dir_d = re.search(r"(?:cd|disc|disk)\s*0*(\d+)\s*[\]\)]?$", alb["dir_path"], re.I)
    inferred_dir_disc = int(m_dir_d.group(1)) if m_dir_d else None

    loc_meta: list[tuple[int | None, int | None, str]] = []
    for lf in lfiles:
        lt_num = None
        if lf["tracknumber"]:
            m_tr = re.match(r"(\d+)", str(lf["tracknumber"]))
            if m_tr:
                lt_num = int(m_tr.group(1))
        ld_num = None
        if lf["discnumber"]:
            m_d = re.match(r"(\d+)", str(lf["discnumber"]))
            if m_d:
                ld_num = int(m_d.group(1))
        if ld_num is None:
            ld_num = inferred_dir_disc
        local_cmp = lf["title"] or re.sub(r"^\d+[\s._-]+", "", os.path.splitext(lf["filename"])[0])
        loc_meta.append((ld_num, lt_num, local_cmp))

    # Precompute similarity matrix
    sim_mat: list[list[float]] = [
        [_track_pair_similarity(loc_meta[li][2], rt) for rt in best_rtracks]
        for li in range(len(lfiles))
    ]

    assigned: dict[int, tuple[int, str, float]] = {}  # li -> (ri, method, sim)
    used_r: set[int] = set()

    def find_pos_ri(li: int) -> int | None:
        ld_num, lt_num, _ = loc_meta[li]
        if lt_num is None:
            return None
        for ri, rt in enumerate(best_rtracks):
            if ri in used_r:
                continue
            if rt.get("track_num") == lt_num and (ld_num is None or rt.get("disc_num") == ld_num or len(discs) <= 1):
                return ri
        return None

    # Pass 1: Verified positional match (must agree on title & not be beaten by a reordered track)
    pass1_pos_hits = 0
    for li, lf in enumerate(lfiles):
        if not lf["title"]:
            continue
        ri = find_pos_ri(li)
        if ri is None:
            continue
        pos_sim = sim_mat[li][ri]
        best_other_sim = max((sim_mat[li][rj] for rj in range(len(best_rtracks)) if rj != ri), default=0.0)
        if pos_sim >= 0.45 and best_other_sim < pos_sim + 0.18:
            ld_num = loc_meta[li][0]
            assigned[li] = (ri, "disc_track_pos" if ld_num is not None else "track_pos", pos_sim)
            used_r.add(ri)
            pass1_pos_hits += 1

    # Pass 2: Global best-first title match across remaining tracks (rescues reordered works!)
    pair_cands: list[tuple[float, float, int, int]] = []
    for li, lf in enumerate(lfiles):
        if li in assigned:
            continue
        ld_num, lt_num, local_cmp = loc_meta[li]
        if not local_cmp:
            continue
        for ri, rt in enumerate(best_rtracks):
            if ri in used_r:
                continue
            s = sim_mat[li][ri]
            if s >= 0.50:
                pos_bonus = 0.05 if (lt_num is not None and rt.get("track_num") == lt_num and (ld_num is None or rt.get("disc_num") == ld_num or len(discs) <= 1)) else 0.0
                pair_cands.append((s + pos_bonus, s, li, ri))
    pair_cands.sort(key=lambda x: -x[0])
    for _, raw_s, li, ri in pair_cands:
        if li in assigned or ri in used_r:
            continue
        assigned[li] = (ri, "title_match", raw_s)
        used_r.add(ri)

    # Pass 3: Safe positional fallback ONLY for untagged, cross-script, or high-order-agreement albums
    titled_count = sum(1 for lf in lfiles if lf["title"])
    same_order_album = (
        len(best_rtracks) == len(lfiles)
        and titled_count > 0
        and (pass1_pos_hits / titled_count) >= 0.65
    )
    for li, lf in enumerate(lfiles):
        if li in assigned:
            continue
        ri = find_pos_ri(li)
        if ri is None and len(best_rtracks) == len(lfiles) and li not in used_r:
            ri = li
        if ri is None or ri in used_r:
            continue
        rt = best_rtracks[ri]
        pos_sim = sim_mat[li][ri]
        if not lf["title"]:
            assigned[li] = (ri, "untagged_pos", pos_sim)
            used_r.add(ri)
        elif _is_cross_script(lf["title"], rt.get("clean_title")):
            assigned[li] = (ri, "pos_cross_script", pos_sim)
            used_r.add(ri)
        elif same_order_album and pos_sim >= 0.25:
            ld_num = loc_meta[li][0]
            assigned[li] = (ri, "disc_track_pos" if ld_num is not None else "track_pos", pos_sim)
            used_r.add(ri)

    out: list[tuple[dict[str, Any], dict[str, Any] | None, str, float | None, str]] = []
    for li, lf in enumerate(lfiles):
        if li in assigned:
            ri, method, sim_val = assigned[li]
            rt = best_rtracks[ri]
            if not lf["title"]:
                status = "missing_local_title"
            elif sim_val >= 0.72:
                status = "matched"
            else:
                status = "title_diff"
            out.append((lf, rt, method, round(sim_val, 4), status))
        else:
            out.append((lf, None, "none", None, "unmatched_track"))
    return out


def run_roon_reconciliation(db_path: Path, roon_url: str = DEFAULT_ROON_URL) -> None:
    t0 = time.monotonic()
    client = RoonBrowseClient(roon_url)

    print(f"Fetching Roon Core Library -> Albums from {roon_url}...", flush=True)
    roon_albums = client.fetch_all_albums()
    print(f"Indexed {len(roon_albums)} albums from live Roon Core in {time.monotonic()-t0:.2f}s.", flush=True)

    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.executescript(ROON_SCHEMA_SQL)

    # Register Roon in catalog_sites
    conn.execute(
        """
        INSERT INTO catalog_sites
            (slug, name, category, url, api_type, auth_required, free_tier, lookup_keys, strengths, reconciled_live, notes)
        VALUES
            ('roon', 'Roon Core (Local Library Metadata)', 'Local Hi-Fi Library Engine (TiVo/AllMusic + MusicBrainz + Qobuz)',
             'https://roon.app', 'Local Roon Browse API (com.roonlabs.browse:1 via roon-remote)', 0,
             'Local Roon Core installation', 'Library Albums, Tracks, Composers, Genres, Search',
             'Fuses TiVo/AllMusic + MusicBrainz + Qobuz + local file tags into canonical classical Work:Movement formatting and rich performer/composer/engineer credits.',
             1, 'Reconciled live read-only against local Roon Core via roon-remote Browse API.')
        ON CONFLICT(slug) DO UPDATE SET reconciled_live = 1, notes = excluded.notes
        """
    )

    conn.executemany(
        "INSERT INTO roon_library_albums (roon_index, title, subtitle, image_key) VALUES (?, ?, ?, ?)",
        [(a["roon_index"], a["title"], a["subtitle"], a["image_key"]) for a in roon_albums],
    )
    conn.commit()

    # Load all 424 local music albums + their local tracks + existing MB/Discogs titles for matching
    local_albums = [
        dict(r)
        for r in conn.execute("""
            SELECT a.*,
                   (SELECT remote_title FROM catalog_matches m WHERE m.album_id = a.id AND m.source = 'musicbrainz') AS mb_title,
                   (SELECT remote_title FROM catalog_matches m WHERE m.album_id = a.id AND m.source = 'discogs') AS dc_title
            FROM albums a
            WHERE a.is_podcast = 0
            ORDER BY a.dir_path
        """)
    ]

    local_files_by_dir: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute("""
        SELECT f.id AS file_id, f.dir_path, f.filename, f.duration_sec,
               s.title, s.tracknumber, s.discnumber
        FROM files f
        JOIN v_audio_summary s ON s.file_id = f.id
        WHERE f.is_audio = 1
        ORDER BY f.dir_path, f.filename
    """):
        local_files_by_dir[r["dir_path"]].append(dict(r))

    # Pre-index normalized Roon album tokens for instant candidate pre-filtering (<1s instead of O(N*M) SequenceMatcher!)
    STOPWORDS = {"the", "and", "of", "in", "for", "no", "op", "on", "at", "to", "a", "an", "by", "de", "la", "le", "les", "des", "von", "der", "die", "das", "cd", "disc", "vol"}
    def key_tokens(s: str) -> set[str]:
        toks = set()
        for w in s.split():
            if len(w) >= 2 and w not in STOPWORDS:
                toks.add(w)
            elif any("\u4e00" <= ch <= "\u9fff" or "\u3040" <= ch <= "\u30ff" for ch in w):
                for ch in w:
                    toks.add(ch)
        return toks

    roon_by_idx: dict[int, tuple[dict[str, Any], str, str]] = {}
    inverted: dict[str, list[int]] = defaultdict(list)
    for ra in roon_albums:
        nt = norm_text(clean_album_for_search(ra["title"]))
        ns = norm_text(clean_artist_for_search(ra["subtitle"]))
        r_idx = ra["roon_index"]
        roon_by_idx[r_idx] = (ra, nt, ns)
        for tok in key_tokens(nt) | key_tokens(ns):
            inverted[tok].append(r_idx)

    # Find top candidate Roon indices for every local album
    cand_indices_needed: set[int] = set()
    album_candidates: dict[int, list[tuple[float, dict[str, Any]]]] = {}

    for alb in local_albums:
        aid = alb["id"]
        loc_titles = [
            t for t in dict.fromkeys([alb["local_album"], alb["query_album"], alb["mb_title"], alb["dc_title"]])
            if t
        ]
        loc_artist = alb["local_albumartist"] or alb["local_artist"] or alb["query_artist"] or ""
        q_toks: set[str] = set()
        for lt in loc_titles:
            q_toks |= key_tokens(norm_text(clean_album_for_search(lt)))
        q_toks |= key_tokens(norm_text(clean_artist_for_search(loc_artist)))

        cand_hits: dict[int, int] = defaultdict(int)
        for tok in q_toks:
            for r_idx in inverted.get(tok, ()):
                cand_hits[r_idx] += 1
        # Only score top 40 token-overlapping Roon albums!
        shortlist = [r_idx for r_idx, _ in sorted(cand_hits.items(), key=lambda x: -x[1])[:40]]

        scored: list[tuple[float, dict[str, Any]]] = []
        for r_idx in shortlist:
            ra, _, _ = roon_by_idx[r_idx]
            best_t_sc = 0.0
            for lt in loc_titles:
                sc = score_candidate(
                    lt, loc_artist, alb["group_track_count"], None,
                    ra["title"], ra["subtitle"], None, None,
                )
                if sc > best_t_sc:
                    best_t_sc = sc
            if best_t_sc >= 0.56:
                scored.append((best_t_sc, ra))

        scored.sort(key=lambda x: -x[0])
        top_cands = scored[:3]
        album_candidates[aid] = top_cands
        for _, ra in top_cands:
            cand_indices_needed.add(ra["roon_index"])

    print(
        f"Fetching tracklists for {len(cand_indices_needed)} candidate Roon albums covering {sum(1 for v in album_candidates.values() if v)}/{len(local_albums)} local directories...",
        flush=True,
    )

    # Fetch Roon tracklists for all needed candidate indices
    roon_tracks_cache: dict[int, list[dict[str, Any]]] = {}
    t_fetch = time.monotonic()
    for idx_i, r_idx in enumerate(sorted(cand_indices_needed), start=1):
        try:
            tracks = client.fetch_album_tracks(r_idx)
        except Exception:
            # Re-sync browse position cleanly on any transient error
            client.navigate_to_albums_list()
            tracks = client.fetch_album_tracks(r_idx)
        roon_tracks_cache[r_idx] = tracks
        discs = {t["disc_num"] for t in tracks if t["disc_num"]}
        conn.execute(
            "UPDATE roon_library_albums SET track_count = ?, disc_count = ?, fetched_tracks = 1 WHERE roon_index = ?",
            (len(tracks), len(discs) if discs else (1 if tracks else 0), r_idx),
        )
        if tracks:
            conn.executemany(
                """
                INSERT INTO roon_library_tracks
                    (roon_index, track_order, disc_num, track_num, raw_title, clean_title, subtitle, roon_work, roon_movement)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        r_idx, t["track_order"], t["disc_num"], t["track_num"],
                        t["raw_title"], t["clean_title"], t["subtitle"], t["roon_work"], t["roon_movement"],
                    )
                    for t in tracks
                ],
            )
        if idx_i % 100 == 0 or idx_i == len(cand_indices_needed):
            conn.commit()
            print(f"[Roon] Fetched tracklists {idx_i}/{len(cand_indices_needed)} ({time.monotonic()-t_fetch:.1f}s)", flush=True)

    # Re-score candidates WITH actual track count + track title overlap & align every track!
    matched_albums = 0
    matched_tracks_total = 0

    for alb in local_albums:
        aid = alb["id"]
        cands = album_candidates.get(aid) or []
        if not cands:
            continue
        lfiles = local_files_by_dir.get(alb["dir_path"], [])
        loc_titles_sample = [
            (f["title"] or re.sub(r"^\d+[\s._-]+", "", os.path.splitext(f["filename"])[0]))
            for f in lfiles[:10]
        ]

        best_final_sc = 0.0
        best_ra = None
        best_rtracks: list[dict[str, Any]] = []
        best_tr_overlap = 0.0

        for pre_sc, ra in cands:
            rtracks = roon_tracks_cache.get(ra["roon_index"], [])
            if not rtracks:
                continue
            # Track count score (compare against either dir track_count or group_track_count!)
            rt_cnt = len(rtracks)
            tc_exact = (rt_cnt == alb["track_count"] or rt_cnt == alb["group_track_count"])
            tc_close = (abs(rt_cnt - alb["track_count"]) <= 2 or abs(rt_cnt - alb["group_track_count"]) <= 2)

            # Sample track title overlap (verify it's genuinely the same album/performance!)
            if loc_titles_sample:
                sims = []
                for lt in loc_titles_sample:
                    best_s = max(
                        (max(text_similarity(lt, rt["clean_title"]), text_similarity(lt, rt["roon_movement"] or "")) for rt in rtracks),
                        default=0.0,
                    )
                    sims.append(best_s)
                tr_overlap = sum(sims) / len(sims)
            else:
                tr_overlap = 0.0

            final_sc = 0.45 * pre_sc + 0.40 * tr_overlap + (0.15 if tc_exact else (0.10 if tc_close else 0.02))
            if tc_exact and tr_overlap >= 0.72:
                final_sc = max(final_sc, 0.94)
            final_sc = round(min(0.99, final_sc), 4)
            if final_sc > best_final_sc:
                best_final_sc = final_sc
                best_ra = ra
                best_rtracks = rtracks
                best_tr_overlap = tr_overlap

        if best_ra is None or best_final_sc < 0.62:
            continue

        matched_albums += 1
        discs = {t["disc_num"] for t in best_rtracks if t["disc_num"]}
        exact = best_final_sc >= 0.93
        method = (
            "roon_exact_title_and_tracks"
            if exact
            else ("roon_multidisc_tracks" if len(discs) > 1 else "roon_title_track_overlap")
        )
        # Save into catalog_matches under source='roon'
        save_match(
            conn,
            aid,
            {
                "source": "roon",
                "match_method": method,
                "confidence_score": best_final_sc,
                "confidence_tier": confidence_tier(best_final_sc, exact=exact),
                "remote_id": str(best_ra["roon_index"]),
                "remote_secondary_id": best_ra.get("image_key"),
                "remote_url": None,
                "remote_title": best_ra["title"],
                "remote_artist": best_ra["subtitle"],
                "remote_date": None,
                "remote_country": None,
                "remote_label": None,
                "remote_catno": None,
                "remote_barcode": None,
                "remote_genre": None,
                "remote_track_count": len(best_rtracks),
                "remote_disc_count": len(discs) or 1,
                "remote_format": "Roon Library",
                "remote_status": "Roon Core",
                "tracks": [
                    {
                        "disc": t["disc_num"] or 1,
                        "track": t["track_num"] or t["track_order"],
                        "title": t["clean_title"],
                        "duration_sec": None,
                        "recording_id": None,
                        "isrc": None,
                        "artist": t["subtitle"],
                        "work": t["roon_work"],
                        "movement": t["roon_movement"],
                    }
                    for t in best_rtracks
                ],
                "urls": [],
            },
        )

        # Align every local audio track in this directory to Roon's tracklist!
        for lf, best_rt, m_method, best_sim, t_status in align_album_tracks(alb, lfiles, best_rtracks):
            if best_rt is not None:
                matched_tracks_total += 1
                conn.execute(
                    """
                    INSERT OR REPLACE INTO roon_track_reconciliation (
                        file_id, album_id, roon_index, roon_album_title, roon_album_subtitle,
                        match_method, title_similarity, local_title, roon_raw_title, roon_clean_title,
                        roon_work, roon_movement, roon_credits, local_disc, local_track,
                        roon_disc, roon_track, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lf["file_id"], aid, best_ra["roon_index"], best_ra["title"], best_ra["subtitle"],
                        m_method, best_sim, lf["title"], best_rt["raw_title"], best_rt["clean_title"],
                        best_rt["roon_work"], best_rt["roon_movement"], best_rt["subtitle"],
                        lf["discnumber"], lf["tracknumber"], best_rt["disc_num"], best_rt["track_num"], t_status,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO roon_track_reconciliation (
                        file_id, album_id, roon_index, roon_album_title, roon_album_subtitle,
                        match_method, title_similarity, local_title, roon_raw_title, roon_clean_title,
                        roon_work, roon_movement, roon_credits, local_disc, local_track,
                        roon_disc, roon_track, status
                    ) VALUES (?, ?, ?, ?, ?, 'none', NULL, ?, NULL, NULL, NULL, NULL, NULL, ?, ?, NULL, NULL, 'unmatched_track')
                    """,
                    (
                        lf["file_id"], aid, best_ra["roon_index"], best_ra["title"], best_ra["subtitle"],
                        lf["title"], lf["discnumber"], lf["tracknumber"],
                    ),
                )

    conn.commit()
    conn.execute("ANALYZE;")
    echo_albums = detect_local_tag_echo_albums(conn)
    conn.close()
    print(
        f"Roon reconciliation complete in {time.monotonic()-t0:.2f}s: "
        f"{matched_albums}/{len(local_albums)} music directories matched, {matched_tracks_total} tracks aligned to live Roon Core!",
        flush=True,
    )
    echo_warn = format_local_tag_echo_warning(echo_albums, matched_albums)
    if echo_warn:
        print(echo_warn, flush=True)


def detect_local_tag_echo_albums(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Return matched albums where Roon returned exact copies of local album + all aligned track titles.

    Used to warn when Roon's `Prefer file` setting is likely echoing embedded local tags
    instead of returning Roon Cloud metadata.
    """
    rows = conn.execute(
        """
        SELECT
            r.album_id,
            a.dir_path,
            a.local_album,
            r.roon_album_title,
            r.local_title,
            r.roon_clean_title
        FROM roon_track_reconciliation r
        JOIN albums a ON a.id = r.album_id
        WHERE r.status != 'unmatched_track'
          AND r.roon_clean_title IS NOT NULL
        ORDER BY r.album_id, r.file_id
        """
    ).fetchall()

    by_album: dict[int, dict[str, Any]] = {}
    for row in rows:
        aid = int(row["album_id"])
        info = by_album.setdefault(
            aid,
            {
                "album_id": aid,
                "dir_path": row["dir_path"],
                "local_album": (row["local_album"] or "").strip(),
                "roon_album_title": (row["roon_album_title"] or "").strip(),
                "aligned_tracks": 0,
                "comparable_tracks": 0,
                "exact_echo_tracks": 0,
            },
        )
        info["aligned_tracks"] += 1
        lt = (row["local_title"] or "").strip()
        rt = (row["roon_clean_title"] or "").strip()
        if lt and rt:
            info["comparable_tracks"] += 1
            if lt == rt:
                info["exact_echo_tracks"] += 1

    echo_albums: list[dict[str, Any]] = []
    for info in by_album.values():
        if (
            info["comparable_tracks"] > 0
            and info["exact_echo_tracks"] == info["comparable_tracks"]
            and info["local_album"]
            and info["local_album"] == info["roon_album_title"]
        ):
            echo_albums.append(info)
    return echo_albums


def format_local_tag_echo_warning(
    echo_albums: list[dict[str, Any]],
    matched_albums: int,
) -> str | None:
    """Format a concise warning when Roon likely echoed local file tags under `Prefer file`."""
    if not echo_albums:
        return None
    lines = [
        f"[WARNING] Roon returned exact copies of local album + track titles on "
        f"{len(echo_albums)}/{matched_albums} matched album(s) (`Prefer file` may be active):"
    ]
    for info in echo_albums[:5]:
        lines.append(
            f"  - {info['dir_path']} ({info['exact_echo_tracks']}/{info['comparable_tracks']} tracks identical)"
        )
    if len(echo_albums) > 5:
        lines.append(f"  ... and {len(echo_albums) - 5} more album(s)")
    if len(echo_albums) > 10:
        lines.append(
            "  To capture Roon Cloud metadata for a full-library audit, temporarily set "
            "Roon Settings -> Library -> Import Settings to 'Prefer Roon', let Roon reindex, and re-run."
        )
    else:
        lines.append(
            "  To capture Roon Cloud metadata without touching global settings, select these album(s) in Roon -> "
            "Edit -> Metadata Preference -> 'Prefer Roon' (or match a Qobuz/TIDAL twin with --with-roon), then re-run."
        )
    return "\n".join(lines)


def realign_from_cached_roon(db_path: Path) -> None:
    """Re-parse cached `roon_library_tracks` and re-align `roon_track_reconciliation` without shifting `roon_index`.

    Preserves 100% synchronization with `gemini_adjudications.roon_same_release_prob` while applying
    the fixed `split_roon_work_movement()` and 3-pass `align_album_tracks()` logic.
    Strictly read-only toward `$HOME/Music` (never opens any audio file).
    """
    t0 = time.monotonic()
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row

    # 1. Re-parse roon_work & roon_movement on all cached roon_library_tracks
    updated_tracks = 0
    rtracks_by_idx: dict[int, list[dict[str, Any]]] = defaultdict(list)
    rows = conn.execute(
        "SELECT id, roon_index, track_order, disc_num, track_num, raw_title, clean_title, subtitle, roon_work, roon_movement "
        "FROM roon_library_tracks ORDER BY roon_index, track_order"
    ).fetchall()
    batch_updates: list[tuple[str | None, str | None, int]] = []
    for r in rows:
        d = dict(r)
        new_w, new_m = split_roon_work_movement(d["clean_title"])
        if new_w != d["roon_work"] or new_m != d["roon_movement"]:
            batch_updates.append((new_w, new_m, d["id"]))
            updated_tracks += 1
        d["roon_work"] = new_w
        d["roon_movement"] = new_m
        rtracks_by_idx[d["roon_index"]].append(d)

    if batch_updates:
        conn.executemany(
            "UPDATE roon_library_tracks SET roon_work = ?, roon_movement = ? WHERE id = ?",
            batch_updates,
        )

    # 2. Load local albums & audio files
    local_albums = {
        r["id"]: dict(r)
        for r in conn.execute("SELECT * FROM albums WHERE is_podcast = 0")
    }
    local_files_by_dir: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in conn.execute("""
        SELECT f.id AS file_id, f.dir_path, f.filename, f.duration_sec,
               s.title, s.tracknumber, s.discnumber
        FROM files f
        JOIN v_audio_summary s ON s.file_id = f.id
        WHERE f.is_audio = 1
        ORDER BY f.dir_path, f.filename
    """):
        local_files_by_dir[r["dir_path"]].append(dict(r))

    # 3. Rebuild roon_track_reconciliation & refresh catalog_matches(source='roon').tracks_json
    conn.execute("DELETE FROM roon_track_reconciliation")
    roon_matches = conn.execute(
        "SELECT album_id, CAST(remote_id AS INT) AS roon_index, remote_title, remote_artist "
        "FROM catalog_matches WHERE source = 'roon'"
    ).fetchall()

    matched_tracks_total = 0
    unmatched_tracks_total = 0
    for rm in roon_matches:
        aid = rm["album_id"]
        alb = local_albums.get(aid)
        if not alb:
            continue
        ridx = rm["roon_index"]
        rtracks = rtracks_by_idx.get(ridx, [])
        if not rtracks:
            continue

        # Update tracks_json inside catalog_matches(source='roon') with fixed work/movement
        tracks_payload = [
            {
                "disc": t["disc_num"] or 1,
                "track": t["track_num"] or t["track_order"],
                "title": t["clean_title"],
                "duration_sec": None,
                "recording_id": None,
                "isrc": None,
                "artist": t["subtitle"],
                "work": t["roon_work"],
                "movement": t["roon_movement"],
            }
            for t in rtracks
        ]
        conn.execute(
            "UPDATE catalog_matches SET tracks_json = ? WHERE album_id = ? AND source = 'roon'",
            (json.dumps(tracks_payload, ensure_ascii=False), aid),
        )

        lfiles = local_files_by_dir.get(alb["dir_path"], [])
        for lf, best_rt, m_method, best_sim, t_status in align_album_tracks(alb, lfiles, rtracks):
            if best_rt is not None:
                matched_tracks_total += 1
                conn.execute(
                    """
                    INSERT INTO roon_track_reconciliation (
                        file_id, album_id, roon_index, roon_album_title, roon_album_subtitle,
                        match_method, title_similarity, local_title, roon_raw_title, roon_clean_title,
                        roon_work, roon_movement, roon_credits, local_disc, local_track,
                        roon_disc, roon_track, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        lf["file_id"], aid, ridx, rm["remote_title"], rm["remote_artist"],
                        m_method, best_sim, lf["title"], best_rt["raw_title"], best_rt["clean_title"],
                        best_rt["roon_work"], best_rt["roon_movement"], best_rt["subtitle"],
                        lf["discnumber"], lf["tracknumber"], best_rt["disc_num"], best_rt["track_num"], t_status,
                    ),
                )
            else:
                unmatched_tracks_total += 1
                conn.execute(
                    """
                    INSERT INTO roon_track_reconciliation (
                        file_id, album_id, roon_index, roon_album_title, roon_album_subtitle,
                        match_method, title_similarity, local_title, roon_raw_title, roon_clean_title,
                        roon_work, roon_movement, roon_credits, local_disc, local_track,
                        roon_disc, roon_track, status
                    ) VALUES (?, ?, ?, ?, ?, 'none', NULL, ?, NULL, NULL, NULL, NULL, NULL, ?, ?, NULL, NULL, 'unmatched_track')
                    """,
                    (
                        lf["file_id"], aid, ridx, rm["remote_title"], rm["remote_artist"],
                        lf["title"], lf["discnumber"], lf["tracknumber"],
                    ),
                )

    conn.commit()
    conn.execute("ANALYZE;")
    conn.close()
    print(
        f"Cached Roon re-alignment complete in {time.monotonic()-t0:.2f}s: "
        f"{updated_tracks} cached track work/mvt rows updated, {matched_tracks_total} tracks aligned, {unmatched_tracks_total} unmatched.",
        flush=True,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only live Roon Core album & track reconciler.")
    parser.add_argument("--db", type=Path, default=Path(__file__).resolve().parent / "music_catalog.db")
    parser.add_argument("--roon-url", type=str, default=DEFAULT_ROON_URL)
    parser.add_argument(
        "--realign-cached",
        action="store_true",
        help="Re-parse cached roon_library_tracks & re-align roon_track_reconciliation without querying Roon Core or shifting roon_index.",
    )
    args = parser.parse_args()
    if args.realign_cached:
        realign_from_cached_roon(args.db)
    else:
        run_roon_reconciliation(args.db, roon_url=args.roon_url)


if __name__ == "__main__":
    main()
