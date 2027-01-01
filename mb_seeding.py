"""Official MusicBrainz URL & POST Form Seeding builders.

Covers:
  - Release Editor Seeding (`POST https://musicbrainz.org/release/add`) with bound
    `labels.x.mbid` and `artist_credit.names.z.mbid` so label/artist confirmation
    never hangs on MusicBrainz's autocomplete dropdown.
  - Work Creation Seeding (`GET https://musicbrainz.org/work/create?...`) including
    composer (`rels.x.type=168`) and parent work `part of` (`rels.y.type=281`, `backward=1`).
  - Label / Artist Creation Seeding (`GET /label/create`, `GET /artist/create`).
  - CD TOC / DiscID Attachment (`GET /cdtoc/attach?...`).
"""

from __future__ import annotations

import html
import re
import urllib.parse
from typing import Any

from mb_client import MB_REL_UUIDS, extract_mbid, is_valid_mbid

MB_BASE_URL = "https://musicbrainz.org"

# Standard MusicBrainz Release Statuses / Primary Types / Medium Formats
MB_RELEASE_STATUSES = ("Official", "Promotion", "Bootleg", "Pseudo-Release", "Withdrawn", "Cancelled")
MB_PRIMARY_TYPES = ("Album", "Single", "EP", "Broadcast", "Other")
MB_MEDIUM_FORMATS = (
    "CD",
    "SACD",
    "Hybrid SACD",
    "SHM-CD",
    "Blu-spec CD",
    "Digital Media",
    '12" Vinyl',
    "Vinyl",
    "DVD-Audio",
    "Blu-ray",
)
MB_WORK_TYPES = (
    "",
    "Symphony",
    "Concerto",
    "Sonata",
    "Quartet",
    "Suite",
    "Opera",
    "Oratorio",
    "Cantata",
    "Mass",
    "Overture",
    "Partita",
    "Etude",
    "Nocturne",
    "Ballet",
    "Aria",
    "Motet",
    "Madrigal",
    "Symphonic poem",
    "Song",
    "Soundtrack",
    "Poem",
    "Incidental music",
    "Zarzuela",
    "Operetta",
)


def _split_iso_date(date_str: str | None) -> tuple[str, str, str]:
    if not date_str:
        return "", "", ""
    s = date_str.strip()
    m = re.match(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$", s)
    if not m:
        return "", "", ""
    year = m.group(1) or ""
    month = f"{int(m.group(2)):02d}" if m.group(2) else ""
    day = f"{int(m.group(3)):02d}" if m.group(3) else ""
    return year, month, day


def build_release_add_fields(draft: dict[str, Any]) -> list[tuple[str, str]]:
    """Build ordered `(name, value)` fields for `POST https://musicbrainz.org/release/add`.

    Key blocker fix: when `label["mbid"]` is present, emits `labels.i.mbid` so
    MusicBrainz binds the exact database label immediately on page load instead of
    leaving the autocomplete input unconfirmed/stuck.
    """
    fields: list[tuple[str, str]] = []

    def add(key: str, val: Any) -> None:
        if val is None:
            return
        s = str(val).strip()
        if s != "":
            fields.append((key, s))

    add("name", draft.get("title") or draft.get("name"))
    add("comment", draft.get("disambiguation") or draft.get("comment"))
    rg = extract_mbid(draft.get("release_group_mbid") or draft.get("release_group"))
    if rg:
        add("release_group", rg)

    add("type", draft.get("primary_type") or draft.get("type") or "Album")
    for sec in draft.get("secondary_types") or []:
        add("type", sec)

    add("status", draft.get("status") or "Official")
    add("packaging", draft.get("packaging"))
    add("language", draft.get("language"))
    add("script", draft.get("script"))
    add("annotation", draft.get("annotation"))
    add("edit_note", draft.get("edit_note"))

    # Barcode: MusicBrainz explicitly accepts "none" when release has no barcode
    if draft.get("no_barcode"):
        add("barcode", "none")
    elif draft.get("barcode"):
        add("barcode", draft.get("barcode"))

    # Release events (date + country)
    events = draft.get("events")
    if not events and (draft.get("date") or draft.get("country")):
        events = [{"date": draft.get("date", ""), "country": draft.get("country", "")}]
    for idx, ev in enumerate(events or []):
        y, mo, d = _split_iso_date(ev.get("date"))
        add(f"events.{idx}.date.year", y)
        add(f"events.{idx}.date.month", mo)
        add(f"events.{idx}.date.day", d)
        add(f"events.{idx}.country", (ev.get("country") or "").upper())

    # Labels & Catalog numbers — prefer exact MBID binding!
    for idx, lb in enumerate(draft.get("labels") or []):
        mbid = extract_mbid(lb.get("mbid"))
        catno = lb.get("catalog_number") or lb.get("catno")
        name = lb.get("name")
        if mbid:
            add(f"labels.{idx}.mbid", mbid)
        elif name:
            add(f"labels.{idx}.name", name)
        if catno:
            add(f"labels.{idx}.catalog_number", catno)

    # Artist credits — prefer exact MBID binding!
    for idx, ac in enumerate(draft.get("artist_credits") or []):
        mbid = extract_mbid(ac.get("mbid"))
        name = ac.get("name") or ac.get("artist_name") or ""
        if mbid:
            add(f"artist_credit.names.{idx}.mbid", mbid)
            add(f"artist_credit.names.{idx}.name", name)
        elif name:
            add(f"artist_credit.names.{idx}.artist.name", name)
            add(f"artist_credit.names.{idx}.name", name)
        if ac.get("join_phrase") is not None and ac.get("join_phrase") != "":
            # Preserve exact spaces in join phrases like " & " or ", "
            fields.append((f"artist_credit.names.{idx}.join_phrase", str(ac["join_phrase"])))

    # Mediums & Tracklists
    for m_idx, med in enumerate(draft.get("media") or draft.get("mediums") or []):
        add(f"mediums.{m_idx}.format", med.get("format") or "CD")
        add(f"mediums.{m_idx}.name", med.get("title") or med.get("name"))
        for t_idx, tr in enumerate(med.get("tracks") or []):
            add(f"mediums.{m_idx}.track.{t_idx}.name", tr.get("title") or tr.get("name"))
            if tr.get("number") is not None and str(tr.get("number")).strip():
                add(f"mediums.{m_idx}.track.{t_idx}.number", tr["number"])
            elif tr.get("position") is not None:
                add(f"mediums.{m_idx}.track.{t_idx}.number", tr["position"])
            length_ms = tr.get("length_ms") if tr.get("length_ms") is not None else tr.get("length")
            if length_ms is not None and str(length_ms).strip() != "":
                add(f"mediums.{m_idx}.track.{t_idx}.length", int(round(float(length_ms))))
            rec_mbid = extract_mbid(tr.get("recording_mbid") or tr.get("recording"))
            if rec_mbid:
                add(f"mediums.{m_idx}.track.{t_idx}.recording", rec_mbid)
            for a_idx, tac in enumerate(tr.get("artist_credits") or []):
                t_mbid = extract_mbid(tac.get("mbid"))
                t_name = tac.get("name") or tac.get("artist_name") or ""
                if t_mbid:
                    add(f"mediums.{m_idx}.track.{t_idx}.artist_credit.names.{a_idx}.mbid", t_mbid)
                    add(f"mediums.{m_idx}.track.{t_idx}.artist_credit.names.{a_idx}.name", t_name)
                elif t_name:
                    add(f"mediums.{m_idx}.track.{t_idx}.artist_credit.names.{a_idx}.artist.name", t_name)
                    add(f"mediums.{m_idx}.track.{t_idx}.artist_credit.names.{a_idx}.name", t_name)
                if tac.get("join_phrase"):
                    fields.append(
                        (f"mediums.{m_idx}.track.{t_idx}.artist_credit.names.{a_idx}.join_phrase", str(tac["join_phrase"]))
                    )

    # External URLs
    for u_idx, u in enumerate(draft.get("urls") or []):
        if u.get("url"):
            add(f"urls.{u_idx}.url", u["url"])
            if u.get("link_type"):
                add(f"urls.{u_idx}.link_type", u["link_type"])

    return fields


def render_release_add_html(
    draft: dict[str, Any],
    *,
    auto_submit: bool = False,
    base_url: str = MB_BASE_URL,
) -> str:
    """Render an HTML page with a `POST /release/add` seeding form."""
    fields = build_release_add_fields(draft)
    action = f"{base_url.rstrip('/')}/release/add"
    inputs_html = "\n".join(
        f'  <input type="hidden" name="{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}" />'
        for k, v in fields
    )
    title_disp = html.escape(str(draft.get("title") or draft.get("name") or "Untitled Release"))
    auto_js = "<script>document.getElementById('mb-seed-form').submit();</script>" if auto_submit else ""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>Seed Release to MusicBrainz: {title_disp}</title>
<style>
  body {{ font-family: -apple-system, BlinkMacSystemFont, sans-serif; padding: 32px; max-width: 720px; margin: 0 auto; color: #18181b; }}
  button {{ padding: 10px 18px; font-size: 14px; font-weight: 600; background: #18181b; color: #fff; border: none; border-radius: 6px; cursor: pointer; }}
  pre {{ background: #f4f4f5; padding: 14px; border-radius: 6px; overflow: auto; font-size: 12px; max-height: 420px; }}
</style>
</head>
<body>
  <h2>Seed Release to MusicBrainz</h2>
  <p><strong>{title_disp}</strong> ({len(fields)} seeded fields)</p>
  <form id="mb-seed-form" action="{html.escape(action, quote=True)}" method="post" accept-charset="UTF-8">
{inputs_html}
    <button type="submit">Open Pre-Filled MusicBrainz Release Editor</button>
  </form>
  <h3>Payload Preview</h3>
  <pre>{html.escape(chr(10).join(f"{k} = {v}" for k, v in fields))}</pre>
  {auto_js}
</body>
</html>
"""


def build_work_create_url(
    work_draft: dict[str, Any],
    *,
    base_url: str = MB_BASE_URL,
) -> str:
    """Build an official seeded `GET https://musicbrainz.org/work/create?...` URL.

    Seeds:
      - `edit-work.name`, `edit-work.comment`, `edit-work.edit_note`
      - Composer relationship(s): `rels.i.target=<composer_mbid>&rels.i.type=168`
      - Parent Work `part of` relationship: `rels.j.target=<parent_mbid>&rels.j.type=281&rels.j.backward=1`
    """
    params: list[tuple[str, str]] = []

    def add(k: str, v: Any) -> None:
        if v is None:
            return
        s = str(v).strip()
        if s:
            params.append((k, s))

    add("edit-work.name", work_draft.get("title") or work_draft.get("name"))
    add("edit-work.comment", work_draft.get("disambiguation") or work_draft.get("comment"))
    if work_draft.get("type_id"):
        add("edit-work.type_id", work_draft["type_id"])
    add("edit-work.edit_note", work_draft.get("edit_note"))

    rel_idx = 0
    # Seed composer(s)
    composers = work_draft.get("composers") or []
    if not composers and work_draft.get("composer_mbid"):
        composers = [{"mbid": work_draft["composer_mbid"], "name": work_draft.get("composer_name", "")}]
    for comp in composers:
        c_mbid = extract_mbid(comp.get("mbid"))
        target = c_mbid or (comp.get("name") or "").strip()
        if target:
            add(f"rels.{rel_idx}.target", target)
            add(f"rels.{rel_idx}.type", MB_REL_UUIDS["composer"]["id"])
            rel_idx += 1

    # Seed parent work ("part of" = parts link type 281 in backward direction)
    parent_mbid = extract_mbid(work_draft.get("parent_mbid"))
    if parent_mbid:
        add(f"rels.{rel_idx}.target", parent_mbid)
        add(f"rels.{rel_idx}.type", MB_REL_UUIDS["parts"]["id"])
        add(f"rels.{rel_idx}.backward", "1")
        rel_idx += 1

    # Extra explicit relationships
    for extra in work_draft.get("extra_rels") or []:
        if extra.get("target") and extra.get("type"):
            add(f"rels.{rel_idx}.target", extra["target"])
            add(f"rels.{rel_idx}.type", extra["type"])
            if extra.get("backward"):
                add(f"rels.{rel_idx}.backward", "1")
            rel_idx += 1

    return f"{base_url.rstrip('/')}/work/create?{urllib.parse.urlencode(params)}"


def build_label_create_url(
    name: str,
    *,
    disambiguation: str | None = None,
    label_code: str | None = None,
    edit_note: str | None = None,
    base_url: str = MB_BASE_URL,
) -> str:
    params: list[tuple[str, str]] = [("edit-label.name", name.strip())]
    if disambiguation:
        params.append(("edit-label.comment", disambiguation.strip()))
    if label_code:
        digits = re.sub(r"\D", "", str(label_code))
        if digits:
            params.append(("edit-label.label_code", str(int(digits))))
    if edit_note:
        params.append(("edit-label.edit_note", edit_note.strip()))
    return f"{base_url.rstrip('/')}/label/create?{urllib.parse.urlencode(params)}"


def build_artist_create_url(
    name: str,
    *,
    sort_name: str | None = None,
    disambiguation: str | None = None,
    edit_note: str | None = None,
    base_url: str = MB_BASE_URL,
) -> str:
    params: list[tuple[str, str]] = [("edit-artist.name", name.strip())]
    if sort_name:
        params.append(("edit-artist.sort_name", sort_name.strip()))
    if disambiguation:
        params.append(("edit-artist.comment", disambiguation.strip()))
    if edit_note:
        params.append(("edit-artist.edit_note", edit_note.strip()))
    return f"{base_url.rstrip('/')}/artist/create?{urllib.parse.urlencode(params)}"


def build_discid_attach_url(
    discid: str,
    *,
    tracks: int | None = None,
    toc: str | None = None,
    base_url: str = MB_BASE_URL,
) -> str:
    params: list[tuple[str, str]] = [("id", discid.strip())]
    if tracks:
        params.append(("tracks", str(int(tracks))))
    if toc:
        params.append(("toc", toc.strip()))
    return f"{base_url.rstrip('/')}/cdtoc/attach?{urllib.parse.urlencode(params)}"


def validate_release_draft_preflight(draft: dict[str, Any]) -> list[dict[str, str]]:
    """Run pre-flight checks catching label confirmation & structural blockers BEFORE opening MB."""
    warnings: list[dict[str, str]] = []
    if not (draft.get("title") or draft.get("name")):
        warnings.append({"severity": "blocker", "field": "title", "message": "Release title is required."})

    labels = draft.get("labels") or []
    for idx, lb in enumerate(labels):
        name = (lb.get("name") or "").strip()
        mbid = extract_mbid(lb.get("mbid"))
        catno = (lb.get("catalog_number") or lb.get("catno") or "").strip()
        if (name or catno) and not mbid:
            warnings.append({
                "severity": "blocker",
                "field": f"labels.{idx}",
                "message": (
                    f'Label "{name or "(blank)"}" has no resolved Label MBID — seeding by text alone '
                    "can leave MB's label autocomplete stuck/unconfirmed. Resolve via Label Picker or select [no label]."
                ),
            })

    acs = draft.get("artist_credits") or []
    if not acs:
        warnings.append({"severity": "blocker", "field": "artist_credits", "message": "At least one release artist credit is required."})
    else:
        for idx, ac in enumerate(acs):
            if (ac.get("name") or "").strip() and not is_valid_mbid(ac.get("mbid")):
                warnings.append({
                    "severity": "warn",
                    "field": f"artist_credits.{idx}",
                    "message": f'Artist "{ac.get("name")}" has no bound MBID yet (will require autocomplete pick in MB).',
                })

    media = draft.get("media") or draft.get("mediums") or []
    if not media:
        warnings.append({"severity": "blocker", "field": "media", "message": "Release has no discs/tracks."})
    else:
        for m_idx, med in enumerate(media):
            if not med.get("tracks"):
                warnings.append({"severity": "blocker", "field": f"media.{m_idx}", "message": f"Disc {m_idx + 1} has no tracks."})

    return warnings
