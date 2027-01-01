"""Persistent SQLite state for MB Workbench: resolved entity cache, drafts, and bridge jobs.

Manages `mb_workbench.db`:
  - `entity_cache`: Verified Label / Artist / Place / Work MBIDs remembered across sessions
    (solves repeated label confirmation and lookup friction).
  - `drafts`: Saved Release drafts and Work:Part tree drafts.
  - `bridge_jobs`: Human-confirmed edit plans consumed by `mb_workbench.user.js` in the
    user's logged-in MusicBrainz browser, with automatic MBID capture propagation from
    newly created Parent Works and Labels back into child steps & release drafts.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import uuid
from pathlib import Path
from typing import Any

from mb_client import (
    MB_NO_LABEL_MBID,
    MB_UNKNOWN_ARTIST_MBID,
    MB_VARIOUS_ARTISTS_MBID,
    extract_mbid,
)
from mb_seeding import build_label_create_url, build_work_create_url

DEFAULT_WORKBENCH_DB = Path(__file__).resolve().parent / "mb_workbench.db"

# Built-in verified MusicBrainz Special Purpose & canonical entries
BUILTIN_ENTITIES: list[tuple[str, str, str, str, dict[str, Any]]] = [
    (
        "label",
        "[no label]",
        MB_NO_LABEL_MBID,
        "[no label]",
        {"label_code": None, "country": None, "type": "Special Purpose", "disambiguation": "Self-released / no label"},
    ),
    (
        "label",
        "no label",
        MB_NO_LABEL_MBID,
        "[no label]",
        {"label_code": None, "country": None, "type": "Special Purpose", "disambiguation": "Self-released / no label"},
    ),
    (
        "label",
        "deutsche grammophon",
        "5a584032-dcef-41bb-9f8b-19540116fb1c",
        "Deutsche Grammophon",
        {"label_code": "LC-00173", "country": "DE", "type": "Original Production", "disambiguation": ""},
    ),
    (
        "artist",
        "various artists",
        MB_VARIOUS_ARTISTS_MBID,
        "Various Artists",
        {"type": "Other", "disambiguation": "Official special purpose artist for compilations"},
    ),
    (
        "artist",
        "[unknown]",
        MB_UNKNOWN_ARTIST_MBID,
        "[unknown]",
        {"type": "Other", "disambiguation": "Official special purpose unknown artist"},
    ),
]


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _norm_alias(name: str) -> str:
    return " ".join((name or "").strip().lower().split())


class WorkbenchStore:
    def __init__(self, db_path: Path | str = DEFAULT_WORKBENCH_DB) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS entity_cache (
                    kind TEXT NOT NULL,
                    alias_norm TEXT NOT NULL,
                    mbid TEXT NOT NULL,
                    name TEXT NOT NULL,
                    meta_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (kind, alias_norm)
                );

                CREATE TABLE IF NOT EXISTS drafts (
                    draft_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    source_ref TEXT NOT NULL DEFAULT '',
                    draft_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS bridge_jobs (
                    job_id TEXT PRIMARY KEY,
                    job_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    draft_id TEXT,
                    target_mbid TEXT,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS capture_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT,
                    entity_type TEXT NOT NULL,
                    mbid TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    step_id TEXT NOT NULL DEFAULT '',
                    captured_at TEXT NOT NULL
                );
                """
            )
            now = _utc_now()
            for kind, alias, mbid, name, meta in BUILTIN_ENTITIES:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO entity_cache (kind, alias_norm, mbid, name, meta_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (kind, _norm_alias(alias), mbid, name, json.dumps(meta), now),
                )
            conn.commit()
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Verified Entity Cache (Labels, Artists, Places, Works)
    # ------------------------------------------------------------------

    def remember_entity(
        self,
        kind: str,
        name: str,
        mbid: str,
        *,
        alias: str | None = None,
        meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        gid = extract_mbid(mbid)
        if not gid:
            raise ValueError(f"Invalid MBID: {mbid!r}")
        now = _utc_now()
        meta_s = json.dumps(meta or {})
        aliases = {_norm_alias(name)}
        if alias:
            aliases.add(_norm_alias(alias))
        aliases.discard("")
        conn = self._connect()
        try:
            for al in aliases:
                conn.execute(
                    """
                    INSERT INTO entity_cache (kind, alias_norm, mbid, name, meta_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(kind, alias_norm) DO UPDATE SET
                        mbid = excluded.mbid,
                        name = excluded.name,
                        meta_json = excluded.meta_json,
                        updated_at = excluded.updated_at
                    """,
                    (kind, al, gid, name.strip(), meta_s, now),
                )
            conn.commit()
        finally:
            conn.close()
        return {"kind": kind, "mbid": gid, "name": name.strip(), "meta": meta or {}}

    def lookup_cached_entity(self, kind: str, query: str) -> dict[str, Any] | None:
        al = _norm_alias(query)
        if not al:
            return None
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT kind, alias_norm, mbid, name, meta_json, updated_at FROM entity_cache WHERE kind = ? AND alias_norm = ?",
                (kind, al),
            ).fetchone()
            if not row:
                return None
            return {
                "kind": row["kind"],
                "mbid": row["mbid"],
                "name": row["name"],
                "meta": json.loads(row["meta_json"] or "{}"),
                "updated_at": row["updated_at"],
                "cached": True,
            }
        finally:
            conn.close()

    def list_cached_entities(self, kind: str) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                """
                SELECT mbid, name, meta_json, MAX(updated_at) AS updated_at
                FROM entity_cache
                WHERE kind = ?
                GROUP BY mbid, name
                ORDER BY name COLLATE NOCASE
                """,
                (kind,),
            ).fetchall()
            return [
                {
                    "kind": kind,
                    "mbid": r["mbid"],
                    "name": r["name"],
                    "meta": json.loads(r["meta_json"] or "{}"),
                    "updated_at": r["updated_at"],
                    "url": f"https://musicbrainz.org/{kind}/{r['mbid']}",
                }
                for r in rows
            ]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Draft Persistence
    # ------------------------------------------------------------------

    def save_draft(self, draft: dict[str, Any], *, draft_id: str | None = None) -> dict[str, Any]:
        did = draft_id or draft.get("draft_id") or f"draft_{uuid.uuid4().hex[:10]}"
        payload = dict(draft)
        payload["draft_id"] = did
        title = str(payload.get("title") or payload.get("name") or "Untitled Draft")
        source_ref = str(payload.get("source_ref") or "")
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO drafts (draft_id, title, source_ref, draft_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(draft_id) DO UPDATE SET
                    title = excluded.title,
                    source_ref = excluded.source_ref,
                    draft_json = excluded.draft_json,
                    updated_at = excluded.updated_at
                """,
                (did, title, source_ref, json.dumps(payload), now),
            )
            conn.commit()
        finally:
            conn.close()
        return payload

    def get_draft(self, draft_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT draft_json FROM drafts WHERE draft_id = ?", (draft_id,)).fetchone()
            return json.loads(row["draft_json"]) if row else None
        finally:
            conn.close()

    def list_drafts(self, limit: int = 50) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT draft_id, title, source_ref, updated_at FROM drafts ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------------
    # Userscript Bridge Job Queue (Human-Confirmed Submissions)
    # ------------------------------------------------------------------

    def create_bridge_job(
        self,
        *,
        job_type: str,
        title: str,
        payload: dict[str, Any],
        draft_id: str | None = None,
        target_mbid: str | None = None,
    ) -> dict[str, Any]:
        jid = f"job_{uuid.uuid4().hex[:10]}"
        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO bridge_jobs (job_id, job_type, title, status, draft_id, target_mbid, payload_json, created_at, updated_at)
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?)
                """,
                (jid, job_type, title, draft_id, target_mbid, json.dumps(payload), now, now),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_bridge_job(jid)  # type: ignore[return-value]

    def get_bridge_job(self, job_id: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM bridge_jobs WHERE job_id = ?", (job_id,)).fetchone()
            return self._row_to_job(row) if row else None
        finally:
            conn.close()

    def list_bridge_jobs(self, *, active_only: bool = False, limit: int = 30) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            where = "WHERE status IN ('pending', 'in_progress')" if active_only else ""
            rows = conn.execute(
                f"SELECT * FROM bridge_jobs {where} ORDER BY updated_at DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [self._row_to_job(r) for r in rows]
        finally:
            conn.close()

    def update_bridge_job(
        self,
        job_id: str,
        *,
        status: str | None = None,
        payload: dict[str, Any] | None = None,
        target_mbid: str | None = None,
    ) -> dict[str, Any] | None:
        job = self.get_bridge_job(job_id)
        if not job:
            return None
        new_status = status or job["status"]
        new_payload = payload if payload is not None else job["payload"]
        new_target = target_mbid if target_mbid is not None else job["target_mbid"]
        conn = self._connect()
        try:
            conn.execute(
                """
                UPDATE bridge_jobs
                SET status = ?, payload_json = ?, target_mbid = ?, updated_at = ?
                WHERE job_id = ?
                """,
                (new_status, json.dumps(new_payload), new_target, _utc_now(), job_id),
            )
            conn.commit()
        finally:
            conn.close()
        return self.get_bridge_job(job_id)

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "job_type": row["job_type"],
            "title": row["title"],
            "status": row["status"],
            "draft_id": row["draft_id"],
            "target_mbid": row["target_mbid"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    # ------------------------------------------------------------------
    # Guided Work:Part Queue Builder & Live MBID Capture Propagation
    # ------------------------------------------------------------------

    def enqueue_work_part_tree(
        self,
        work_tree: dict[str, Any],
        *,
        draft_id: str | None = None,
        release_mbid: str | None = None,
        edit_note: str = "",
    ) -> dict[str, Any]:
        """Convert a Work:Part tree draft into an ordered multi-step bridge queue.

        Steps:
          1. Parent Work (if not already matched to an existing MB Work MBID).
          2. Each child Movement/Part Work (if not already matched), wired to inherit
             the Parent Work MBID automatically once Step 1 is captured.
          3. Ordering & `parts` link step on the Parent Work's `/work/<parent_mbid>/edit`.
        """
        parent_mbid = extract_mbid(work_tree.get("mbid"))
        composer_mbid = extract_mbid(work_tree.get("composer_mbid"))
        composer_name = work_tree.get("composer_name") or ""
        note = edit_note or f"Classical Work:Part hierarchy staged via MB Workbench ({work_tree.get('title', '')})"

        steps: list[dict[str, Any]] = []
        parent_step_id = "parent"
        parent_step = {
            "step_id": parent_step_id,
            "role": "parent",
            "title": work_tree.get("title", ""),
            "work_type": work_tree.get("work_type", ""),
            "disambiguation": work_tree.get("disambiguation", ""),
            "composer_mbid": composer_mbid,
            "composer_name": composer_name,
            "mbid": parent_mbid,
            "status": "existing" if parent_mbid else "pending",
            "seed_url": None
            if parent_mbid
            else build_work_create_url({
                "title": work_tree.get("title", ""),
                "disambiguation": work_tree.get("disambiguation", ""),
                "composer_mbid": composer_mbid,
                "composer_name": composer_name,
                "edit_note": note,
            }),
        }
        steps.append(parent_step)

        for idx, part in enumerate(work_tree.get("parts") or [], start=1):
            p_mbid = extract_mbid(part.get("mbid"))
            step_id = f"part_{idx}"
            child_draft = {
                "title": part.get("title", ""),
                "composer_mbid": composer_mbid,
                "composer_name": composer_name,
                "parent_mbid": parent_mbid,
                "edit_note": note,
            }
            steps.append({
                "step_id": step_id,
                "role": "part",
                "order": int(part.get("order") or idx),
                "title": part.get("title", ""),
                "short_part": part.get("short_part", ""),
                "work_type": "",  # Per MB Classical Style Guide, individual movements leave Work Type blank!
                "attribute": part.get("attribute") or work_tree.get("part_attribute") or "movement",
                "composer_mbid": composer_mbid,
                "composer_name": composer_name,
                "parent_mbid": parent_mbid,
                "disc": part.get("disc"),
                "track_position": part.get("track_position"),
                "recording_mbid": extract_mbid(part.get("recording_mbid")),
                "recording_date": part.get("recording_date") or work_tree.get("recording_date") or "",
                "live": bool(part.get("live") or work_tree.get("live")),
                "mbid": p_mbid,
                "status": "existing" if p_mbid else "pending",
                "seed_url": None if p_mbid else build_work_create_url(child_draft),
            })

        payload = {
            "tree_id": work_tree.get("tree_id", "work_1"),
            "release_mbid": extract_mbid(release_mbid),
            "parent_mbid": parent_mbid,
            "parent_title": work_tree.get("title", ""),
            "part_attribute": work_tree.get("part_attribute") or "movement",
            "conductor_mbid": extract_mbid(work_tree.get("conductor_mbid")),
            "conductor_name": work_tree.get("conductor_name") or "",
            "orchestra_mbid": extract_mbid(work_tree.get("orchestra_mbid")),
            "orchestra_name": work_tree.get("orchestra_name") or "",
            "place_mbid": extract_mbid(work_tree.get("place_mbid")),
            "place_name": work_tree.get("place_name") or "",
            "recording_date": work_tree.get("recording_date") or "",
            "live": bool(work_tree.get("live")),
            "edit_note": note,
            "steps": steps,
        }
        return self.create_bridge_job(
            job_type="work_part_queue",
            title=f"Work:Part Queue — {work_tree.get('title', 'Untitled')}",
            payload=payload,
            draft_id=draft_id,
            target_mbid=parent_mbid or extract_mbid(release_mbid),
        )

    def enqueue_label_create(
        self,
        label_name: str,
        *,
        draft_id: str | None = None,
        label_index: int = 0,
        disambiguation: str = "",
        label_code: str = "",
        edit_note: str = "",
    ) -> dict[str, Any]:
        seed_url = build_label_create_url(
            label_name,
            disambiguation=disambiguation or None,
            label_code=label_code or None,
            edit_note=edit_note or f"Created via MB Workbench for release draft",
        )
        return self.create_bridge_job(
            job_type="label_create_capture",
            title=f"Create & Capture Label — {label_name}",
            payload={
                "label_name": label_name,
                "label_index": int(label_index),
                "seed_url": seed_url,
                "captured_mbid": None,
            },
            draft_id=draft_id,
        )

    def record_capture(
        self,
        *,
        entity_type: str,
        mbid: str,
        title: str = "",
        job_id: str | None = None,
        step_id: str | None = None,
    ) -> dict[str, Any]:
        """Record a newly created MBID captured by the userscript and propagate it immediately."""
        gid = extract_mbid(mbid)
        if not gid:
            raise ValueError(f"Invalid captured MBID: {mbid!r}")

        now = _utc_now()
        conn = self._connect()
        try:
            conn.execute(
                """
                INSERT INTO capture_log (job_id, entity_type, mbid, title, step_id, captured_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (job_id, entity_type, gid, title, step_id or "", now),
            )
            conn.commit()
        finally:
            conn.close()

        # Cache created labels/artists automatically
        if entity_type in ("label", "artist", "place") and title:
            self.remember_entity(entity_type, title, gid)

        updated_job = None
        next_step = None

        if job_id:
            job = self.get_bridge_job(job_id)
        else:
            # Find most recent active matching job if job_id not explicitly passed
            active = self.list_bridge_jobs(active_only=True, limit=10)
            want_types = (
                {"work_part_queue"}
                if entity_type == "work"
                else {"label_create_capture"} if entity_type == "label" else set()
            )
            job = next((j for j in active if j["job_type"] in want_types), None)

        if job and job["job_type"] == "work_part_queue" and entity_type == "work":
            payload = dict(job["payload"])
            steps = list(payload.get("steps") or [])
            target_step = None
            if step_id:
                target_step = next((s for s in steps if s.get("step_id") == step_id), None)
            if target_step is None:
                target_step = next((s for s in steps if s.get("status") == "pending"), None)

            if target_step is not None:
                target_step["mbid"] = gid
                target_step["status"] = "created"
                if title:
                    target_step["captured_title"] = title
                # If this was the parent work, propagate its MBID into EVERY pending child step!
                if target_step.get("role") == "parent":
                    payload["parent_mbid"] = gid
                    for st in steps:
                        if st.get("role") == "part":
                            st["parent_mbid"] = gid
                            if st.get("status") == "pending":
                                st["seed_url"] = build_work_create_url({
                                    "title": st.get("title", ""),
                                    "composer_mbid": st.get("composer_mbid"),
                                    "composer_name": st.get("composer_name"),
                                    "parent_mbid": gid,
                                    "edit_note": payload.get("edit_note", ""),
                                })

            next_step = next((s for s in steps if s.get("status") == "pending"), None)
            new_status = "in_progress" if next_step else "completed"
            payload["steps"] = steps
            updated_job = self.update_bridge_job(
                job["job_id"],
                status=new_status,
                payload=payload,
                target_mbid=payload.get("parent_mbid") or job.get("target_mbid"),
            )

            # Also persist newly captured Work MBIDs back into the associated draft if present!
            if job.get("draft_id"):
                draft = self.get_draft(job["draft_id"])
                if draft:
                    for wt in draft.get("work_trees") or []:
                        if wt.get("tree_id") == payload.get("tree_id"):
                            if payload.get("parent_mbid"):
                                wt["mbid"] = payload["parent_mbid"]
                            by_order = {int(s["order"]): s["mbid"] for s in steps if s.get("role") == "part" and s.get("mbid")}
                            for p in wt.get("parts") or []:
                                if int(p.get("order") or 0) in by_order:
                                    p["mbid"] = by_order[int(p["order"])]
                    self.save_draft(draft, draft_id=job["draft_id"])

        elif job and job["job_type"] == "label_create_capture" and entity_type == "label":
            payload = dict(job["payload"])
            payload["captured_mbid"] = gid
            label_name = title or payload.get("label_name") or ""
            if label_name:
                self.remember_entity("label", label_name, gid, alias=payload.get("label_name"))
            updated_job = self.update_bridge_job(
                job["job_id"],
                status="completed",
                payload=payload,
                target_mbid=gid,
            )
            if job.get("draft_id"):
                draft = self.get_draft(job["draft_id"])
                if draft:
                    idx = int(payload.get("label_index") or 0)
                    labels = draft.get("labels") or []
                    while len(labels) <= idx:
                        labels.append({"mbid": None, "name": "", "catalog_number": ""})
                    labels[idx]["mbid"] = gid
                    if label_name:
                        labels[idx]["name"] = label_name
                    draft["labels"] = labels
                    self.save_draft(draft, draft_id=job["draft_id"])

        return {
            "captured": {"entity_type": entity_type, "mbid": gid, "title": title},
            "job": updated_job,
            "next_step": next_step,
        }

    def list_captures(self, limit: int = 30) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT * FROM capture_log ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()
