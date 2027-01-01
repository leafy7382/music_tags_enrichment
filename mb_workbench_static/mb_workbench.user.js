// ==UserScript==
// @name         MB Workbench Companion (Alpha)
// @namespace    https://github.com/local/music_tags_enrichment
// @version      0.1.0-alpha
// @description  Alpha userscript bridge for MB Workbench: binds Label MBIDs, applies formatted track titles, captures new Work/Label MBIDs, and stages Work:Part and Release relationships for manual submission.
// @match        https://musicbrainz.org/*
// @match        https://beta.musicbrainz.org/*
// @grant        GM_xmlhttpRequest
// @connect      __WORKBENCH_HOST__
// @connect      127.0.0.1
// @connect      localhost
// @run-at       document-idle
// ==/UserScript==

(function () {
  "use strict";

  const WORKBENCH_URL = "__WORKBENCH_BASE_URL__".startsWith("http")
    ? "__WORKBENCH_BASE_URL__"
    : "http://127.0.0.1:8781";

  const win = typeof unsafeWindow !== "undefined" ? unsafeWindow : window;

  // Stable MusicBrainz Relationship Type UUIDs (resolved dynamically via MB.linkedEntities)
  const REL_UUIDS = {
    parts: "ca8d3642-ce5f-49f8-91f2-125d72524e6a",
    performance: "a3005666-a872-32c3-ad06-98af558e99b0",
    composer: "d59d99ea-23d4-4a80-b066-edca32ee158f",
    conductor: "234670ce-5f22-4fd0-921b-ef1662695c5d",
    orchestra: "3b6616c5-88ba-4341-b4ee-81ce1e6d7ebb",
    instrument: "59054b12-01ac-43ee-a618-285fd397e461",
    vocal: "0fdbe3c6-7700-4a31-ae54-b53f06ae1cfa",
    performer: "628a9658-f54c-4142-b0c0-95f031b544da",
    recorded_at: "ad462279-14b0-4180-9b58-571d0eef7c51",
  };

  const ATTR_UUIDS = {
    live: "70007db6-a8bc-46d7-a770-80e6a0bb551a",
    partial: "d2b63be6-91ec-426a-987a-30b47f8aae2d",
    instrumental: "c031ed4f-c9bb-4394-8cf5-e8ce4db512ae",
  };

  const entityCache = new Map();

  // -------------------------------------------------------------------
  // Local Workbench HTTP Helper (GM_xmlhttpRequest bypasses mixed-content/CORS)
  // -------------------------------------------------------------------
  function wbRequest(method, path, bodyObj) {
    return new Promise((resolve, reject) => {
      const url = `${WORKBENCH_URL}${path}`;
      if (typeof GM_xmlhttpRequest === "function") {
        GM_xmlhttpRequest({
          method,
          url,
          headers: bodyObj ? { "Content-Type": "application/json" } : {},
          data: bodyObj ? JSON.stringify(bodyObj) : undefined,
          timeout: 8000,
          onload: (resp) => {
            try {
              const data = JSON.parse(resp.responseText || "{}");
              if (resp.status >= 200 && resp.status < 300) resolve(data);
              else reject(new Error(data.error || `HTTP ${resp.status}`));
            } catch (e) {
              reject(new Error(`Invalid JSON from Workbench (${resp.status})`));
            }
          },
          onerror: () => reject(new Error("Local MB Workbench not reachable")),
          ontimeout: () => reject(new Error("Local MB Workbench timed out")),
        });
      } else {
        fetch(url, {
          method,
          headers: bodyObj ? { "Content-Type": "application/json" } : {},
          body: bodyObj ? JSON.stringify(bodyObj) : undefined,
        })
          .then(async (r) => {
            const data = await r.json().catch(() => ({}));
            if (r.ok) resolve(data);
            else reject(new Error(data.error || `HTTP ${r.status}`));
          })
          .catch(reject);
      }
    });
  }

  // Same-origin MusicBrainz entity lookup (already authenticated in browser!)
  async function fetchMbEntity(mbid) {
    const clean = (mbid || "").trim().toLowerCase();
    if (!clean) throw new Error("Empty MBID");
    if (entityCache.has(clean)) return entityCache.get(clean);
    const resp = await fetch(`/ws/js/entity/${clean}`, { credentials: "same-origin" });
    if (!resp.ok) throw new Error(`/ws/js/entity/${clean} returned HTTP ${resp.status}`);
    const data = await resp.json();
    entityCache.set(clean, data);
    return data;
  }

  function parseIsoDateObj(dateStr) {
    if (!dateStr) return { year: null, month: null, day: null };
    const m = String(dateStr).trim().match(/^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$/);
    if (!m) return { year: null, month: null, day: null };
    return {
      year: m[1] ? parseInt(m[1], 10) : null,
      month: m[2] ? parseInt(m[2], 10) : null,
      day: m[3] ? parseInt(m[3], 10) : null,
    };
  }

  // -------------------------------------------------------------------
  // Dynamic MB.linkedEntities Resolver (future-proof against ID shifts)
  // -------------------------------------------------------------------
  function resolveLinkTypeId(roleKey, fallbackId) {
    const le = win.MB && win.MB.linkedEntities && win.MB.linkedEntities.link_type;
    const targetUuid = REL_UUIDS[roleKey];
    if (le) {
      for (const key of Object.keys(le)) {
        const lt = le[key];
        if (!lt) continue;
        if (targetUuid && lt.gid === targetUuid) return lt.id;
      }
      // Fallback match by exact name
      for (const key of Object.keys(le)) {
        const lt = le[key];
        if (lt && lt.name && lt.name.toLowerCase() === roleKey.replace(/_/g, " ")) {
          return lt.id;
        }
      }
    }
    return fallbackId || null;
  }

  function resolveLinkAttributeObj(attrName) {
    const le = win.MB && win.MB.linkedEntities && win.MB.linkedEntities.link_attribute_type;
    const wantedUuid = ATTR_UUIDS[attrName];
    const low = String(attrName || "").toLowerCase();
    if (!le) return null;
    for (const key of Object.keys(le)) {
      const a = le[key];
      if (!a) continue;
      if (wantedUuid && a.gid === wantedUuid) return a;
      if (a.name && a.name.toLowerCase() === low) return a;
    }
    return null;
  }

  // Build MusicBrainz React Relationship Editor attribute tree node
  function buildAttributeTree(attrNames) {
    const items = [];
    for (const name of attrNames || []) {
      const meta = resolveLinkAttributeObj(name);
      if (meta) {
        items.push({
          type: meta,
          typeID: meta.id,
          typeName: meta.name,
        });
      }
    }
    // Use MB's native immutable tree helper if exposed; otherwise return sorted array or null
    if (!items.length) return null;
    if (win.MB && win.MB.tree && typeof win.MB.tree.fromDistinctAscArray === "function") {
      items.sort((a, b) => a.typeID - b.typeID);
      return win.MB.tree.fromDistinctAscArray(items);
    }
    // Minimal compatible binary tree structure used by MusicBrainz React relationship editor
    function toTree(sorted, lo, hi) {
      if (lo > hi) return null;
      const mid = (lo + hi) >> 1;
      return {
        value: sorted[mid],
        left: toTree(sorted, lo, mid - 1),
        right: toTree(sorted, mid + 1, hi),
        size: hi - lo + 1,
      };
    }
    items.sort((a, b) => a.typeID - b.typeID);
    return toTree(items, 0, items.length - 1);
  }

  // -------------------------------------------------------------------
  // Page Route Classification
  // -------------------------------------------------------------------
  function detectPage() {
    const p = location.pathname;
    let m;
    if (p === "/release/add") return { kind: "release_add" };
    if ((m = p.match(/^\/release\/([0-9a-f-]{36})\/edit$/i))) return { kind: "release_edit", mbid: m[1].toLowerCase() };
    if ((m = p.match(/^\/release\/([0-9a-f-]{36})\/edit-relationships$/i))) return { kind: "release_rels", mbid: m[1].toLowerCase() };
    if (p === "/work/create") return { kind: "work_create" };
    if ((m = p.match(/^\/work\/([0-9a-f-]{36})\/edit$/i))) return { kind: "work_edit", mbid: m[1].toLowerCase() };
    if ((m = p.match(/^\/work\/([0-9a-f-]{36})$/i))) return { kind: "work_view", mbid: m[1].toLowerCase() };
    if (p === "/label/create") return { kind: "label_create" };
    if ((m = p.match(/^\/label\/([0-9a-f-]{36})$/i))) return { kind: "label_view", mbid: m[1].toLowerCase() };
    return { kind: "other" };
  }

  // -------------------------------------------------------------------
  // Action 1: Release Editor — Bind Labels by MBID (Fixes Stuck Labels!) & Apply Track Titles
  // -------------------------------------------------------------------
  async function applyReleaseEditJob(job, log) {
    const pl = job.payload || {};
    const re = win.MB && win.MB.releaseEditor;
    const rel = re && re.rootField && typeof re.rootField.release === "function" ? re.rootField.release() : null;
    if (!rel) {
      log("MB.releaseEditor state not ready yet — wait 1s and click Apply again.", true);
      return;
    }

    // 1. Bind Labels directly via /ws/js/entity/{mbid} — ZERO autocomplete hang!
    if (Array.isArray(pl.labels) && pl.labels.length > 0) {
      const currentLabels = typeof rel.labels === "function" ? rel.labels() : [];
      for (let i = 0; i < pl.labels.length; i++) {
        const want = pl.labels[i];
        if (!want.mbid) continue;
        try {
          const entityData = await fetchMbEntity(want.mbid);
          const mbEntity =
            win.MB && typeof win.MB.entity === "function"
              ? win.MB.entity(entityData, "label")
              : entityData;
          let row = currentLabels[i];
          if (!row && typeof rel.addLabel === "function") {
            rel.addLabel();
            row = rel.labels()[i];
          }
          if (row) {
            if (typeof row.label === "function") row.label(mbEntity);
            if (want.catalog_number != null && typeof row.catalogNumber === "function") {
              row.catalogNumber(String(want.catalog_number));
            }
            log(`✓ Bound label [${i + 1}]: ${entityData.name} (${want.mbid.slice(0, 8)}…)`);
          } else {
            // Resilient DOM fallback: paste label URL directly into autocomplete input
            const inputs = document.querySelectorAll("input.name[placeholder*='label' i], span.label.autocomplete input");
            if (inputs[i]) {
              inputs[i].value = `https://musicbrainz.org/label/${want.mbid}`;
              inputs[i].dispatchEvent(new Event("input", { bubbles: true }));
              inputs[i].dispatchEvent(new Event("change", { bubbles: true }));
              log(`✓ Pasted label MBID URL into input [${i + 1}]`);
            }
          }
        } catch (err) {
          log(`Label bind error (${want.name || want.mbid}): ${err.message}`, true);
        }
      }
    }

    // 2. Apply Release-level Title / Barcode
    if (pl.title && typeof rel.name === "function") {
      rel.name(pl.title);
      log(`✓ Release title updated`);
    }
    if (pl.no_barcode && rel.barcode && typeof rel.barcode.none === "function") {
      rel.barcode.none(true);
    } else if (pl.barcode && rel.barcode && typeof rel.barcode.barcode === "function") {
      rel.barcode.barcode(String(pl.barcode));
    }

    // 3. Apply Pre-Linted Track Titles (bypasses broken MB Guess Case!)
    if (Array.isArray(pl.track_edits) && pl.track_edits.length > 0) {
      const mediums = typeof rel.mediums === "function" ? rel.mediums() : [];
      let updatedTracks = 0;
      let syncedRecs = 0;
      for (const te of pl.track_edits) {
        const med = mediums.find((m) => Number(m.position && m.position()) === Number(te.disc)) || mediums[(te.disc || 1) - 1];
        if (!med || typeof med.tracks !== "function") continue;
        const tracks = med.tracks();
        const tr = tracks.find((t) => Number(t.position && t.position()) === Number(te.position)) || tracks[(te.position || 1) - 1];
        if (!tr) continue;
        if (te.title && typeof tr.name === "function" && tr.name() !== te.title) {
          tr.name(te.title);
          updatedTracks++;
        }
        if (te.sync_recording && typeof tr.updateRecordingTitle === "function") {
          tr.updateRecordingTitle(true);
          syncedRecs++;
        }
      }
      log(`✓ Updated ${updatedTracks} track title(s) (${syncedRecs} synced to exclusive recordings)`);
    }

    // 4. Edit Note (never auto-submit!)
    if (pl.edit_note) {
      if (re.rootField && typeof re.rootField.editNote === "function") {
        re.rootField.editNote(pl.edit_note);
      } else {
        const ta = document.querySelector("#edit-note-text, textarea[name='edit_note']");
        if (ta) {
          ta.value = pl.edit_note;
          ta.dispatchEvent(new Event("input", { bubbles: true }));
        }
      }
    }

    log("Done staging! Review the Release Editor tabs and click 'Enter Edit' when ready.");
  }

  // -------------------------------------------------------------------
  // Action 2: Work Create — Select Work Type Label & Guide Queue
  // -------------------------------------------------------------------
  function applyWorkCreateHints(job, log) {
    const steps = (job.payload && job.payload.steps) || [];
    const pending = steps.find((s) => s.status === "pending");
    if (!pending) return;

    // Select Work Type by human display name (avoids fragile numeric work_type IDs)
    if (pending.work_type) {
      const sel = document.querySelector("select[name='edit-work.type_id'], select#id-edit-work\\.type_id");
      if (sel) {
        const want = pending.work_type.trim().toLowerCase();
        for (const opt of sel.options) {
          if (opt.text.trim().toLowerCase() === want) {
            sel.value = opt.value;
            sel.dispatchEvent(new Event("change", { bubbles: true }));
            log(`✓ Selected Work Type: ${opt.text.trim()}`);
            break;
          }
        }
      }
    }
  }

  // -------------------------------------------------------------------
  // Action 3: Parent Work Edit — Link & Order Child Parts (linkTypeID parts, 1..N)
  // -------------------------------------------------------------------
  async function applyWorkPartsLinkJob(job, log) {
    const re = win.MB && win.MB.relationshipEditor;
    if (!re || typeof re.dispatch !== "function" || !re.state || !re.state.entity) {
      log("MB.relationshipEditor not ready on this Work edit page.", true);
      return;
    }
    const parentEntity = re.state.entity;
    const linkTypeID = resolveLinkTypeId("parts", 281);
    if (!linkTypeID) {
      log("Could not resolve 'parts' relationship linkTypeID.", true);
      return;
    }

    const parts = (job.payload && job.payload.parts) || [];
    let staged = 0;
    for (const part of parts) {
      if (!part.mbid) continue;
      try {
        const childEntity = await fetchMbEntity(part.mbid);
        const attrTree = buildAttributeTree(part.attribute ? [part.attribute] : ["movement"]);
        const relId =
          typeof re.getRelationshipStateId === "function"
            ? re.getRelationshipStateId()
            : -(Date.now() + staged);

        re.dispatch({
          type: "update-relationship-state",
          sourceEntity: parentEntity,
          batchSelectionCount: null,
          creditsToChangeForSource: "",
          creditsToChangeForTarget: "",
          oldRelationshipState: null,
          newRelationshipState: {
            _lineage: [],
            _original: null,
            _status: 1, // REL_STATUS_ADD
            attributes: attrTree,
            begin_date: null,
            editsPending: false,
            end_date: null,
            ended: false,
            entity0: parentEntity,
            entity0_credit: "",
            entity1: childEntity,
            entity1_credit: "",
            id: relId,
            linkOrder: Number(part.order || staged + 1),
            linkTypeID,
          },
        });
        staged++;
        log(`✓ Staged part #${part.order || staged}: ${childEntity.name}`);
      } catch (err) {
        log(`Failed staging part ${part.mbid}: ${err.message}`, true);
      }
    }

    if (job.payload && job.payload.edit_note) {
      const ta = document.querySelector("textarea[name='edit-work.edit_note'], #id-edit-work\\.edit_note");
      if (ta && !ta.value) {
        ta.value = job.payload.edit_note;
        ta.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }
    log(`Staged ${staged} ordered part(s). Review the Relationship table and click 'Enter Edit'.`);
  }

  // -------------------------------------------------------------------
  // Action 4: Release Relationship Editor — Recording -> Work & Performance Credits
  // -------------------------------------------------------------------
  async function applyReleaseRelationshipsJob(job, log) {
    const re = win.MB && win.MB.relationshipEditor;
    if (!re || typeof re.dispatch !== "function" || !re.state || !re.state.entity) {
      log("MB.relationshipEditor not ready on this Release Relationships page.", true);
      return;
    }

    // Index all loaded recordings on the page by MBID AND by (disc, track_position)
    const recByMbid = new Map();
    const recByDiscPos = new Map();
    const mediums = re.state.entity.mediums || [];
    for (let mIdx = 0; mIdx < mediums.length; mIdx++) {
      const med = mediums[mIdx];
      const discNum = Number(med.position || mIdx + 1);
      for (let tIdx = 0; tIdx < (med.tracks || []).length; tIdx++) {
        const tr = med.tracks[tIdx];
        const rec = tr && tr.recording;
        if (!rec) continue;
        if (rec.gid) recByMbid.set(rec.gid.toLowerCase(), rec);
        recByDiscPos.set(`${discNum}:${Number(tr.position || tIdx + 1)}`, rec);
      }
    }

    const items = (job.payload && job.payload.items) || [];
    let staged = 0;
    let skipped = 0;

    for (const item of items) {
      const rec =
        (item.recording_mbid && recByMbid.get(String(item.recording_mbid).toLowerCase())) ||
        recByDiscPos.get(`${Number(item.disc || 1)}:${Number(item.track_position || 1)}`);
      if (!rec) {
        skipped++;
        log(`⚠ Could not find recording for Disc ${item.disc} Track ${item.track_position}`, true);
        continue;
      }

      const roleKey = item.role || "performance";
      const linkTypeID = resolveLinkTypeId(roleKey);
      if (!linkTypeID) {
        skipped++;
        log(`⚠ Unknown linkTypeID for role '${roleKey}'`, true);
        continue;
      }

      try {
        const targetEntity = await fetchMbEntity(item.target_mbid);
        // Entity order in MusicBrainz schema is alphabetical by entity type:
        // artist-recording (artist=0, recording=1)
        // place-recording  (place=0, recording=1)
        // recording-work   (recording=0, work=1)
        const targetType = targetEntity.entityType;
        const targetIsEntity0 = targetType < "recording";
        const entity0 = targetIsEntity0 ? targetEntity : rec;
        const entity1 = targetIsEntity0 ? rec : targetEntity;

        const dateObj = item.date ? parseIsoDateObj(item.date) : null;
        const hasDate = Boolean(dateObj && dateObj.year);
        const attrTree = buildAttributeTree(item.attributes || []);
        const relId =
          typeof re.getRelationshipStateId === "function"
            ? re.getRelationshipStateId()
            : -(Date.now() + staged);

        re.dispatch({
          type: "update-relationship-state",
          sourceEntity: rec,
          batchSelectionCount: null,
          creditsToChangeForSource: "",
          creditsToChangeForTarget: "",
          oldRelationshipState: null,
          newRelationshipState: {
            _lineage: [],
            _original: null,
            _status: 1,
            attributes: attrTree,
            begin_date: hasDate ? dateObj : null,
            editsPending: false,
            end_date: hasDate ? dateObj : null,
            ended: hasDate,
            entity0,
            entity0_credit: "",
            entity1,
            entity1_credit: "",
            id: relId,
            linkOrder: 0,
            linkTypeID,
          },
        });
        staged++;
      } catch (err) {
        skipped++;
        log(`Failed staging ${roleKey} -> ${item.target_mbid}: ${err.message}`, true);
      }
    }

    if (job.payload && job.payload.edit_note) {
      const ta = document.querySelector("#edit-note-text, textarea.edit-note");
      if (ta && !ta.value) {
        ta.value = job.payload.edit_note;
        ta.dispatchEvent(new Event("input", { bubbles: true }));
      }
    }

    log(`✓ Staged ${staged} relationship(s) (${skipped} skipped). Review changes and click 'Enter Edit'!`);
  }

  // -------------------------------------------------------------------
  // Floating HUD UI
  // -------------------------------------------------------------------
  function mountHud() {
    const page = detectPage();
    if (page.kind === "other") return;

    const hud = document.createElement("div");
    hud.id = "mb-workbench-hud";
    hud.style.cssText = [
      "position:fixed",
      "right:16px",
      "bottom:16px",
      "width:340px",
      "max-height:70vh",
      "overflow:auto",
      "z-index:99999",
      "background:#18191c",
      "color:#ededef",
      "border:1px solid #3a3e47",
      "border-radius:10px",
      "box-shadow:0 10px 28px rgba(0,0,0,0.35)",
      "font-family:-apple-system,BlinkMacSystemFont,Inter,Segoe UI,Roboto,sans-serif",
      "font-size:12.5px",
      "line-height:1.45",
      "padding:12px 14px",
    ].join(";");

    hud.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px;">
        <strong style="font-size:13px;">MB Workbench Bridge</strong>
        <div style="display:flex;gap:6px;">
          <a href="${WORKBENCH_URL}" target="_blank" style="color:#60a5fa;text-decoration:none;font-size:11.5px;">Open UI ↗</a>
          <button id="mbwb-refresh" style="background:#2a2d33;color:#ededef;border:none;border-radius:4px;padding:2px 7px;cursor:pointer;font-size:11px;">↻</button>
          <button id="mbwb-close" style="background:transparent;color:#a0a3ad;border:none;cursor:pointer;font-size:13px;">×</button>
        </div>
      </div>
      <div id="mbwb-body" style="color:#a0a3ad;">Checking local workbench…</div>
      <div id="mbwb-log" style="margin-top:8px;font-family:ui-monospace,monospace;font-size:11px;color:#a0a3ad;white-space:pre-wrap;"></div>
    `;
    document.body.appendChild(hud);

    const bodyEl = hud.querySelector("#mbwb-body");
    const logEl = hud.querySelector("#mbwb-log");
    hud.querySelector("#mbwb-close").addEventListener("click", () => hud.remove());

    function log(msg, isErr) {
      const line = document.createElement("div");
      line.style.color = isErr ? "#f87171" : "#4ade80";
      line.textContent = msg;
      logEl.appendChild(line);
    }

    function mkBtn(text, onClick, primary) {
      const b = document.createElement("button");
      b.textContent = text;
      b.style.cssText = [
        "display:block",
        "width:100%",
        "margin-top:6px",
        "padding:7px 10px",
        "border-radius:6px",
        "border:1px solid " + (primary ? "#60a5fa" : "#3a3e47"),
        "background:" + (primary ? "#1d4ed8" : "#26282e"),
        "color:#fff",
        "font-weight:600",
        "font-size:12px",
        "cursor:pointer",
        "text-align:left",
      ].join(";");
      b.addEventListener("click", onClick);
      return b;
    }

    async function refresh() {
      bodyEl.innerHTML = "Connecting to local MB Workbench…";
      logEl.innerHTML = "";
      try {
        const res = await wbRequest("GET", "/api/bridge/jobs?active=1");
        const jobs = res.jobs || [];
        bodyEl.innerHTML = "";

        if (page.kind === "release_edit" || page.kind === "release_add") {
          const matching = jobs.filter(
            (j) =>
              j.job_type === "release_edit" &&
              (!page.mbid || !j.target_mbid || j.target_mbid.toLowerCase() === page.mbid)
          );
          if (!matching.length) {
            bodyEl.textContent = "No active Release Edit job queued for this release.";
          } else {
            const job = matching[0];
            const info = document.createElement("div");
            info.textContent = `${job.title} (${(job.payload.labels || []).length} label(s), ${(job.payload.track_edits || []).length} track edit(s))`;
            bodyEl.appendChild(info);
            bodyEl.appendChild(
              mkBtn("1. Bind Label MBIDs + Apply Track Titles", () => applyReleaseEditJob(job, log), true)
            );
            bodyEl.appendChild(
              mkBtn("Mark Job Completed", async () => {
                await wbRequest("POST", `/api/bridge/jobs/${job.job_id}/status`, { status: "completed" });
                log("✓ Job marked completed.");
                refresh();
              })
            );
          }
        } else if (page.kind === "work_create") {
          const wjob = jobs.find((j) => j.job_type === "work_part_queue");
          if (!wjob) {
            bodyEl.textContent = "No active Work:Part create queue.";
          } else {
            const steps = wjob.payload.steps || [];
            const done = steps.filter((s) => s.status !== "pending").length;
            const cur = steps.find((s) => s.status === "pending");
            const info = document.createElement("div");
            info.innerHTML = `<strong>${wjob.title}</strong><br/>Progress: ${done}/${steps.length}` +
              (cur ? `<br/>Current: <code>${cur.role}</code> — ${cur.title}` : "<br/>All works created!");
            bodyEl.appendChild(info);
            if (cur) {
              applyWorkCreateHints(wjob, log);
              const tip = document.createElement("div");
              tip.style.cssText = "margin-top:6px;color:#fbbf24;font-size:11.5px;";
              tip.textContent = "Review fields & click 'Enter Edit'. On redirect, MB Workbench will capture the new MBID automatically.";
              bodyEl.appendChild(tip);
            }
          }
        } else if (page.kind === "work_view") {
          const wjob = jobs.find((j) => j.job_type === "work_part_queue");
          const h1 = (document.querySelector("h1 a, .workheader h1")?.textContent || "").trim();
          const cameFromCreate = /\/work\/create/.test(document.referrer || "");
          const doCapture = async () => {
            try {
              const cap = await wbRequest("POST", "/api/bridge/capture", {
                entity_type: "work",
                mbid: page.mbid,
                title: h1,
                job_id: wjob ? wjob.job_id : null,
              });
              log(`✓ Captured Work MBID: ${page.mbid}`);
              if (cap.next_step && cap.next_step.seed_url) {
                bodyEl.appendChild(
                  mkBtn(`Next: Create ${cap.next_step.title} →`, () => {
                    location.href = cap.next_step.seed_url;
                  }, true)
                );
              } else if (cap.job && cap.job.payload && cap.job.payload.parent_mbid) {
                log("All works in queue have MBIDs! Ready to link & order parts.");
                bodyEl.appendChild(
                  mkBtn("Open Parent Work to Link & Order Parts →", () => {
                    location.href = `https://musicbrainz.org/work/${cap.job.payload.parent_mbid}/edit`;
                  }, true)
                );
              }
            } catch (err) {
              log(`Capture failed: ${err.message}`, true);
            }
          };

          if (wjob) {
            const info = document.createElement("div");
            info.textContent = `Active Queue: ${wjob.title}`;
            bodyEl.appendChild(info);
            if (cameFromCreate) {
              await doCapture();
            } else {
              bodyEl.appendChild(mkBtn(`Capture Work MBID (${page.mbid.slice(0, 8)}…)`, doCapture, true));
            }
          } else {
            bodyEl.textContent = `Work page (${page.mbid.slice(0, 8)}…) — no active queue.`;
          }
        } else if (page.kind === "work_edit") {
          const linkJob = jobs.find(
            (j) =>
              j.job_type === "work_parts_link" &&
              (!j.target_mbid || j.target_mbid.toLowerCase() === page.mbid)
          );
          if (!linkJob) {
            bodyEl.textContent = "No active 'Link & Order Parts' job for this Work.";
          } else {
            const info = document.createElement("div");
            info.textContent = `${linkJob.title} (${(linkJob.payload.parts || []).length} parts)`;
            bodyEl.appendChild(info);
            bodyEl.appendChild(
              mkBtn("Stage All Ordered Child Parts (1..N)", () => applyWorkPartsLinkJob(linkJob, log), true)
            );
            bodyEl.appendChild(
              mkBtn("Mark Job Completed", async () => {
                await wbRequest("POST", `/api/bridge/jobs/${linkJob.job_id}/status`, { status: "completed" });
                log("✓ Job marked completed.");
                refresh();
              })
            );
          }
        } else if (page.kind === "release_rels") {
          const relJob = jobs.find(
            (j) =>
              j.job_type === "release_relationships" &&
              (!j.target_mbid || j.target_mbid.toLowerCase() === page.mbid)
          );
          if (!relJob) {
            bodyEl.textContent = "No active Release Relationships job for this release.";
          } else {
            const info = document.createElement("div");
            info.textContent = `${relJob.title} (${(relJob.payload.items || []).length} relationship(s))`;
            bodyEl.appendChild(info);
            bodyEl.appendChild(
              mkBtn("Stage All Work & Performance Relationships", () => applyReleaseRelationshipsJob(relJob, log), true)
            );
            bodyEl.appendChild(
              mkBtn("Mark Job Completed", async () => {
                await wbRequest("POST", `/api/bridge/jobs/${relJob.job_id}/status`, { status: "completed" });
                log("✓ Job marked completed.");
                refresh();
              })
            );
          }
        } else if (page.kind === "label_view") {
          const ljob = jobs.find((j) => j.job_type === "label_create_capture");
          const h1 = (document.querySelector("h1 a, .labelheader h1")?.textContent || "").trim();
          const cameFromCreate = /\/label\/create/.test(document.referrer || "");
          const doCap = async () => {
            await wbRequest("POST", "/api/bridge/capture", {
              entity_type: "label",
              mbid: page.mbid,
              title: h1,
              job_id: ljob ? ljob.job_id : null,
            });
            log(`✓ Captured Label MBID ${page.mbid} back into Release Draft & cache!`);
          };
          if (ljob && cameFromCreate) {
            await doCap();
          } else if (ljob) {
            bodyEl.appendChild(mkBtn(`Capture Label MBID (${h1 || page.mbid.slice(0, 8)})`, doCap, true));
          } else {
            bodyEl.appendChild(
              mkBtn(`Save Label "${h1}" to Workbench Cache`, async () => {
                await wbRequest("POST", "/api/entities/remember", {
                  kind: "label",
                  name: h1,
                  mbid: page.mbid,
                });
                log(`✓ Cached ${h1} (${page.mbid})`);
              })
            );
          }
        } else if (page.kind === "label_create") {
          const ljob = jobs.find((j) => j.job_type === "label_create_capture");
          bodyEl.textContent = ljob
            ? `Active job: ${ljob.title}. Submit the label and MB Workbench will capture its MBID automatically.`
            : "MB Workbench connected — create a label to capture its MBID.";
        }
      } catch (err) {
        bodyEl.innerHTML = `<span style="color:#a0a3ad;">Local Workbench offline (${WORKBENCH_URL})</span>`;
      }
    }

    hud.querySelector("#mbwb-refresh").addEventListener("click", refresh);
    refresh();
  }

  mountHud();
})();
