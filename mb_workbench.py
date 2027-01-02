#!/usr/bin/env python3
"""MusicBrainz Workbench (Alpha): CLI, local Web UI, and userscript bridge.

Read-only toward local audio files and `music_catalog.db`. The companion userscript
never clicks "Enter Edit" automatically; it stages edits in your browser for review.

Usage:
  .venv/bin/python mb_workbench.py serve --bind 127.0.0.1 --port 8781
  .venv/bin/python mb_workbench.py resolve-label "Deutsche Grammophon" --remember
  .venv/bin/python mb_workbench.py inspect work <work-mbid>
  .venv/bin/python mb_workbench.py format-titles /path/to/album --mode classical_csg
  .venv/bin/python mb_workbench.py seed-release 3 --out seed.html
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from mb_client import MBAPIError, MBClient, extract_mbid
from mb_local import (
    extract_work_part_drafts,
    list_catalog_albums,
    load_album_from_catalog,
    load_album_from_folder,
)
from mb_seeding import (
    MB_MEDIUM_FORMATS,
    MB_PRIMARY_TYPES,
    MB_RELEASE_STATUSES,
    MB_WORK_TYPES,
    build_discid_attach_url,
    build_release_add_fields,
    build_work_create_url,
    render_release_add_html,
    validate_release_draft_preflight,
)
from mb_style import format_title, format_tracklist
from mb_workbench_store import DEFAULT_WORKBENCH_DB, WorkbenchStore

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "mb_workbench_static"
DEFAULT_CATALOG_DB = BASE_DIR / "music_catalog.db"
DEFAULT_CACHE_DB = BASE_DIR / "reconcile_cache.db"
DEFAULT_TOKEN_FILE = BASE_DIR / ".mb_oauth_tokens.json"


def _enrich_draft_from_cache(draft: dict[str, Any], store: WorkbenchStore) -> dict[str, Any]:
    """Attach any previously verified Label / Artist / Place MBIDs from `entity_cache`."""
    out = dict(draft)
    for lb in out.get("labels") or []:
        if not extract_mbid(lb.get("mbid")) and lb.get("name"):
            hit = store.lookup_cached_entity("label", lb["name"])
            if hit:
                lb["mbid"] = hit["mbid"]
                lb["name"] = hit["name"]
                lb["label_code"] = (hit.get("meta") or {}).get("label_code")
                lb["cached_match"] = True
    for ac in out.get("artist_credits") or []:
        if not extract_mbid(ac.get("mbid")) and ac.get("name"):
            hit = store.lookup_cached_entity("artist", ac["name"])
            if hit:
                ac["mbid"] = hit["mbid"]
                ac["cached_match"] = True
    for wt in out.get("work_trees") or []:
        if not extract_mbid(wt.get("composer_mbid")) and wt.get("composer_name"):
            hit = store.lookup_cached_entity("artist", wt["composer_name"])
            if hit:
                wt["composer_mbid"] = hit["mbid"]
        if not extract_mbid(wt.get("conductor_mbid")) and wt.get("conductor_name"):
            hit = store.lookup_cached_entity("artist", wt["conductor_name"])
            if hit:
                wt["conductor_mbid"] = hit["mbid"]
        if not extract_mbid(wt.get("orchestra_mbid")) and wt.get("orchestra_name"):
            hit = store.lookup_cached_entity("artist", wt["orchestra_name"])
            if hit:
                wt["orchestra_mbid"] = hit["mbid"]
        if not extract_mbid(wt.get("place_mbid")) and wt.get("place_name"):
            hit = store.lookup_cached_entity("place", wt["place_name"])
            if hit:
                wt["place_mbid"] = hit["mbid"]
    return out


def mb_release_to_draft(rel: dict[str, Any]) -> dict[str, Any]:
    """Convert a parsed `/ws/2/release` dict into an editable Workbench draft (with work_trees)."""
    media = []
    for med in rel.get("media") or []:
        tracks = []
        for tr in med.get("tracks") or []:
            tracks.append({
                "disc": med.get("position", 1),
                "position": tr.get("position"),
                "number": str(tr.get("number") or tr.get("position") or ""),
                "title": tr.get("title", ""),
                "length_ms": tr.get("length_ms"),
                "artist_credit": tr.get("artist_credit", ""),
                "recording_mbid": tr.get("recording_mbid"),
                "recording_title": tr.get("recording_title", ""),
                "isrcs": tr.get("isrcs") or [],
                "existing_works": tr.get("works") or [],
                "existing_artist_rels": tr.get("artist_rels") or [],
                "existing_place_rels": tr.get("place_rels") or [],
                "work": "",
                "section": "",
                "part": "",
                "composers": [],
                "conductors": [
                    a["name"] for a in (tr.get("artist_rels") or []) if a.get("role") == "conductor"
                ],
                "artists": [],
                "recording_date": next(
                    (w.get("begin") or "" for w in (tr.get("works") or []) if w.get("begin")), ""
                ),
                "recording_location": next(
                    (p.get("name") or "" for p in (tr.get("place_rels") or []) if p.get("name")), ""
                ),
                "live": any("live" in (w.get("attributes") or []) for w in (tr.get("works") or [])),
            })
        media.append({
            "position": med.get("position", 1),
            "title": med.get("title") or "",
            "format": med.get("format") or "CD",
            "discids": med.get("discids") or [],
            "tracks": tracks,
        })

    draft: dict[str, Any] = {
        "source": "musicbrainz",
        "source_ref": f"mb:release:{rel['mbid']}",
        "dir_path": "",
        "mb_release_id": rel["mbid"],
        "release_group_mbid": rel.get("release_group_mbid") or "",
        "title": rel.get("title", ""),
        "disambiguation": rel.get("disambiguation", ""),
        "status": rel.get("status") or "Official",
        "primary_type": rel.get("primary_type") or "Album",
        "date": rel.get("date") or "",
        "country": rel.get("country") or "",
        "barcode": rel.get("barcode") or "",
        "no_barcode": rel.get("barcode") == "",
        "language": rel.get("language") or "eng",
        "script": rel.get("script") or "Latn",
        "artist_credits": rel.get("artist_credits") or [],
        "labels": rel.get("labels") or [],
        "discids": [d for m in media for d in (m.get("discids") or [])],
        "media": media,
        "urls": rel.get("urls") or [],
        "composers": [],
        "conductors": [],
        "performers": [],
        "edit_note": f"Edited with Music Tags Enrichment MB Workbench (release {rel['mbid']})",
    }
    draft["work_trees"] = extract_work_part_drafts(draft)
    # Pre-bind any already-linked MusicBrainz Work MBIDs from the recordings
    work_by_rec = {}
    for med in media:
        for tr in med["tracks"]:
            if tr.get("recording_mbid") and tr.get("existing_works"):
                work_by_rec[tr["recording_mbid"]] = tr["existing_works"][0]
    for wt in draft["work_trees"]:
        for part in wt.get("parts") or []:
            ew = work_by_rec.get(part.get("recording_mbid"))
            if ew:
                part["mbid"] = ew.get("mbid")
        if not wt.get("parts"):
            ew = work_by_rec.get(wt.get("standalone_recording_mbid"))
            if ew:
                wt["mbid"] = ew.get("mbid")
    return draft


class WorkbenchApp:
    """Shared backend application state for the HTTP server."""

    def __init__(
        self,
        *,
        catalog_db: Path = DEFAULT_CATALOG_DB,
        cache_db: Path = DEFAULT_CACHE_DB,
        workbench_db: Path = DEFAULT_WORKBENCH_DB,
        token_file: Path = DEFAULT_TOKEN_FILE,
        client: MBClient | None = None,
        store: WorkbenchStore | None = None,
    ) -> None:
        self.catalog_db = Path(catalog_db)
        self.cache_db = Path(cache_db)
        self.workbench_db = Path(workbench_db)
        self.token_file = Path(token_file)
        self.client = client or MBClient(cache_db=self.cache_db, token_file=self.token_file)
        self.store = store or WorkbenchStore(self.workbench_db)


def is_allowed_origin(origin: str) -> bool:
    """Allow this machine and the MusicBrainz sites that the userscript runs on."""
    if origin in ("https://musicbrainz.org", "https://beta.musicbrainz.org"):
        return True
    try:
        parsed = urllib.parse.urlsplit(origin)
    except ValueError:
        return False
    return parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")


def make_handler(app: WorkbenchApp) -> type[BaseHTTPRequestHandler]:
    class WorkbenchHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            sys.stderr.write(f"[mb_workbench] {self.address_string()} - {format % args}\n")

        def _send_cors_headers(self) -> None:
            origin = self.headers.get("Origin") or "*"
            # Allow localhost & MusicBrainz web origins for the Tampermonkey userscript bridge
            allowed = origin == "*" or is_allowed_origin(origin)
            self.send_header("Access-Control-Allow-Origin", origin if allowed else "http://127.0.0.1")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _send_json(self, data: Any, status: int = 200) -> None:
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_bytes(self, body: bytes, content_type: str, status: int = 200) -> None:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed = json.loads(raw.decode("utf-8") or "{}")
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSON body: {exc}") from exc
            if not isinstance(parsed, dict):
                raise ValueError("JSON body must be an object.")
            return parsed

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(HTTPStatus.NO_CONTENT)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            try:
                if path in ("/", "/index.html"):
                    html_file = STATIC_DIR / "index.html"
                    if not html_file.exists():
                        self._send_json({"error": "UI index.html not found"}, 404)
                        return
                    self._send_bytes(html_file.read_bytes(), "text/html; charset=utf-8")
                    return

                if path == "/mb_workbench.user.js":
                    us_file = STATIC_DIR / "mb_workbench.user.js"
                    if not us_file.exists():
                        self._send_json({"error": "Userscript not found"}, 404)
                        return
                    # Inject actual listening host/port dynamically so LAN & non-default ports just work
                    host_hdr = self.headers.get("Host") or "127.0.0.1:8781"
                    host_only = host_hdr.split(":", 1)[0]
                    content = (
                        us_file.read_text(encoding="utf-8")
                        .replace("__WORKBENCH_BASE_URL__", f"http://{host_hdr}")
                        .replace("__WORKBENCH_HOST__", host_only)
                    )
                    self._send_bytes(content.encode("utf-8"), "text/javascript; charset=utf-8")
                    return

                if path == "/api/status":
                    tok = app.client.load_oauth_tokens()
                    self._send_json({
                        "ok": True,
                        "catalog_db": str(app.catalog_db),
                        "catalog_db_exists": app.catalog_db.exists(),
                        "cache_db": str(app.cache_db),
                        "workbench_db": str(app.workbench_db),
                        "oauth_configured": bool(tok and tok.get("access_token")),
                        "cached_labels": len(app.store.list_cached_entities("label")),
                        "cached_artists": len(app.store.list_cached_entities("artist")),
                        "active_jobs": len(app.store.list_bridge_jobs(active_only=True)),
                        "constants": {
                            "statuses": list(MB_RELEASE_STATUSES),
                            "primary_types": list(MB_PRIMARY_TYPES),
                            "medium_formats": list(MB_MEDIUM_FORMATS),
                            "work_types": list(MB_WORK_TYPES),
                        },
                    })
                    return

                if path == "/api/catalog/albums":
                    q = (qs.get("q") or [""])[0]
                    classical = (qs.get("classical") or ["0"])[0] in ("1", "true", "yes")
                    limit = int((qs.get("limit") or ["150"])[0])
                    albums = list_catalog_albums(app.catalog_db, search=q, classical_only=classical, limit=limit)
                    self._send_json({"albums": albums})
                    return

                if path.startswith("/api/catalog/album/"):
                    aid = int(path.rsplit("/", 1)[-1])
                    draft = load_album_from_catalog(app.catalog_db, aid)
                    draft = _enrich_draft_from_cache(draft, app.store)
                    self._send_json({"draft": draft})
                    return

                if path == "/api/mb/search":
                    etype = (qs.get("type") or ["release"])[0].lower()
                    q = (qs.get("q") or [""])[0]
                    limit = int((qs.get("limit") or ["12"])[0])
                    live = (qs.get("live") or ["0"])[0] in ("1", "true")
                    if etype == "label":
                        items = app.client.search_labels(q, limit=limit, bypass_cache=live)
                    elif etype == "artist":
                        items = app.client.search_artists(q, limit=limit, bypass_cache=live)
                    elif etype == "place":
                        items = app.client.search_places(q, limit=limit, bypass_cache=live)
                    elif etype == "work":
                        composer = (qs.get("composer") or [""])[0] or None
                        composer_mbid = (qs.get("composer_mbid") or [""])[0] or None
                        wtype = (qs.get("work_type") or [""])[0] or None
                        items = app.client.search_works(
                            q,
                            composer_name=composer,
                            composer_mbid=composer_mbid,
                            work_type=wtype,
                            limit=limit,
                            bypass_cache=live,
                        )
                    elif etype == "release":
                        items = app.client.search_releases(q, limit=limit, bypass_cache=live)
                    else:
                        self._send_json({"error": f"Unknown search entity type: {etype}"}, 400)
                        return
                    self._send_json({"type": etype, "query": q, "items": items})
                    return

                if path.startswith("/api/mb/release/"):
                    mbid = path.rsplit("/", 1)[-1]
                    live = (qs.get("live") or ["0"])[0] in ("1", "true")
                    rel = app.client.get_release_full(mbid, bypass_cache=live)
                    draft = _enrich_draft_from_cache(mb_release_to_draft(rel), app.store)
                    self._send_json({"release": rel, "draft": draft})
                    return

                if path.startswith("/api/mb/work/"):
                    mbid = path.rsplit("/", 1)[-1]
                    depth = min(3, max(1, int((qs.get("depth") or ["2"])[0])))
                    live = (qs.get("live") or ["0"])[0] in ("1", "true")
                    tree = app.client.get_work_tree(mbid, max_depth=depth, bypass_cache=live)
                    self._send_json({"work": tree})
                    return

                if path.startswith("/api/entities/"):
                    kind = path.rsplit("/", 1)[-1]
                    self._send_json({"kind": kind, "items": app.store.list_cached_entities(kind)})
                    return

                if path == "/api/drafts":
                    self._send_json({"drafts": app.store.list_drafts()})
                    return

                if path.startswith("/api/drafts/"):
                    did = path.rsplit("/", 1)[-1]
                    draft = app.store.get_draft(did)
                    if not draft:
                        self._send_json({"error": f"Draft not found: {did}"}, 404)
                        return
                    self._send_json({"draft": draft})
                    return

                if path.startswith("/api/seed/release/") and path.endswith("/launch"):
                    parts = path.strip("/").split("/")
                    did = parts[3] if len(parts) >= 5 else ""
                    draft = app.store.get_draft(did)
                    if not draft:
                        self._send_json({"error": f"Draft not found: {did}"}, 404)
                        return
                    auto = (qs.get("auto") or ["1"])[0] in ("1", "true")
                    html_doc = render_release_add_html(draft, auto_submit=auto)
                    self._send_bytes(html_doc.encode("utf-8"), "text/html; charset=utf-8")
                    return

                if path == "/api/bridge/jobs":
                    active = (qs.get("active") or ["0"])[0] in ("1", "true")
                    self._send_json({"jobs": app.store.list_bridge_jobs(active_only=active)})
                    return

                if path.startswith("/api/bridge/jobs/"):
                    jid = path.rsplit("/", 1)[-1]
                    job = app.store.get_bridge_job(jid)
                    if not job:
                        self._send_json({"error": f"Bridge job not found: {jid}"}, 404)
                        return
                    self._send_json({"job": job})
                    return

                if path == "/api/bridge/captures":
                    self._send_json({"captures": app.store.list_captures()})
                    return

                if path == "/api/oauth/status":
                    tok = app.client.load_oauth_tokens()
                    self._send_json({
                        "configured": bool(tok and tok.get("access_token")),
                        "client_id": (tok or {}).get("client_id") or os.environ.get("MB_OAUTH_CLIENT_ID") or "",
                        "token_file": str(app.token_file),
                    })
                    return

                self._send_json({"error": f"Not found: {path}"}, 404)
            except MBAPIError as exc:
                self._send_json({"error": str(exc), "status_code": exc.status_code}, 502)
            except (ValueError, KeyError, FileNotFoundError) as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"Internal error: {exc}"}, 500)

        def do_POST(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            try:
                body = self._read_json_body()

                if path == "/api/local/folder":
                    folder = body.get("path") or ""
                    draft = load_album_from_folder(folder)
                    draft = _enrich_draft_from_cache(draft, app.store)
                    self._send_json({"draft": draft})
                    return

                if path == "/api/style/format":
                    titles = body.get("titles") or []
                    mode = body.get("mode") or "classical_csg"
                    results = [r.to_dict() for r in format_tracklist([str(t) for t in titles], mode=mode)]
                    self._send_json({"mode": mode, "results": results})
                    return

                if path == "/api/entities/remember":
                    saved = app.store.remember_entity(
                        kind=str(body.get("kind") or "label"),
                        name=str(body.get("name") or ""),
                        mbid=str(body.get("mbid") or ""),
                        alias=body.get("alias"),
                        meta=body.get("meta") or {},
                    )
                    self._send_json({"saved": saved})
                    return

                if path == "/api/mb/match-works":
                    matches = app.client.match_work_tree_candidates(
                        str(body.get("work_title") or ""),
                        composer_name=body.get("composer_name"),
                        composer_mbid=body.get("composer_mbid"),
                        part_titles=body.get("part_titles"),
                        limit=int(body.get("limit") or 8),
                        bypass_cache=bool(body.get("live")),
                    )
                    self._send_json({"matches": matches})
                    return

                if path == "/api/mb/recording-safety":
                    rec_mbids = body.get("recording_mbids") or []
                    rel_mbid = body.get("release_mbid")
                    live = bool(body.get("live"))
                    out = {}
                    for rmid in rec_mbids:
                        gid = extract_mbid(rmid)
                        if not gid:
                            continue
                        out[gid] = app.client.check_recording_safety(
                            gid, current_release_mbid=rel_mbid, bypass_cache=live
                        )
                    self._send_json({"results": out})
                    return

                if path == "/api/drafts":
                    draft = body.get("draft") if "draft" in body else body
                    saved = app.store.save_draft(draft, draft_id=body.get("draft_id"))
                    self._send_json({"draft": saved})
                    return

                if path == "/api/seed/release":
                    draft = body.get("draft") if "draft" in body else body
                    saved = app.store.save_draft(draft, draft_id=draft.get("draft_id"))
                    warnings = validate_release_draft_preflight(saved)
                    fields = build_release_add_fields(saved)
                    self._send_json({
                        "draft_id": saved["draft_id"],
                        "warnings": warnings,
                        "field_count": len(fields),
                        "fields": fields,
                        "launch_url": f"/api/seed/release/{saved['draft_id']}/launch?auto=1",
                        "preview_url": f"/api/seed/release/{saved['draft_id']}/launch?auto=0",
                    })
                    return

                if path == "/api/seed/work-url":
                    url = build_work_create_url(body)
                    self._send_json({"url": url})
                    return

                if path == "/api/seed/discid-url":
                    url = build_discid_attach_url(
                        str(body.get("discid") or ""),
                        tracks=body.get("tracks"),
                        toc=body.get("toc"),
                    )
                    self._send_json({"url": url})
                    return

                # ---------- Bridge Job Enqueue & Capture ----------
                if path == "/api/bridge/jobs/release-edit":
                    rel_mbid = extract_mbid(body.get("release_mbid"))
                    if not rel_mbid:
                        raise ValueError("release_mbid is required for a release_edit job.")
                    job = app.store.create_bridge_job(
                        job_type="release_edit",
                        title=f"Release Edit — {body.get('title') or rel_mbid}",
                        draft_id=body.get("draft_id"),
                        target_mbid=rel_mbid,
                        payload={
                            "release_mbid": rel_mbid,
                            "title": body.get("title"),
                            "date": body.get("date"),
                            "country": body.get("country"),
                            "barcode": body.get("barcode"),
                            "no_barcode": bool(body.get("no_barcode")),
                            "labels": body.get("labels") or [],
                            "track_edits": body.get("track_edits") or [],
                            "edit_note": body.get("edit_note") or "",
                        },
                    )
                    self._send_json({
                        "job": job,
                        "open_url": f"https://musicbrainz.org/release/{rel_mbid}/edit",
                    })
                    return

                if path == "/api/bridge/jobs/work-part-queue":
                    wt = body.get("work_tree")
                    if not isinstance(wt, dict):
                        raise ValueError("work_tree object is required.")
                    job = app.store.enqueue_work_part_tree(
                        wt,
                        draft_id=body.get("draft_id"),
                        release_mbid=body.get("release_mbid"),
                        edit_note=str(body.get("edit_note") or ""),
                    )
                    first_pending = next(
                        (s for s in (job["payload"].get("steps") or []) if s.get("status") == "pending"),
                        None,
                    )
                    self._send_json({
                        "job": job,
                        "open_url": (first_pending or {}).get("seed_url"),
                    })
                    return

                if path == "/api/bridge/jobs/work-parts-link":
                    parent_mbid = extract_mbid(body.get("parent_mbid"))
                    if not parent_mbid:
                        raise ValueError("parent_mbid is required to link & order parts.")
                    parts = body.get("parts") or []
                    if not parts:
                        raise ValueError("At least one part with an MBID is required.")
                    job = app.store.create_bridge_job(
                        job_type="work_parts_link",
                        title=f"Link & Order Parts — {body.get('parent_title') or parent_mbid}",
                        draft_id=body.get("draft_id"),
                        target_mbid=parent_mbid,
                        payload={
                            "parent_mbid": parent_mbid,
                            "parent_title": body.get("parent_title") or "",
                            "parts": parts,
                            "edit_note": body.get("edit_note") or "",
                        },
                    )
                    self._send_json({
                        "job": job,
                        "open_url": f"https://musicbrainz.org/work/{parent_mbid}/edit",
                    })
                    return

                if path == "/api/bridge/jobs/release-relationships":
                    rel_mbid = extract_mbid(body.get("release_mbid"))
                    if not rel_mbid:
                        raise ValueError("release_mbid is required for release_relationships job.")
                    items = body.get("items") or []
                    if not items:
                        raise ValueError("At least one relationship item is required.")
                    job = app.store.create_bridge_job(
                        job_type="release_relationships",
                        title=f"Release Relationships — {body.get('release_title') or rel_mbid}",
                        draft_id=body.get("draft_id"),
                        target_mbid=rel_mbid,
                        payload={
                            "release_mbid": rel_mbid,
                            "release_title": body.get("release_title") or "",
                            "items": items,
                            "edit_note": body.get("edit_note") or "",
                        },
                    )
                    self._send_json({
                        "job": job,
                        "open_url": f"https://musicbrainz.org/release/{rel_mbid}/edit-relationships",
                    })
                    return

                if path == "/api/bridge/jobs/label-create":
                    lname = str(body.get("label_name") or "").strip()
                    if not lname:
                        raise ValueError("label_name is required.")
                    job = app.store.enqueue_label_create(
                        lname,
                        draft_id=body.get("draft_id"),
                        label_index=int(body.get("label_index") or 0),
                        disambiguation=str(body.get("disambiguation") or ""),
                        label_code=str(body.get("label_code") or ""),
                        edit_note=str(body.get("edit_note") or ""),
                    )
                    self._send_json({"job": job, "open_url": job["payload"]["seed_url"]})
                    return

                if path.startswith("/api/bridge/jobs/") and path.endswith("/status"):
                    parts = path.strip("/").split("/")
                    jid = parts[3] if len(parts) >= 5 else ""
                    new_st = str(body.get("status") or "").strip()
                    if new_st not in ("pending", "in_progress", "completed", "cancelled"):
                        raise ValueError(f"Invalid job status: {new_st!r}")
                    job = app.store.update_bridge_job(jid, status=new_st)
                    if not job:
                        self._send_json({"error": f"Job not found: {jid}"}, 404)
                        return
                    self._send_json({"job": job})
                    return

                if path == "/api/bridge/capture":
                    res = app.store.record_capture(
                        entity_type=str(body.get("entity_type") or ""),
                        mbid=str(body.get("mbid") or ""),
                        title=str(body.get("title") or ""),
                        job_id=body.get("job_id"),
                        step_id=body.get("step_id"),
                    )
                    self._send_json(res)
                    return

                # ---------- Official WS/2 OAuth2 Writes ----------
                if path == "/api/oauth/authorize-url":
                    cid = str(body.get("client_id") or os.environ.get("MB_OAUTH_CLIENT_ID") or "").strip()
                    if not cid:
                        raise ValueError("client_id is required.")
                    redirect_uri = str(body.get("redirect_uri") or "urn:ietf:wg:oauth:2.0:oob")
                    url = app.client.build_oauth_authorize_url(cid, redirect_uri=redirect_uri)
                    self._send_json({"url": url})
                    return

                if path == "/api/oauth/exchange":
                    tok = app.client.exchange_oauth_code(
                        client_id=str(body.get("client_id") or ""),
                        client_secret=str(body.get("client_secret") or ""),
                        code=str(body.get("code") or ""),
                        redirect_uri=str(body.get("redirect_uri") or "urn:ietf:wg:oauth:2.0:oob"),
                    )
                    self._send_json({"ok": True, "scope": tok.get("scope"), "expires_in": tok.get("expires_in")})
                    return

                if path == "/api/mb/submit-isrcs":
                    res = app.client.submit_isrcs(
                        body.get("recording_to_isrcs") or {},
                        execute=bool(body.get("execute")),
                    )
                    self._send_json(res)
                    return

                if path == "/api/mb/submit-barcodes":
                    res = app.client.submit_barcodes(
                        body.get("release_to_barcode") or {},
                        execute=bool(body.get("execute")),
                    )
                    self._send_json(res)
                    return

                self._send_json({"error": f"Not found: {path}"}, 404)
            except MBAPIError as exc:
                self._send_json({"error": str(exc), "status_code": exc.status_code}, 502)
            except (ValueError, KeyError, FileNotFoundError) as exc:
                self._send_json({"error": str(exc)}, 400)
            except Exception as exc:  # noqa: BLE001
                self._send_json({"error": f"Internal error: {exc}"}, 500)

    return WorkbenchHandler


# ======================================================================
# CLI Entrypoints
# ======================================================================

def _load_target_draft(target: str, catalog_db: Path, store: WorkbenchStore) -> dict[str, Any]:
    if target.isdigit():
        draft = load_album_from_catalog(catalog_db, int(target))
    else:
        draft = load_album_from_folder(target)
    return _enrich_draft_from_cache(draft, store)


def _print_work_tree(tree: dict[str, Any], indent: int = 0) -> None:
    pad = "  " * indent
    wtype = f" [{tree['type']}]" if tree.get("type") else ""
    order = f"#{tree['ordering_key']} " if tree.get("ordering_key") is not None else ""
    attrs = f" ({', '.join(tree['attributes'])})" if tree.get("attributes") else ""
    print(f"{pad}{order}{tree.get('title', '')}{wtype}{attrs}  [{tree.get('mbid')}]")
    if indent == 0 and tree.get("composers"):
        comps = ", ".join(f"{c['name']} ({c['role']})" for c in tree["composers"])
        print(f"{pad}  Composers: {comps}")
    for child in tree.get("parts") or []:
        _print_work_tree(child, indent + 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mb_workbench.py",
        description="MusicBrainz Workbench (Alpha): WS/2 CLI, local Web UI, and userscript bridge.",
    )
    parser.add_argument("--catalog-db", type=Path, default=DEFAULT_CATALOG_DB)
    parser.add_argument("--cache-db", type=Path, default=DEFAULT_CACHE_DB)
    parser.add_argument("--workbench-db", type=Path, default=DEFAULT_WORKBENCH_DB)
    parser.add_argument("--token-file", type=Path, default=DEFAULT_TOKEN_FILE)

    sub = parser.add_subparsers(dest="cmd", required=True)

    p_serve = sub.add_parser("serve", help="Run the local Web UI and Tampermonkey bridge server.")
    p_serve.add_argument("--bind", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8781)

    p_search = sub.add_parser("search", help="Search MusicBrainz via WS/2.")
    p_search.add_argument("entity", choices=("release", "label", "artist", "work", "place"))
    p_search.add_argument("query")
    p_search.add_argument("--composer", default=None)
    p_search.add_argument("--limit", type=int, default=10)
    p_search.add_argument("--live", action="store_true")
    p_search.add_argument("--json", action="store_true")

    p_insp = sub.add_parser("inspect", help="Inspect a MusicBrainz release or Work:Part tree.")
    p_insp.add_argument("entity", choices=("release", "work"))
    p_insp.add_argument("mbid")
    p_insp.add_argument("--depth", type=int, default=2)
    p_insp.add_argument("--live", action="store_true")
    p_insp.add_argument("--json", action="store_true")

    p_lbl = sub.add_parser("resolve-label", help="Resolve exact Label MBIDs (avoid stuck MB label autocomplete).")
    p_lbl.add_argument("query")
    p_lbl.add_argument("--remember", action="store_true", help="Cache the top match in mb_workbench.db.")
    p_lbl.add_argument("--live", action="store_true")

    p_fmt = sub.add_parser("format-titles", help="Preview & lint track capitalization for a folder or album ID.")
    p_fmt.add_argument("target", help="Local album folder path or numeric album ID from music_catalog.db")
    p_fmt.add_argument(
        "--mode",
        choices=("classical_csg", "english_title", "sentence", "german", "preserve"),
        default="classical_csg",
    )

    p_seed = sub.add_parser("seed-release", help="Generate pre-filled POST /release/add seed HTML or JSON.")
    p_seed.add_argument("target", help="Local album folder path or numeric album ID from music_catalog.db")
    p_seed.add_argument("--mode", choices=("classical_csg", "english_title", "sentence", "german", "preserve"), default="classical_csg")
    p_seed.add_argument("--label-mbid", default=None, help="Bind exact Label MBID to avoid stuck label confirmation.")
    p_seed.add_argument("--out", type=Path, default=None, help="Write self-submitting HTML file.")
    p_seed.add_argument("--json", action="store_true")

    p_works = sub.add_parser("plan-works", help="Extract classical Work:Part tree plan from a folder or album ID.")
    p_works.add_argument("target", help="Local album folder path or numeric album ID from music_catalog.db")
    p_works.add_argument("--match-mb", action="store_true", help="Search MusicBrainz for existing composer works.")
    p_works.add_argument("--out", type=Path, default=None)

    p_isrc = sub.add_parser("submit-isrcs", help="Submit ISRCs via official WS/2 OAuth2 XML API (dry-run by default).")
    p_isrc.add_argument("mapping_json", type=Path, help='JSON file mapping {"<recording_mbid>": ["ISRC1", ...]}')
    p_isrc.add_argument("--execute", action="store_true", help="Actually POST to MusicBrainz (default is dry-run).")

    p_bc = sub.add_parser("submit-barcodes", help="Submit Barcodes via official WS/2 OAuth2 XML API (dry-run by default).")
    p_bc.add_argument("mapping_json", type=Path, help='JSON file mapping {"<release_mbid>": "0028948674050"}')
    p_bc.add_argument("--execute", action="store_true", help="Actually POST to MusicBrainz (default is dry-run).")

    p_oauth = sub.add_parser("oauth-setup", help="Print OAuth2 authorization URL or exchange an authorization code.")
    p_oauth.add_argument("--client-id", required=True)
    p_oauth.add_argument("--client-secret", default=None)
    p_oauth.add_argument("--code", default=None)

    args = parser.parse_args(argv)
    client = MBClient(cache_db=args.cache_db, token_file=args.token_file)
    store = WorkbenchStore(args.workbench_db)

    if args.cmd == "serve":
        app = WorkbenchApp(
            catalog_db=args.catalog_db,
            cache_db=args.cache_db,
            workbench_db=args.workbench_db,
            token_file=args.token_file,
            client=client,
            store=store,
        )
        server = ThreadingHTTPServer((args.bind, args.port), make_handler(app))
        url = f"http://{args.bind}:{args.port}"
        print(f"MB Workbench listening on {url}")
        print(f"Userscript install URL:   {url}/mb_workbench.user.js")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nShutting down MB Workbench.")
        finally:
            server.server_close()
        return 0

    if args.cmd == "search":
        if args.entity == "label":
            items = client.search_labels(args.query, limit=args.limit, bypass_cache=args.live)
        elif args.entity == "artist":
            items = client.search_artists(args.query, limit=args.limit, bypass_cache=args.live)
        elif args.entity == "place":
            items = client.search_places(args.query, limit=args.limit, bypass_cache=args.live)
        elif args.entity == "work":
            items = client.search_works(args.query, composer_name=args.composer, limit=args.limit, bypass_cache=args.live)
        else:
            items = client.search_releases(args.query, limit=args.limit, bypass_cache=args.live)
        if args.json:
            print(json.dumps(items, indent=2, ensure_ascii=False))
        else:
            for idx, it in enumerate(items, 1):
                title = it.get("title") or it.get("name") or ""
                extra = it.get("label_code") or it.get("date") or it.get("type") or ""
                dis = f" — {it['disambiguation']}" if it.get("disambiguation") else ""
                print(f"{idx:2d}. {title} ({extra}){dis}\n    MBID: {it.get('mbid')}  {it.get('url', '')}")
        return 0

    if args.cmd == "inspect":
        if args.entity == "work":
            tree = client.get_work_tree(args.mbid, max_depth=args.depth, bypass_cache=args.live)
            if args.json:
                print(json.dumps(tree, indent=2, ensure_ascii=False))
            else:
                _print_work_tree(tree)
        else:
            rel = client.get_release_full(args.mbid, bypass_cache=args.live)
            if args.json:
                print(json.dumps(rel, indent=2, ensure_ascii=False))
            else:
                print(f"Release: {rel['title']} — {rel['artist_credit']} [{rel['mbid']}]")
                print(f"Date: {rel['date']}  Country: {rel['country']}  Barcode: {rel['barcode']}")
                for lb in rel["labels"]:
                    print(f"Label: {lb['name']} [{lb['mbid']}]  Cat#: {lb['catalog_number']}")
                for med in rel["media"]:
                    print(f"\nDisc {med['position']} ({med['format']}): {med['title']}")
                    for tr in med["tracks"]:
                        wk = f" -> Work: {tr['works'][0]['title']} [{tr['works'][0]['mbid']}]" if tr["works"] else ""
                        print(f"  {tr['number']:>3s}. {tr['title']}  (rec:{tr['recording_mbid']}){wk}")
        return 0

    if args.cmd == "resolve-label":
        cached = store.lookup_cached_entity("label", args.query)
        if cached and not args.live:
            print(f"[CACHED] {cached['name']}  MBID: {cached['mbid']}  meta={cached['meta']}")
        items = client.search_labels(args.query, limit=8, bypass_cache=args.live)
        for idx, lb in enumerate(items, 1):
            print(
                f"{idx:2d}. {lb['name']} | {lb.get('label_code') or '-'} | {lb.get('country') or '-'} "
                f"| {lb.get('type') or '-'} | {lb.get('disambiguation') or ''}\n    MBID: {lb['mbid']}"
            )
        if args.remember and items:
            top = items[0]
            store.remember_entity("label", top["name"], top["mbid"], alias=args.query, meta=top)
            print(f"Saved top match to workbench cache: {top['name']} -> {top['mbid']}")
        return 0

    if args.cmd == "format-titles":
        draft = _load_target_draft(args.target, args.catalog_db, store)
        print(f"Album: {draft['title']}  (mode: {args.mode})\n")
        for med in draft["media"]:
            print(f"--- Disc {med['position']} ---")
            for tr in med["tracks"]:
                res = format_title(tr["title"], mode=args.mode)
                flag = "*" if res.changed else " "
                print(f" {flag} {tr['number']:>2s}. {res.original}")
                if res.changed:
                    print(f"       -> {res.formatted}")
                for iss in res.issues:
                    print(f"       [{iss.severity.upper()} {iss.code}] {iss.message}")
        return 0

    if args.cmd == "seed-release":
        draft = _load_target_draft(args.target, args.catalog_db, store)
        if args.label_mbid:
            gid = extract_mbid(args.label_mbid)
            if not gid:
                print(f"Invalid --label-mbid: {args.label_mbid}", file=sys.stderr)
                return 2
            if not draft["labels"]:
                draft["labels"] = [{"mbid": gid, "name": "", "catalog_number": ""}]
            else:
                draft["labels"][0]["mbid"] = gid
        for med in draft["media"]:
            for tr in med["tracks"]:
                tr["title"] = format_title(tr["title"], mode=args.mode).formatted

        warnings = validate_release_draft_preflight(draft)
        for w in warnings:
            print(f"[{w['severity'].upper()}] {w['field']}: {w['message']}", file=sys.stderr)

        if args.out:
            args.out.write_text(render_release_add_html(draft, auto_submit=False), encoding="utf-8")
            print(f"Wrote seeded release form to {args.out}")
        elif args.json:
            print(json.dumps({"warnings": warnings, "fields": build_release_add_fields(draft)}, indent=2, ensure_ascii=False))
        else:
            for k, v in build_release_add_fields(draft):
                print(f"{k} = {v}")
        return 0

    if args.cmd == "plan-works":
        draft = _load_target_draft(args.target, args.catalog_db, store)
        trees = draft.get("work_trees") or extract_work_part_drafts(draft)
        if args.match_mb:
            for wt in trees:
                part_titles = [p["short_part"] for p in wt.get("parts") or []]
                wt["mb_candidates"] = client.match_work_tree_candidates(
                    wt["title"],
                    composer_name=wt.get("composer_name") or None,
                    composer_mbid=wt.get("composer_mbid") or None,
                    part_titles=part_titles,
                    limit=5,
                )
        if args.out:
            args.out.write_text(json.dumps(trees, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"Wrote Work:Part plan ({len(trees)} works) to {args.out}")
        else:
            print(json.dumps(trees, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "submit-isrcs":
        mapping = json.loads(args.mapping_json.read_text(encoding="utf-8"))
        res = client.submit_isrcs(mapping, execute=args.execute)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "submit-barcodes":
        mapping = json.loads(args.mapping_json.read_text(encoding="utf-8"))
        res = client.submit_barcodes(mapping, execute=args.execute)
        print(json.dumps(res, indent=2, ensure_ascii=False))
        return 0

    if args.cmd == "oauth-setup":
        if args.code:
            if not args.client_secret:
                print("--client-secret is required when passing --code", file=sys.stderr)
                return 2
            tok = client.exchange_oauth_code(
                client_id=args.client_id,
                client_secret=args.client_secret,
                code=args.code,
            )
            print(f"OAuth2 tokens saved to {args.token_file} (scope: {tok.get('scope')})")
        else:
            print("Open this URL in your browser, approve access, then re-run with --code <CODE> --client-secret <SECRET>:\n")
            print(client.build_oauth_authorize_url(args.client_id))
        return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
