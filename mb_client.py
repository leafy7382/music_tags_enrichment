"""Programmatic MusicBrainz WS/2 API client, OAuth2 writer, label resolver, and work-tree inspector.

Design goals:
  - Uses ONLY MusicBrainz's official public `/ws/2/` REST API (JSON for reads, XML 2.0 + OAuth2
    for supported direct writes: ISRCs and Barcodes).
  - Strictly rate-limited (>= 1.15s between MusicBrainz requests) with thread-safe locking,
    exponential backoff on HTTP 503/429, and optional SQLite caching compatible with
    `reconcile_cache.db`'s `http_cache` table.
  - Pre-resolves exact Label, Artist, Work, and Place MBIDs so MusicBrainz forms never get stuck
    on flaky autocomplete dropdowns.
  - Checks Recording sharing (`/ws/2/recording/{mbid}?inc=releases`) before syncing track
    capitalization changes to underlying recordings.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import requests

MB_WS2_BASE = "https://musicbrainz.org/ws/2"
MB_OAUTH_AUTH_URL = "https://musicbrainz.org/oauth2/authorize"
MB_OAUTH_TOKEN_URL = "https://musicbrainz.org/oauth2/token"
MB_USER_AGENT = "MusicTagsEnrichmentMBWorkbench/1.0 (https://github.com/local/music_tags_enrichment)"
MB_CLIENT_ID_PARAM = "MusicTagsEnrichmentWorkbench-1.0"

# Official MusicBrainz Special Purpose Entity MBIDs
MB_NO_LABEL_MBID = "157afde4-4bf5-4039-8ad2-5a15acc85176"
MB_VARIOUS_ARTISTS_MBID = "89ad4ac3-39f7-470e-963a-56509c546377"
MB_UNKNOWN_ARTIST_MBID = "125ec42a-7229-4250-afc5-e057484327fe"

# Verified authoritative MusicBrainz Relationship Type UUIDs (stable across DB versions)
MB_REL_UUIDS: dict[str, dict[str, Any]] = {
    "parts": {
        "uuid": "ca8d3642-ce5f-49f8-91f2-125d72524e6a",
        "id": 281,
        "entity0": "work",
        "entity1": "work",
        "name": "parts",
    },
    "performance": {
        "uuid": "a3005666-a872-32c3-ad06-98af558e99b0",
        "id": 278,
        "entity0": "recording",
        "entity1": "work",
        "name": "performance",
    },
    "composer": {
        "uuid": "d59d99ea-23d4-4a80-b066-edca32ee158f",
        "id": 168,
        "entity0": "artist",
        "entity1": "work",
        "name": "composer",
    },
    "arranger_work": {
        "uuid": "d3fd781c-5894-47e2-8c12-86cc0e2c8d08",
        "entity0": "artist",
        "entity1": "work",
        "name": "arranger",
    },
    "conductor": {
        "uuid": "234670ce-5f22-4fd0-921b-ef1662695c5d",
        "entity0": "artist",
        "entity1": "recording",
        "name": "conductor",
    },
    "orchestra": {
        "uuid": "3b6616c5-88ba-4341-b4ee-81ce1e6d7ebb",
        "entity0": "artist",
        "entity1": "recording",
        "name": "orchestra",
    },
    "instrument": {
        "uuid": "59054b12-01ac-43ee-a618-285fd397e461",
        "id": 148,
        "entity0": "artist",
        "entity1": "recording",
        "name": "instrument",
    },
    "vocal": {
        "uuid": "0fdbe3c6-7700-4a31-ae54-b53f06ae1cfa",
        "id": 149,
        "entity0": "artist",
        "entity1": "recording",
        "name": "vocal",
    },
    "performer": {
        "uuid": "628a9658-f54c-4142-b0c0-95f031b544da",
        "id": 156,
        "entity0": "artist",
        "entity1": "recording",
        "name": "performer",
    },
    "recorded_at": {
        "uuid": "ad462279-14b0-4180-9b58-571d0eef7c51",
        "entity0": "place",
        "entity1": "recording",
        "name": "recorded at",
    },
}

# Verified MusicBrainz Relationship Attribute UUIDs
MB_ATTR_UUIDS: dict[str, dict[str, Any]] = {
    "live": {"uuid": "70007db6-a8bc-46d7-a770-80e6a0bb551a", "id": 578, "name": "live"},
    "partial": {"uuid": "d2b63be6-91ec-426a-987a-30b47f8aae2d", "id": 579, "name": "partial"},
    "instrumental": {"uuid": "c031ed4f-c9bb-4394-8cf5-e8ce4db512ae", "id": 580, "name": "instrumental"},
    "movement": {"name": "movement"},
    "act": {"name": "act"},
    "number": {"name": "number"},
    "part of collection": {"name": "part of collection"},
}

MBID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
ISRC_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{2}\d{5}$")


def is_valid_mbid(value: str | None) -> bool:
    return bool(value and MBID_RE.match(value.strip()))


def extract_mbid(value: str | None) -> str | None:
    """Extract a 36-char MBID from a bare MBID string or a MusicBrainz URL."""
    if not value:
        return None
    m = re.search(r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})", value, re.I)
    return m.group(1).lower() if m else None


def normalize_isrc(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", value).upper()
    return cleaned if ISRC_RE.match(cleaned) else None


def normalize_barcode(value: str | None) -> str | None:
    if not value:
        return None
    digits = re.sub(r"\D", "", value)
    if len(digits) in (8, 12, 13, 14):
        return digits
    return None


def _norm_compare(text: str | None) -> str:
    if not text:
        return ""
    s = re.sub(r"[^\w]+", " ", text.lower()).strip()
    return " ".join(s.split())


def _token_similarity(a: str, b: str) -> float:
    ta = set(_norm_compare(a).split())
    tb = set(_norm_compare(b).split())
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def _escape_lucene(value: str) -> str:
    """Escape special Lucene characters for MusicBrainz WS/2 search queries."""
    return re.sub(r'([+\-&|!(){}\[\]^"~*?:\\/])', r"\\\1", value.strip())


class MBAPIError(RuntimeError):
    def __init__(self, message: str, status_code: int | None = None, body: str | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


class MBClient:
    """Rate-limited, SQLite-cached MusicBrainz WS/2 client with OAuth2 write support."""

    def __init__(
        self,
        *,
        cache_db: Path | str | None = None,
        min_interval_sec: float = 1.15,
        timeout_sec: float = 20.0,
        user_agent: str = MB_USER_AGENT,
        session: requests.Session | None = None,
        token_file: Path | str | None = None,
    ) -> None:
        self.cache_db = Path(cache_db) if cache_db else None
        self.min_interval_sec = float(min_interval_sec)
        self.timeout_sec = float(timeout_sec)
        self.user_agent = user_agent
        self.session = session or requests.Session()
        self.token_file = Path(token_file) if token_file else None
        self._lock = threading.Lock()
        self._last_request_ts = 0.0
        if self.cache_db:
            self._init_cache_db()

    def _init_cache_db(self) -> None:
        assert self.cache_db is not None
        self.cache_db.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.cache_db, timeout=15.0)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS http_cache (
                    url TEXT PRIMARY KEY,
                    status INTEGER NOT NULL,
                    body TEXT,
                    fetched_at TEXT NOT NULL
                )
                """
            )
            conn.commit()
        finally:
            conn.close()

    def _cache_get(self, url: str) -> tuple[int, str] | None:
        if not self.cache_db or not self.cache_db.exists():
            return None
        conn = sqlite3.connect(self.cache_db, timeout=15.0)
        try:
            row = conn.execute("SELECT status, body FROM http_cache WHERE url = ?", (url,)).fetchone()
            if row and row[0] == 200 and row[1]:
                return int(row[0]), str(row[1])
            return None
        finally:
            conn.close()

    def _cache_put(self, url: str, status: int, body: str) -> None:
        if not self.cache_db:
            return
        conn = sqlite3.connect(self.cache_db, timeout=15.0)
        try:
            conn.execute(
                """
                INSERT INTO http_cache (url, status, body, fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(url) DO UPDATE SET
                    status = excluded.status,
                    body = excluded.body,
                    fetched_at = excluded.fetched_at
                """,
                (url, status, body, dt.datetime.now(dt.timezone.utc).isoformat()),
            )
            conn.commit()
        finally:
            conn.close()

    def _wait_rate_limit(self) -> None:
        with self._lock:
            now = time.monotonic()
            wait = self.min_interval_sec - (now - self._last_request_ts)
            if wait > 0:
                time.sleep(wait)
            self._last_request_ts = time.monotonic()

    def get_json(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        *,
        bypass_cache: bool = False,
        max_retries: int = 3,
    ) -> dict[str, Any]:
        """Perform a rate-limited, cached GET against MusicBrainz WS/2 JSON API."""
        q = dict(params or {})
        q["fmt"] = "json"
        # Stable URL key for cache hits
        sorted_items = sorted((str(k), str(v)) for k, v in q.items() if v is not None and v != "")
        query_str = urllib.parse.urlencode(sorted_items)
        url = f"{MB_WS2_BASE}/{path.lstrip('/')}?{query_str}"

        if not bypass_cache:
            cached = self._cache_get(url)
            if cached:
                return json.loads(cached[1])

        headers = {
            "User-Agent": self.user_agent,
            "Accept": "application/json",
        }
        last_exc: Exception | None = None
        for attempt in range(max_retries):
            self._wait_rate_limit()
            try:
                resp = self.session.get(url, headers=headers, timeout=self.timeout_sec)
            except requests.RequestException as exc:
                last_exc = exc
                if attempt < max_retries - 1:
                    time.sleep(1.5 * (2**attempt))
                    continue
                raise MBAPIError(f"Network error contacting MusicBrainz: {exc}") from exc

            if resp.status_code == 200:
                text = resp.text
                self._cache_put(url, 200, text)
                return json.loads(text)
            if resp.status_code in (429, 503):
                retry_after = resp.headers.get("Retry-After")
                delay = float(retry_after) if (retry_after and retry_after.isdigit()) else (2.0 * (2**attempt))
                if attempt < max_retries - 1:
                    time.sleep(min(delay, 12.0))
                    continue
                raise MBAPIError(
                    f"MusicBrainz rate-limited (HTTP {resp.status_code}) for {path}",
                    status_code=resp.status_code,
                    body=resp.text[:400],
                )
            raise MBAPIError(
                f"MusicBrainz HTTP {resp.status_code} for {path}",
                status_code=resp.status_code,
                body=resp.text[:400],
            )
        raise MBAPIError(f"MusicBrainz request failed: {last_exc}")

    # ------------------------------------------------------------------
    # Search & Lookup Helpers
    # ------------------------------------------------------------------

    def search_labels(
        self,
        query: str,
        *,
        limit: int = 12,
        bypass_cache: bool = False,
    ) -> list[dict[str, Any]]:
        """Search labels and return normalized items ready for MBID-bound selection."""
        q_clean = query.strip()
        if not q_clean:
            return []
        # Direct MBID lookup shortcut
        mbid = extract_mbid(q_clean)
        if mbid:
            lb = self.get_label(mbid, bypass_cache=bypass_cache)
            return [lb] if lb else []

        # Special-purpose [no label] match
        results: list[dict[str, Any]] = []
        if q_clean.lower() in ("[no label]", "no label", "none", "self-released"):
            results.append({
                "mbid": MB_NO_LABEL_MBID,
                "name": "[no label]",
                "label_code": None,
                "country": None,
                "type": "Special Purpose",
                "disambiguation": "Official MusicBrainz special purpose label for self-released/unlabeled items",
                "score": 100,
                "url": f"https://musicbrainz.org/label/{MB_NO_LABEL_MBID}",
            })

        data = self.get_json(
            "label/",
            {"query": q_clean, "limit": limit},
            bypass_cache=bypass_cache,
        )
        seen = {r["mbid"] for r in results}
        for raw in data.get("labels", []):
            gid = raw.get("id")
            if not gid or gid in seen:
                continue
            seen.add(gid)
            lc = raw.get("label-code")
            results.append({
                "mbid": gid,
                "name": raw.get("name", ""),
                "sort_name": raw.get("sort-name", ""),
                "label_code": f"LC-{int(lc):05d}" if isinstance(lc, int) else (str(lc) if lc else None),
                "country": raw.get("country"),
                "type": raw.get("type"),
                "disambiguation": raw.get("disambiguation", ""),
                "life_span": raw.get("life-span") or {},
                "score": int(raw.get("score") or 0),
                "url": f"https://musicbrainz.org/label/{gid}",
            })
        return results

    def get_label(self, mbid: str, *, bypass_cache: bool = False) -> dict[str, Any] | None:
        gid = extract_mbid(mbid)
        if not gid:
            return None
        raw = self.get_json(f"label/{gid}", {"inc": "aliases"}, bypass_cache=bypass_cache)
        lc = raw.get("label-code")
        return {
            "mbid": raw.get("id", gid),
            "name": raw.get("name", ""),
            "sort_name": raw.get("sort-name", ""),
            "label_code": f"LC-{int(lc):05d}" if isinstance(lc, int) else (str(lc) if lc else None),
            "country": raw.get("country"),
            "type": raw.get("type"),
            "disambiguation": raw.get("disambiguation", ""),
            "life_span": raw.get("life-span") or {},
            "score": 100,
            "url": f"https://musicbrainz.org/label/{raw.get('id', gid)}",
        }

    def search_artists(self, query: str, *, limit: int = 12, bypass_cache: bool = False) -> list[dict[str, Any]]:
        q_clean = query.strip()
        if not q_clean:
            return []
        mbid = extract_mbid(q_clean)
        if mbid:
            a = self.get_json(f"artist/{mbid}", {"inc": "aliases"}, bypass_cache=bypass_cache)
            return [self._normalize_artist(a, score=100)]
        data = self.get_json("artist/", {"query": q_clean, "limit": limit}, bypass_cache=bypass_cache)
        return [self._normalize_artist(a) for a in data.get("artists", [])]

    @staticmethod
    def _normalize_artist(raw: dict[str, Any], score: int | None = None) -> dict[str, Any]:
        gid = raw.get("id", "")
        return {
            "mbid": gid,
            "name": raw.get("name", ""),
            "sort_name": raw.get("sort-name", ""),
            "type": raw.get("type"),
            "country": raw.get("country"),
            "disambiguation": raw.get("disambiguation", ""),
            "life_span": raw.get("life-span") or {},
            "score": score if score is not None else int(raw.get("score") or 0),
            "url": f"https://musicbrainz.org/artist/{gid}",
        }

    def search_places(self, query: str, *, limit: int = 10, bypass_cache: bool = False) -> list[dict[str, Any]]:
        q_clean = query.strip()
        if not q_clean:
            return []
        mbid = extract_mbid(q_clean)
        if mbid:
            p = self.get_json(f"place/{mbid}", {}, bypass_cache=bypass_cache)
            return [self._normalize_place(p, score=100)]
        data = self.get_json("place/", {"query": q_clean, "limit": limit}, bypass_cache=bypass_cache)
        return [self._normalize_place(p) for p in data.get("places", [])]

    @staticmethod
    def _normalize_place(raw: dict[str, Any], score: int | None = None) -> dict[str, Any]:
        gid = raw.get("id", "")
        area = raw.get("area") or {}
        return {
            "mbid": gid,
            "name": raw.get("name", ""),
            "type": raw.get("type"),
            "address": raw.get("address", ""),
            "area": area.get("name", ""),
            "disambiguation": raw.get("disambiguation", ""),
            "score": score if score is not None else int(raw.get("score") or 0),
            "url": f"https://musicbrainz.org/place/{gid}",
        }

    def search_releases(self, query: str, *, limit: int = 12, bypass_cache: bool = False) -> list[dict[str, Any]]:
        q_clean = query.strip()
        if not q_clean:
            return []
        mbid = extract_mbid(q_clean)
        if mbid:
            rel = self.get_release_full(mbid, bypass_cache=bypass_cache)
            return [rel]
        data = self.get_json("release/", {"query": q_clean, "limit": limit}, bypass_cache=bypass_cache)
        out: list[dict[str, Any]] = []
        for raw in data.get("releases", []):
            gid = raw.get("id", "")
            labels = [
                {
                    "mbid": (li.get("label") or {}).get("id"),
                    "name": (li.get("label") or {}).get("name"),
                    "catalog_number": li.get("catalog-number"),
                }
                for li in (raw.get("label-info") or [])
            ]
            ac = "".join(
                (item.get("name") or (item.get("artist") or {}).get("name") or "") + (item.get("joinphrase") or "")
                for item in (raw.get("artist-credit") or [])
            )
            media = raw.get("media") or []
            out.append({
                "mbid": gid,
                "title": raw.get("title", ""),
                "artist_credit": ac,
                "date": raw.get("date", ""),
                "country": raw.get("country", ""),
                "status": raw.get("status", ""),
                "barcode": raw.get("barcode"),
                "labels": labels,
                "disc_count": len(media),
                "track_count": raw.get("track-count") or sum(m.get("track-count", 0) for m in media),
                "release_group_mbid": (raw.get("release-group") or {}).get("id"),
                "score": int(raw.get("score") or 0),
                "url": f"https://musicbrainz.org/release/{gid}",
            })
        return out

    def get_release_full(self, mbid: str, *, bypass_cache: bool = False) -> dict[str, Any]:
        """Fetch a complete release including discs, tracks, recordings, linked works, labels, and URLs."""
        gid = extract_mbid(mbid)
        if not gid:
            raise ValueError(f"Invalid Release MBID: {mbid!r}")
        inc = "artists+labels+release-groups+recordings+recording-level-rels+work-rels+artist-rels+place-rels+url-rels+isrcs+discids"
        raw = self.get_json(f"release/{gid}", {"inc": inc}, bypass_cache=bypass_cache)
        return self.parse_release_full(raw)

    @staticmethod
    def parse_release_full(raw: dict[str, Any]) -> dict[str, Any]:
        gid = raw.get("id", "")
        artist_credits = []
        for item in raw.get("artist-credit") or []:
            art = item.get("artist") or {}
            artist_credits.append({
                "mbid": art.get("id"),
                "name": item.get("name") or art.get("name") or "",
                "artist_name": art.get("name") or "",
                "join_phrase": item.get("joinphrase") or "",
            })
        labels = []
        for li in raw.get("label-info") or []:
            lb = li.get("label") or {}
            labels.append({
                "mbid": lb.get("id"),
                "name": lb.get("name") or "",
                "catalog_number": li.get("catalog-number") or "",
                "label_code": lb.get("label-code"),
            })
        media_out = []
        for m in raw.get("media") or []:
            tracks_out = []
            for tr in m.get("tracks") or []:
                rec = tr.get("recording") or {}
                linked_works = []
                rec_artists = []
                rec_places = []
                for rel in rec.get("relations") or []:
                    tt = rel.get("target-type")
                    if tt == "work" and rel.get("work"):
                        wk = rel["work"]
                        linked_works.append({
                            "mbid": wk.get("id"),
                            "title": wk.get("title", ""),
                            "type": wk.get("type"),
                            "attributes": rel.get("attributes") or [],
                            "begin": rel.get("begin"),
                            "end": rel.get("end"),
                        })
                    elif tt == "artist" and rel.get("artist"):
                        ar = rel["artist"]
                        rec_artists.append({
                            "mbid": ar.get("id"),
                            "name": ar.get("name", ""),
                            "role": rel.get("type", ""),
                            "attributes": rel.get("attributes") or [],
                            "begin": rel.get("begin"),
                            "end": rel.get("end"),
                        })
                    elif tt == "place" and rel.get("place"):
                        pl = rel["place"]
                        rec_places.append({
                            "mbid": pl.get("id"),
                            "name": pl.get("name", ""),
                            "role": rel.get("type", ""),
                            "begin": rel.get("begin"),
                            "end": rel.get("end"),
                        })
                tr_ac = "".join(
                    (it.get("name") or (it.get("artist") or {}).get("name") or "") + (it.get("joinphrase") or "")
                    for it in (tr.get("artist-credit") or [])
                )
                tracks_out.append({
                    "track_mbid": tr.get("id"),
                    "position": tr.get("position"),
                    "number": tr.get("number"),
                    "title": tr.get("title", ""),
                    "length_ms": tr.get("length") or rec.get("length"),
                    "artist_credit": tr_ac,
                    "recording_mbid": rec.get("id"),
                    "recording_title": rec.get("title", ""),
                    "isrcs": rec.get("isrcs") or [],
                    "works": linked_works,
                    "artist_rels": rec_artists,
                    "place_rels": rec_places,
                })
            media_out.append({
                "position": m.get("position"),
                "title": m.get("title") or "",
                "format": m.get("format") or "",
                "track_count": m.get("track-count") or len(tracks_out),
                "discids": [d.get("id") for d in (m.get("discs") or []) if d.get("id")],
                "tracks": tracks_out,
            })

        rg = raw.get("release-group") or {}
        tr_rep = raw.get("text-representation") or {}
        urls = [
            {"type": rel.get("type", ""), "url": (rel.get("url") or {}).get("resource", "")}
            for rel in (raw.get("relations") or [])
            if rel.get("target-type") == "url" and (rel.get("url") or {}).get("resource")
        ]
        return {
            "mbid": gid,
            "title": raw.get("title", ""),
            "disambiguation": raw.get("disambiguation", ""),
            "status": raw.get("status", ""),
            "packaging": raw.get("packaging", ""),
            "date": raw.get("date", ""),
            "country": raw.get("country", ""),
            "barcode": raw.get("barcode"),
            "language": tr_rep.get("language", ""),
            "script": tr_rep.get("script", ""),
            "release_group_mbid": rg.get("id"),
            "release_group_title": rg.get("title", ""),
            "primary_type": rg.get("primary-type", ""),
            "artist_credits": artist_credits,
            "artist_credit": "".join(a["name"] + a["join_phrase"] for a in artist_credits),
            "labels": labels,
            "media": media_out,
            "urls": urls,
            "url": f"https://musicbrainz.org/release/{gid}",
        }

    # ------------------------------------------------------------------
    # Work Search & Full Work:Part Tree Inspector
    # ------------------------------------------------------------------

    def search_works(
        self,
        query: str,
        *,
        composer_name: str | None = None,
        composer_mbid: str | None = None,
        work_type: str | None = None,
        limit: int = 15,
        bypass_cache: bool = False,
    ) -> list[dict[str, Any]]:
        q_clean = query.strip()
        mbid = extract_mbid(q_clean)
        if mbid:
            return [self.get_work_tree(mbid, max_depth=1, bypass_cache=bypass_cache)]

        clauses: list[str] = []
        if q_clean:
            clauses.append(f"work:({_escape_lucene(q_clean)})")
        if composer_mbid and is_valid_mbid(composer_mbid):
            clauses.append(f"arid:{composer_mbid}")
        elif composer_name:
            clauses.append(f"artist:({_escape_lucene(composer_name)})")
        if work_type:
            clauses.append(f'type:"{_escape_lucene(work_type)}"')
        if not clauses:
            return []

        full_q = " AND ".join(clauses)
        data = self.get_json("work/", {"query": full_q, "limit": limit}, bypass_cache=bypass_cache)
        out: list[dict[str, Any]] = []
        for raw in data.get("works", []):
            gid = raw.get("id", "")
            composers = []
            for rel in raw.get("relations") or []:
                if rel.get("target-type") == "artist" and rel.get("type") in ("composer", "writer"):
                    ar = rel.get("artist") or {}
                    composers.append({"mbid": ar.get("id"), "name": ar.get("name", "")})
            out.append({
                "mbid": gid,
                "title": raw.get("title", ""),
                "type": raw.get("type"),
                "disambiguation": raw.get("disambiguation", ""),
                "iswcs": raw.get("iswcs") or [],
                "languages": raw.get("languages") or [],
                "attributes": raw.get("attributes") or [],
                "composers": composers,
                "score": int(raw.get("score") or 0),
                "url": f"https://musicbrainz.org/work/{gid}",
            })
        return out

    def get_work_tree(
        self,
        work_mbid: str,
        *,
        max_depth: int = 2,
        bypass_cache: bool = False,
        _seen: set[str] | None = None,
    ) -> dict[str, Any]:
        """Fetch a MusicBrainz Work along with its parent(s), composers, attributes, and ordered child `parts`."""
        gid = extract_mbid(work_mbid)
        if not gid:
            raise ValueError(f"Invalid Work MBID: {work_mbid!r}")
        seen = set(_seen or ())
        seen.add(gid)

        raw = self.get_json(
            f"work/{gid}",
            {"inc": "work-rels+artist-rels+url-rels"},
            bypass_cache=bypass_cache,
        )
        composers = []
        parents = []
        raw_parts: list[tuple[int, dict[str, Any]]] = []

        for rel in raw.get("relations") or []:
            tt = rel.get("target-type")
            rtype = rel.get("type")
            direction = rel.get("direction")
            if tt == "artist" and rtype in ("composer", "writer", "arranger", "lyricist", "librettist"):
                ar = rel.get("artist") or {}
                composers.append({
                    "mbid": ar.get("id"),
                    "name": ar.get("name", ""),
                    "role": rtype,
                })
            elif tt == "work" and rtype == "parts" and rel.get("work"):
                wk = rel["work"]
                order = rel.get("ordering-key")
                order_int = int(order) if order is not None else 999999
                entry = {
                    "mbid": wk.get("id"),
                    "title": wk.get("title", ""),
                    "type": wk.get("type"),
                    "disambiguation": wk.get("disambiguation", ""),
                    "ordering_key": order,
                    "attributes": rel.get("attributes") or [],
                    "url": f"https://musicbrainz.org/work/{wk.get('id')}",
                }
                if direction == "forward":
                    raw_parts.append((order_int, entry))
                else:
                    parents.append(entry)

        raw_parts.sort(key=lambda pair: (pair[0], pair[1]["title"]))
        parts_out: list[dict[str, Any]] = []
        for _, child in raw_parts:
            c_gid = child.get("mbid")
            if max_depth > 1 and c_gid and c_gid not in seen:
                sub = self.get_work_tree(c_gid, max_depth=max_depth - 1, bypass_cache=bypass_cache, _seen=seen)
                child["parts"] = sub.get("parts", [])
                child["composers"] = sub.get("composers", [])
                child["attributes_work"] = sub.get("attributes", [])
            else:
                child["parts"] = []
            parts_out.append(child)

        return {
            "mbid": raw.get("id", gid),
            "title": raw.get("title", ""),
            "type": raw.get("type"),
            "disambiguation": raw.get("disambiguation", ""),
            "iswcs": raw.get("iswcs") or [],
            "languages": raw.get("languages") or [],
            "attributes": raw.get("attributes") or [],
            "composers": composers,
            "parents": parents,
            "parts": parts_out,
            "url": f"https://musicbrainz.org/work/{raw.get('id', gid)}",
        }

    def match_work_tree_candidates(
        self,
        work_title: str,
        *,
        composer_name: str | None = None,
        composer_mbid: str | None = None,
        part_titles: list[str] | None = None,
        limit: int = 8,
        bypass_cache: bool = False,
    ) -> list[dict[str, Any]]:
        """Duplicate-safe matcher: search composer works on MB and score candidates against local work + parts."""
        hits = self.search_works(
            work_title,
            composer_name=composer_name,
            composer_mbid=composer_mbid,
            limit=limit,
            bypass_cache=bypass_cache,
        )
        ranked: list[dict[str, Any]] = []
        for h in hits:
            sim = _token_similarity(work_title, h.get("title", ""))
            # Boost exact or strong containment
            nw = _norm_compare(work_title)
            nh = _norm_compare(h.get("title", ""))
            if nw and nh and (nw == nh or nw in nh or nh in nw):
                sim = max(sim, 0.85)
            h_copy = dict(h)
            h_copy["match_score"] = round(sim * 100, 1)
            ranked.append(h_copy)
        ranked.sort(key=lambda x: (-x["match_score"], -(x.get("score") or 0)))

        # Fetch full child parts for the top 2 promising matches so user can map parts immediately
        for item in ranked[:2]:
            if item["match_score"] >= 45.0 and item.get("mbid"):
                try:
                    tree = self.get_work_tree(item["mbid"], max_depth=1, bypass_cache=bypass_cache)
                    item["parts"] = tree.get("parts", [])
                    item["composers"] = tree.get("composers") or item.get("composers") or []
                    if part_titles and item["parts"]:
                        # Suggest part-level matches
                        item["suggested_part_matches"] = self.align_local_parts_to_mb_parts(
                            part_titles, item["parts"]
                        )
                except MBAPIError:
                    item["parts"] = []
        return ranked

    @staticmethod
    def align_local_parts_to_mb_parts(
        local_parts: list[str],
        mb_parts: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """Match local movement titles against an existing MB parent work's ordered `parts`."""
        matches: list[dict[str, Any]] = []
        for idx, lp in enumerate(local_parts):
            best = None
            best_score = 0.0
            for m_idx, mp in enumerate(mb_parts):
                sim = _token_similarity(lp, mp.get("title", ""))
                # Mild positional bonus if counts match
                if len(local_parts) == len(mb_parts) and idx == m_idx:
                    sim = min(1.0, sim + 0.15)
                if sim > best_score:
                    best_score = sim
                    best = mp
            matches.append({
                "local_index": idx,
                "local_title": lp,
                "matched_mbid": best["mbid"] if (best and best_score >= 0.30) else None,
                "matched_title": best["title"] if (best and best_score >= 0.30) else None,
                "confidence": round(best_score, 3),
            })
        return matches

    # ------------------------------------------------------------------
    # Recording Sharing Safety Check (for Capitalization Sync)
    # ------------------------------------------------------------------

    def check_recording_safety(
        self,
        recording_mbid: str,
        *,
        current_release_mbid: str | None = None,
        bypass_cache: bool = False,
    ) -> dict[str, Any]:
        """Inspect how many releases share `recording_mbid`.

        Safe to sync track capitalization changes onto the Recording entity ONLY when
        the recording is exclusive to `current_release_mbid` (or appears on <= 1 release).
        """
        gid = extract_mbid(recording_mbid)
        if not gid:
            raise ValueError(f"Invalid Recording MBID: {recording_mbid!r}")
        raw = self.get_json(f"recording/{gid}", {"inc": "releases"}, bypass_cache=bypass_cache)
        releases = raw.get("releases") or []
        cur = extract_mbid(current_release_mbid) if current_release_mbid else None
        other_releases = [
            {"mbid": r.get("id"), "title": r.get("title", ""), "date": r.get("date", "")}
            for r in releases
            if r.get("id") and r.get("id").lower() != (cur or "")
        ]
        safe_to_sync = len(other_releases) == 0
        return {
            "recording_mbid": gid,
            "recording_title": raw.get("title", ""),
            "total_releases": len(releases),
            "other_release_count": len(other_releases),
            "other_releases_sample": other_releases[:5],
            "safe_to_sync_recording_title": safe_to_sync,
            "recommendation": (
                "Safe to update Recording title alongside Track title (exclusive to this release)."
                if safe_to_sync
                else f"Shared across {len(other_releases)} other release(s) — update Track title only unless fixing an objective typo."
            ),
        }

    # ------------------------------------------------------------------
    # Official WS/2 OAuth2 Write API (ISRCs & Barcodes)
    # ------------------------------------------------------------------

    @staticmethod
    def build_oauth_authorize_url(
        client_id: str,
        redirect_uri: str = "urn:ietf:wg:oauth:2.0:oob",
        scopes: tuple[str, ...] = ("submit_isrc", "submit_barcode", "tag", "collection"),
        state: str = "mb_workbench",
    ) -> str:
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(scopes),
            "state": state,
        }
        return f"{MB_OAUTH_AUTH_URL}?{urllib.parse.urlencode(params)}"

    def exchange_oauth_code(
        self,
        *,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str = "urn:ietf:wg:oauth:2.0:oob",
    ) -> dict[str, Any]:
        resp = self.session.post(
            MB_OAUTH_TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code.strip(),
                "client_id": client_id.strip(),
                "client_secret": client_secret.strip(),
                "redirect_uri": redirect_uri,
            },
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout_sec,
        )
        if resp.status_code != 200:
            raise MBAPIError(f"OAuth token exchange failed ({resp.status_code}): {resp.text[:300]}", resp.status_code)
        tok = resp.json()
        tok["obtained_at"] = int(time.time())
        tok["client_id"] = client_id.strip()
        tok["client_secret"] = client_secret.strip()
        self.save_oauth_tokens(tok)
        return tok

    def save_oauth_tokens(self, tokens: dict[str, Any]) -> None:
        if not self.token_file:
            return
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        self.token_file.write_text(json.dumps(tokens, indent=2), encoding="utf-8")
        try:
            os.chmod(self.token_file, 0o600)
        except OSError:
            pass

    def load_oauth_tokens(self) -> dict[str, Any] | None:
        if not self.token_file or not self.token_file.exists():
            return None
        try:
            return json.loads(self.token_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def get_valid_access_token(self) -> str:
        tok = self.load_oauth_tokens()
        if not tok or not tok.get("access_token"):
            raise MBAPIError("No MusicBrainz OAuth2 token configured. Run OAuth setup first.")
        expires_in = int(tok.get("expires_in") or 3600)
        obtained_at = int(tok.get("obtained_at") or 0)
        if time.time() < obtained_at + expires_in - 60:
            return str(tok["access_token"])

        refresh = tok.get("refresh_token")
        cid = tok.get("client_id") or os.environ.get("MB_OAUTH_CLIENT_ID")
        csec = tok.get("client_secret") or os.environ.get("MB_OAUTH_CLIENT_SECRET")
        if not (refresh and cid and csec):
            raise MBAPIError("MusicBrainz OAuth2 token expired and cannot be refreshed automatically.")

        resp = self.session.post(
            MB_OAUTH_TOKEN_URL,
            data={
                "grant_type": "refresh_token",
                "refresh_token": refresh,
                "client_id": cid,
                "client_secret": csec,
            },
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout_sec,
        )
        if resp.status_code != 200:
            raise MBAPIError(f"OAuth token refresh failed ({resp.status_code}): {resp.text[:300]}", resp.status_code)
        new_tok = resp.json()
        new_tok["obtained_at"] = int(time.time())
        new_tok["refresh_token"] = new_tok.get("refresh_token") or refresh
        new_tok["client_id"] = cid
        new_tok["client_secret"] = csec
        self.save_oauth_tokens(new_tok)
        return str(new_tok["access_token"])

    @staticmethod
    def build_isrc_submission_xml(recording_to_isrcs: dict[str, list[str]]) -> str:
        """Build MusicBrainz Metadata XML 2.0 payload for `POST /ws/2/recording`."""
        ns = "http://musicbrainz.org/ns/mmd-2.0#"
        ET.register_namespace("", ns)
        root = ET.Element(f"{{{ns}}}metadata")
        rec_list = ET.SubElement(root, f"{{{ns}}}recording-list")
        valid_count = 0
        for rec_mbid, isrcs in recording_to_isrcs.items():
            gid = extract_mbid(rec_mbid)
            if not gid:
                raise ValueError(f"Invalid recording MBID: {rec_mbid!r}")
            cleaned = [norm for raw in isrcs if (norm := normalize_isrc(raw))]
            if not cleaned:
                continue
            rec_el = ET.SubElement(rec_list, f"{{{ns}}}recording", id=gid)
            isrc_list = ET.SubElement(rec_el, f"{{{ns}}}isrc-list", count=str(len(cleaned)))
            for code in cleaned:
                ET.SubElement(isrc_list, f"{{{ns}}}isrc", id=code)
            valid_count += 1
        if valid_count == 0:
            raise ValueError("No valid (recording_mbid, ISRC) pairs to submit.")
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")

    @staticmethod
    def build_barcode_submission_xml(release_to_barcode: dict[str, str]) -> str:
        """Build MusicBrainz Metadata XML 2.0 payload for `POST /ws/2/release`."""
        ns = "http://musicbrainz.org/ns/mmd-2.0#"
        ET.register_namespace("", ns)
        root = ET.Element(f"{{{ns}}}metadata")
        rel_list = ET.SubElement(root, f"{{{ns}}}release-list")
        valid_count = 0
        for rel_mbid, barcode in release_to_barcode.items():
            gid = extract_mbid(rel_mbid)
            if not gid:
                raise ValueError(f"Invalid release MBID: {rel_mbid!r}")
            norm_bc = normalize_barcode(barcode)
            if not norm_bc:
                raise ValueError(f"Invalid barcode (expected 8/12/13/14 digits): {barcode!r}")
            rel_el = ET.SubElement(rel_list, f"{{{ns}}}release", id=gid)
            bc_el = ET.SubElement(rel_el, f"{{{ns}}}barcode")
            bc_el.text = norm_bc
            valid_count += 1
        if valid_count == 0:
            raise ValueError("No valid (release_mbid, barcode) pairs to submit.")
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="unicode")

    def submit_isrcs(
        self,
        recording_to_isrcs: dict[str, list[str]],
        *,
        execute: bool = False,
        client_param: str = MB_CLIENT_ID_PARAM,
    ) -> dict[str, Any]:
        xml_body = self.build_isrc_submission_xml(recording_to_isrcs)
        url = f"{MB_WS2_BASE}/recording?{urllib.parse.urlencode({'client': client_param})}"
        if not execute:
            return {"dry_run": True, "url": url, "xml": xml_body}
        token = self.get_valid_access_token()
        self._wait_rate_limit()
        resp = self.session.post(
            url,
            data=xml_body.encode("utf-8"),
            headers={
                "User-Agent": self.user_agent,
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/xml; charset=UTF-8",
            },
            timeout=self.timeout_sec,
        )
        if resp.status_code not in (200, 201):
            raise MBAPIError(f"ISRC submission failed (HTTP {resp.status_code}): {resp.text[:400]}", resp.status_code)
        return {"dry_run": False, "status_code": resp.status_code, "url": url, "response": resp.text}

    def submit_barcodes(
        self,
        release_to_barcode: dict[str, str],
        *,
        execute: bool = False,
        client_param: str = MB_CLIENT_ID_PARAM,
    ) -> dict[str, Any]:
        xml_body = self.build_barcode_submission_xml(release_to_barcode)
        url = f"{MB_WS2_BASE}/release?{urllib.parse.urlencode({'client': client_param})}"
        if not execute:
            return {"dry_run": True, "url": url, "xml": xml_body}
        token = self.get_valid_access_token()
        self._wait_rate_limit()
        resp = self.session.post(
            url,
            data=xml_body.encode("utf-8"),
            headers={
                "User-Agent": self.user_agent,
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/xml; charset=UTF-8",
            },
            timeout=self.timeout_sec,
        )
        if resp.status_code not in (200, 201):
            raise MBAPIError(f"Barcode submission failed (HTTP {resp.status_code}): {resp.text[:400]}", resp.status_code)
        return {"dry_run": False, "status_code": resp.status_code, "url": url, "response": resp.text}
