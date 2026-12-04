(function () {
/* foreman Review page: the shared app selection, the probe controls, the
   capture gallery and the sticky decision panel. Review is where probe
   output is consumed, so it owns the probe button, the status chip and the
   inline answer card a parked probe mounts under the action line: the card
   is a single cached node whose transcript repaints on a tick while its
   controls are rebuilt only when the waiting identity changes, so typed
   answers survive polls, and only an explicit click ever replies. A tick
   keeps the selected capture, its shot position and any typed note: only a
   changed capture list repaints the chrome, and a new capture of the same
   app never yanks the view. Review has no All chip: while the shared
   selection is still All it takes the newest capture's app, so the choice
   follows back to Queue and Runs. Older captures of the selected app sit
   behind a collapsed disclosure with a Latest control back. Decisions post
   kind + note and advance to the next visible shot. */
"use strict";

state.review.items = [];
state.review.runs = [];
state.review.repos = [];
state.review.runsSig = null;
state.review.chipsSig = "";
state.review.earlierSig = "";
state.review.loaded = null;
state.review.selecting = null;
state.review.deciding = false;
state.review.probe = null;
state.review.probes = [];
state.review.obs = {};
state.review.obsPending = {};
state.review.inline = {};
state.review.inlineId = {};
state.review.inlineTimer = null;
state.review.inlinePending = {};
state.review.probing = false;
state.review.mode = "light";
state.review.shotModes = {};

/* Unique ids for the generated answer fields: two parked probes may render
   the same field key, and ids must not collide across their cards. */
let inlineFieldSeq = 0;

/* ---- helpers ----------------------------------------------------------- */

/* A guarded fetch: one dead endpoint degrades one value, never the tick. */
async function reviewFetch(url) {
  try { return await fetchJSON(url); } catch (e) { return null; }
}

/* The selected index: always a number inside the visible items, even before
   the first load or after the item set shrinks. */
function clampReviewPos(n, len) {
  n = Number(n) || 0;
  return Math.min(Math.max(0, n), Math.max(0, len - 1));
}

/* The newest probe for one app; ids sort by their timestamp suffix. */
function newestProbe(probes, app) {
  let cur = null;
  (probes || []).forEach((p) => {
    if (p.app !== app) return;
    if (!cur || p.id > cur.id) cur = p;
  });
  return cur;
}

/* The chip colour for a probe status. */
function probeChipClass(status) {
  if (status === "done") return "ok";
  if (status === "failed") return "bad";
  if (status === "parked") return "warn";
  if (status === "running") return "run";
  return "dim";
}

/* A probe that just finished: the capture list is read once more right away
   so its fresh bundle shows in the gallery instead of waiting out the tick.
   A first sighting counts too, so an app switch or a reload cannot miss the
   capture that landed between ticks. */
function probeFinished(p, was) {
  if (!p || (p.status !== "done" && p.status !== "failed")) return false;
  return !was || was.id !== p.id || was.status !== p.status;
}

/* The screen a shot belongs to, for the catalog. Probe bundles put every
   shot under the one route "Probe", so the filename's label is the identity:
   strip the capture-order prefix, the light/dark suffix and the extension. */
function screenKey(it) {
  return String((it && it.name) || "")
    .replace(/\.png$/, "")
    .replace(/^\d+-/, "")
    .replace(/-(light|dark)$/, "");
}

/* What the gallery and the panel show: the toggle decides whether unchanged
   shots are part of the item set, and `one per screen` collapses repeated
   visits to one representative so the catalog stays a map, not a contact
   sheet of every step. */
function visible() {
  const items = state.review.items || [];
  let out = state.review.showUnchanged
    ? items : items.filter((i) => i.changed || i.removed);
  // A paired shot has a light and a dark counterpart. In the gallery, show
  // only the one matching the global mode, so a state is not listed twice
  // with an identical thumbnail. Unpaired (old) shots always show.
  out = out.filter((i) => !hasPair(i)
    || i.name.endsWith("-" + state.review.mode + ".png"));
  if (state.review.screensOnly) {
    const seen = new Map();
    const kept = [];
    out.forEach((i) => {
      const key = screenKey(i);
      if (!seen.has(key)) {
        seen.set(key, kept.length);
        kept.push(i);
        return;
      }
      // A changed or removed visit wins over an unchanged one, so the map
      // still points at what moved; otherwise the first visit stands.
      const at = seen.get(key);
      const first = kept[at];
      if ((i.changed || i.removed) && !(first.changed || first.removed)) {
        kept[at] = i;
      }
    });
    out = kept;
  }
  return out;
}

/* A removed shot only exists in the previous bundle of the same app.
   Dual-mode bundles name shots NNNN-label-light.png / NNNN-label-dark.png;
   the per-shot override (if set) wins, else the global mode picks which
   suffix to request. Old bundles without the suffix pass through unchanged. */
function shotUrl(it) {
  const runId = it.removed && state.review.prevRunId
    ? state.review.prevRunId : state.review.runId;
  let name = it.name;
  const mode = state.review.shotModes[it.shot_id + ":mode"] || state.review.mode;
  if (hasPair(it)) {
    if (name.endsWith("-light.png")) {
      name = name.slice(0, -"-light.png".length) + "-" + mode + ".png";
    } else if (name.endsWith("-dark.png")) {
      name = name.slice(0, -"-dark.png".length) + "-" + mode + ".png";
    }
  }
  return "/api/runs/" + encodeURIComponent(runId) + "/shots/"
    + encodeURIComponent(name);
}

/* The app's captures, newest first. The run list arrives name-sorted, so it
   is sorted here by start time (the run id breaks a tie). */
function appCaptures() {
  if (state.app === "All") return [];
  return (state.review.runs || [])
    .filter((r) => r.app === state.app)
    .sort((a, b) => String(a.started).localeCompare(String(b.started))
      || String(a.run_id).localeCompare(String(b.run_id)))
    .reverse();
}

/* Review needs one app: while the shared selection is still All it takes
   the newest capture's app, so the choice follows back to Queue and Runs.
   With no captures at all there is nothing to pick. */
function resolveApp() {
  if (state.app !== "All") return;
  const runs = state.review.runs || [];
  if (!runs.length) return;
  const newest = runs.slice().sort((a, b) =>
    String(a.started).localeCompare(String(b.started))
    || String(a.run_id).localeCompare(String(b.run_id))).pop();
  if (newest.app) state.app = newest.app;
}

/* ---- the mode toggle ---------------------------------------------------- */

/* Flip every screenshot between light and dark. Only shots with a
   -light/-dark pair change; old single-mode shots pass through. */
function setMode(mode) {
  state.review.mode = mode;
  ["mode-toggle", "panel-mode-toggle"].forEach((id) => {
    const btn = $(id);
    if (btn) btn.textContent = "Mode: " + mode;
  });
  render();
}

/* Per-shot mode override: null means "follow the global mode". */
function shotModeKey(it) {
  return it.shot_id + ":mode";
}

function hasPair(it) {
  if (!it) return false;
  const other = it.name.endsWith("-light.png")
    ? it.name.slice(0, -"-light.png".length) + "-dark.png"
    : (it.name.endsWith("-dark.png")
      ? it.name.slice(0, -"-dark.png".length) + "-light.png"
      : null);
  if (!other) return false;
  const items = state.review.items || [];
  return items.some((i) => i.name === other);
}

function currentShotMode(it) {
  return state.review.shotModes[shotModeKey(it)] || state.review.mode;
}

/* Toggle a single shot between light and dark. */
function toggleShotMode() {
  const items = visible();
  const item = items[state.review.pos];
  if (!item || !hasPair(item)) return;
  const key = shotModeKey(item);
  const cur = currentShotMode(item);
  state.review.shotModes[key] = cur === "light" ? "dark" : "light";
  render();
}

/* Open a side-by-side modal showing both modes of the current shot. */
function showSideBySide() {
  const items = visible();
  const item = items[state.review.pos];
  if (!item || !hasPair(item)) return;
  const runId = item.removed && state.review.prevRunId
    ? state.review.prevRunId : state.review.runId;
  if (!runId) return;

  let base = item.name;
  let lightName = item.name;
  let darkName = item.name;
  if (base.endsWith("-light.png")) {
    base = base.slice(0, -"-light.png".length);
    lightName = base + "-light.png";
    darkName = base + "-dark.png";
  } else if (base.endsWith("-dark.png")) {
    base = base.slice(0, -"-dark.png".length);
    lightName = base + "-light.png";
    darkName = base + "-dark.png";
  } else {
    /* Old single-mode shot: show it twice */
    lightName = darkName = base;
  }

  const prefix = "/api/runs/" + encodeURIComponent(runId) + "/shots/";
  const overlay = el("div", "sbs-overlay");
  const box = el("div", "sbs-box");
  const close = el("button", "btn secondary sbs-close", "Close");
  const imgLight = el("img", "sbs-img");
  imgLight.src = prefix + encodeURIComponent(lightName);
  imgLight.alt = "light mode — click to use";
  const imgDark = el("img", "sbs-img");
  imgDark.src = prefix + encodeURIComponent(darkName);
  imgDark.alt = "dark mode — click to use";
  imgLight.classList.add("sbs-pick");
  imgDark.classList.add("sbs-pick");
  imgLight.addEventListener("click", () => {
    state.review.shotModes[item.shot_id + ":mode"] = "light";
    render();
    closeModal();
  });
  imgDark.addEventListener("click", () => {
    state.review.shotModes[item.shot_id + ":mode"] = "dark";
    render();
    closeModal();
  });
  box.appendChild(imgLight);
  box.appendChild(imgDark);
  box.appendChild(close);
  overlay.appendChild(box);
  document.body.appendChild(overlay);

  function closeModal() {
    overlay.remove();
    document.removeEventListener("keydown", onKey);
  }
  function onKey(e) {
    if (e.key === "Escape") closeModal();
  }
  close.addEventListener("click", closeModal);
  overlay.addEventListener("click", (e) => { if (e.target === overlay) closeModal(); });
  document.addEventListener("keydown", onKey);
}

/* ---- the header -------------------------------------------------------- */

/* Review's chips: one per registry app and never an All chip. An app with
   captures but no longer registered still gets one, so its captures stay
   reachable. */
function reviewApps() {
  const apps = (state.review.repos || []).slice();
  (state.review.runs || []).forEach((r) => {
    if (r.app && apps.indexOf(r.app) < 0) apps.push(r.app);
  });
  return apps;
}

function renderChips() {
  const apps = reviewApps();
  const sig = state.app + "|" + apps.join(",");
  if (sig === state.review.chipsSig) return;
  state.review.chipsSig = sig;
  const box = $("review-apps");
  box.textContent = "";
  apps.forEach((app) => {
    const cls = state.app === app ? "app on" : "app";
    const b = el("button", cls, app);
    b.type = "button";
    b.setAttribute("data-app", app);
    box.appendChild(b);
  });
}

/* The chip names the newest probe of the selected app and, once its bundle
   has been read, how many observations it wrote. No probe yet -- or the
   shared All selection, where no single app owns one: no chip. */
function renderProbeStatus(p) {
  const chip = $("review-probe-status");
  if (!p || state.app === "All") {
    chip.hidden = true;
    chip.textContent = "";
    return;
  }
  let text = "last probe: " + p.status;
  if (p.started) text += " · " + localTime(p.started);
  const n = state.review.obs[p.bundle];
  if (p.status === "done" && typeof n === "number")
    text += " · " + n + " observation" + (n === 1 ? "" : "s");
  chip.textContent = text;
  chip.className = "chip " + probeChipClass(p.status);
  chip.title = p.note || "";
  chip.hidden = false;
}

/* Probe needs one app: while All is selected it is disabled with the
   reason, and an in-flight start owns its button. The probe-all button
   is always enabled. */
function renderProbe() {
  const btn = $("review-probe");
  if (btn && !state.review.probing) {
    const app = state.app === "All" ? "" : state.app;
    btn.disabled = !app;
    btn.title = app ? "Probe the app on the handset (p)" : "choose an app";
  }
  const allBtn = $("review-probe-all");
  if (allBtn) {
    allBtn.disabled = state.review.probingAll;
    allBtn.title = "Probe every app on the handset, one at a time (P)";
  }
}

/* The older captures of the selected app behind a collapsed disclosure
   (source + local start time). Choosing one loads its shots; the Latest
   control returns to the newest. */
function renderEarlier(captures) {
  const earlier = captures.slice(1);
  const box = $("review-earlier");
  const head = $("review-earlier-head");
  const list = $("review-earlier-list");
  if (!captures.length || !earlier.length) {
    box.hidden = true;
    head.textContent = "earlier captures (0)";
    list.textContent = "";
    state.review.earlierSig = "";
    return;
  }
  box.hidden = false;
  head.textContent = "earlier captures (" + earlier.length + ")";
  const sig = earlier.map((r) => r.run_id + ":" + r.source + ":"
    + r.started).join("|");
  if (sig !== state.review.earlierSig) {
    state.review.earlierSig = sig;
    list.textContent = "";
    earlier.forEach((r) => {
      const b = el("button", "cap-item",
        r.source + " · " + localTime(r.started));
      b.type = "button";
      b.dataset.run = r.run_id;
      list.appendChild(b);
    });
  }
  Array.from(list.querySelectorAll("button[data-run]")).forEach((b) => {
    b.classList.toggle("on", b.dataset.run === state.review.runId);
  });
}

/* The Latest control appears while an older capture is selected. */
function renderLatest(captures) {
  const btn = $("review-latest");
  const latest = captures[0] || null;
  btn.hidden = !latest || state.review.runId === latest.run_id;
}

/* The header chrome: chips, disclosure, Latest and the page-level empty
   state. A tick that only changed the capture list repaints this and
   nothing else, so a typed note in the panel survives. */
function renderChrome() {
  const runs = state.review.runs || [];
  const captures = appCaptures();
  renderChips();
  renderEarlier(captures);
  renderLatest(captures);
  const empty = $("review-empty");
  if (!runs.length) {
    empty.hidden = false;
    empty.textContent = "No captures yet — Probe device above.";
    $("review-grid").hidden = true;
  } else {
    empty.hidden = true;
    empty.textContent = "";
    $("review-grid").hidden = false;
  }
}

/* ---- the gallery, the shot and the panel ------------------------------- */

/* Numbered thumbnails with their state badge and a subtle dot while
   undecided. A removed shot's thumbnail loads from the previous run, the
   same URL the large image uses. Text is escaped, never trusted as markup. */
function renderGallery(items) {
  const box = $("gallery");
  box.innerHTML = items.map((it, n) => {
    const d = it.decision;
    const stateText = d ? d.kind
      : (it.removed ? "removed"
        : (it.changed ? "changed" : "unchanged"));
    const cls = "gshot" + (n === state.review.pos ? " on" : "")
      + (it.removed ? " removed" : "")
      + (d ? " decided " + esc(d.kind) : " undecided");
    return '<button class="' + cls.trim() + '" type="button" data-i="' + n
      + '" title="' + esc(it.name) + '" aria-label="shot ' + (n + 1)
      + " of " + items.length + ": " + esc(it.name) + " — "
      + esc(stateText) + '"'
      + (n === state.review.pos ? ' aria-current="true"' : "") + ">"
      + '<img src="' + esc(shotUrl(it)) + '" alt="">'
      + '<span class="gmeta"><span class="gi">' + (n + 1)
      + '</span><span class="gs">' + esc(stateText) + "</span></span>"
      + (d ? "" : '<span class="gdot" aria-hidden="true"></span>')
      + "</button>";
  }).join("");
}

/* The empty and failure lines live apart from the action line: a tick may
   write them, and it must never touch the human's `#status`. */
function showEmpty(text, bad) {
  const n = $("panel-empty");
  n.textContent = text || "";
  n.className = "empty" + (bad ? " err" : "");
  n.hidden = !text;
}

/* The panel's observation block exists only when the bundle carries one. */
function setObservation(note) {
  const node = $("shot-note");
  node.textContent = "";
  if (!note) {
    node.hidden = true;
    return;
  }
  node.appendChild(el("b", "", "Probe observation:"));
  node.appendChild(document.createTextNode(" " + note));
  node.hidden = false;
}

/* Hide the per-shot mode controls for old bundles or unpaired shots,
   matching the "no toggle for unpaired" rule in the spec. */
function syncShotControls(item) {
  const paired = !!item && hasPair(item);
  const t = $("shot-mode-toggle");
  const s = $("side-by-side");
  if (t) t.hidden = !paired;
  if (s) s.hidden = !paired;
}

/* The large shot, the gallery badge and the panel state for the selected
   visible item; an empty item set names the next step instead. */
function renderPanel() {
  if (!(state.review.runs || []).length) return;   // page-level empty state
  const captures = appCaptures();
  const items = visible();
  state.review.pos = clampReviewPos(state.review.pos, items.length);
  const item = items[state.review.pos];
  $("progress").textContent = items.length
    ? (state.review.pos + 1) + " / " + items.length
    : "nothing to review";
  renderGallery(items);
  renderHint();
  if (!item) {
    $("img").removeAttribute("src");
    $("cap").textContent = "";
    $("route").textContent = "";
    setObservation("");
    $("status").textContent = "";
    $("status").className = "status-line";
    $("note").value = "";
    showEmpty(!captures.length
      ? "No captures for " + state.app + " yet — Probe device above."
      : "Done. Nothing left that changed.");
    return;
  }
  showEmpty("");
  syncShotControls(item);
  $("img").src = shotUrl(item);
  $("img").alt = item.name;
  $("cap").textContent = item.name;
  const tag = item.removed ? "removed"
    : (item.changed ? "changed" : "unchanged");
  $("route").textContent = item.route + "  ·  " + tag;
  setObservation(item.note);
  const d = item.decision;
  $("status").textContent = d
    ? "decided: " + d.kind + " — " + (d.note || "(no note)")
    : "not decided";
  $("status").className = "status-line" + (d ? " ok" : "");
  $("note").value = d ? d.note : "";
}

function render() {
  renderChrome();
  renderPanel();
}

function movePos(delta) {
  const items = visible();
  if (!items.length) return;
  state.review.pos = clampReviewPos(state.review.pos + delta, items.length);
  render();
}

/* The consequence hint names the shared selection's app once there is one. */
function renderHint() {
  const app = state.app === "All" ? "" : state.app;
  $("review-keys").textContent =
    "Confirm adds a task to " + (app ? app + "'s" : "the app's")
    + " queue after you Sync; Suggestion appears in Proposals for approval. "
    + "j/k prev/next; x/d/f/g decide; m toggles this shot's mode; "
    + "M toggles all; p probes the selected app; P probes all apps "
    + "(leave the note box first).";
}

/* ---- captures and the registry ----------------------------------------- */

/* The run list's signature: a tick repaints the chrome only when the
   capture list changed, so a refresh cannot reset the shot position, the
   selected capture or a typed note. */
function reviewSig(runs) {
  return runs.map((r) => r.run_id + ":" + r.app + ":" + r.source + ":"
    + r.started).join("|");
}

/* One read of the probe's bundle, cached per bundle: the count is the number
   of per-state observations the agent wrote. A failed read leaves the chip
   saying `done`; the next tick retries. */
async function probeObservations(p) {
  if (state.review.obsPending[p.bundle]) return;
  state.review.obsPending[p.bundle] = true;
  try {
    const d = await fetchJSON("/api/runs/" + encodeURIComponent(p.bundle));
    state.review.obs[p.bundle] =
      ((d && d.items) || []).filter((it) => it.note).length;
  } catch (e) {
    /* the chip stays `done` without a count; the next tick retries */
  } finally {
    delete state.review.obsPending[p.bundle];
  }
}

/* The done chip gains its observation count once the probe's bundle has
   been read; selecting an app refreshes it at once instead of waiting out
   the tick. A failed read leaves the chip saying `done`. */
async function refreshProbeDetail() {
  const p = state.review.probe;
  if (p && p.status === "done" && p.bundle
      && state.review.obs[p.bundle] == null)
    await probeObservations(p);
  if (state.review.probe === p) renderProbeStatus(p);
}

/* Keep the capture being reviewed when the refresh still lists it: a probe
   finishing must not yank the gallery out from under the human, nor reset
   their shot position and typed note with a fresh selectRun. */
async function loadReview() {
  const [runs, probes] = await Promise.all([
    reviewFetch("/api/runs"), reviewFetch("/api/probes"),
  ]);
  if (!Array.isArray(runs)) return;   // a failed tick keeps the page
  const sig = reviewSig(runs);
  const fresh = sig !== state.review.runsSig;
  state.review.runs = runs;
  state.review.runsSig = sig;
  if (probes) {
    state.review.repos = probes.repos || state.review.repos || [];
    state.review.probes = probes.probes || [];
  }
  resolveApp();
  const was = state.review.probe;
  const p = newestProbe(state.review.probes, state.app);
  state.review.probe = p;
  renderProbeStatus(p);
  renderProbe();
  await refreshProbeDetail();
  // A probe that just finished names a bundle the parallel /api/runs read may
  // have missed; load again now so the gallery carries it without waiting out
  // the idle tick. The second pass sees the terminal status already recorded
  // and stops, so this fires at most once per finish. Repaint the chrome
  // first: the re-read updates runsSig, so its own pass sees fresh=false and
  // would otherwise leave Latest and the earlier-captures disclosure stale
  // (chrome only -- the panel and a typed note stay put).
  if (probeFinished(p, was) && !inlineBusy()) {
    renderChrome();
    await loadReview();
    return;
  }
  if (inlineBusy()) return;   // never remount under a typed answer
  mountProbe();
  loadInlineLive();
  const captures = appCaptures();
  if (!runs.length || !captures.length) {
    if (fresh || state.review.loaded !== null || state.review.items.length) {
      state.review.runId = null;
      state.review.prevRunId = null;
      state.review.loaded = null;
      state.review.items = [];
      render();
    }
    return;
  }
  const keep = captures.some((r) => r.run_id === state.review.runId)
    ? state.review.runId : captures[0].run_id;
  if (keep !== state.review.runId || state.review.loaded !== keep) {
    await selectRun(keep);
  } else if (fresh) {
    renderChrome();      // the capture list changed; the panel and note stay
  }
}

/* Opening a capture rebuilds the item list and starts at its first visible
   shot: this is the only place the position resets. */
async function selectRun(runId) {
  if (!runId || state.review.selecting === runId) return;
  state.review.selecting = runId;
  state.review.runId = runId;
  renderDecide();      // a switch in flight must not accept a decision
  try {
    let d;
    try { d = await fetchJSON("/api/runs/" + encodeURIComponent(runId)); }
    catch (e) {
      if (state.review.runId === runId) {
        // Nothing of this run was read: drop the old items so no stale shot
        // or decision is ever attributed to the run that failed.
        state.review.items = [];
        state.review.prevRunId = null;
        state.review.loaded = null;
        state.review.pos = 0;
        render();
        showEmpty("run unreachable: " + e.message, true);
      }
      return;
    }
    if (state.review.runId !== runId) return;   // a newer selection won
    d = d || {};
    state.review.items = d.items || [];
    state.review.prevRunId = d.prev_run_id || null;
    state.review.loaded = runId;
    state.review.pos = 0;
    render();
  } finally {
    if (state.review.selecting === runId) state.review.selecting = null;
    renderDecide();
  }
}

/* ---- decisions --------------------------------------------------------- */

/* The four decisions disable together: while any decision is in flight and
   while another capture is loading. A click during a switch would post the
   previous capture's shot id. */
function renderDecide() {
  const off = !!state.review.selecting || state.review.deciding;
  Array.from(document.querySelectorAll(".decide button[data-kind]"))
    .forEach((b) => { b.disabled = off; });
}

/* The four buttons (and their keys) run the same path: post the note with
   the kind, show the stored decision at once, advance, then reconcile from
   the run. The server owns the note rules and its refusal is shown
   verbatim. */
async function decide(kind) {
  const items = visible();
  const item = items[clampReviewPos(state.review.pos, items.length)];
  // The items must belong to the loaded capture: mid-switch the run id is
  // already the new capture's while the items are still the old one's, and
  // posting one of those shot ids would be a decision for the wrong bundle.
  if (!item || !state.review.runId || state.review.deciding
      || state.review.loaded !== state.review.runId) return;
  state.review.deciding = true;
  renderDecide();
  const btn = document.querySelector(
    '.decide button[data-kind="' + kind + '"]');
  try {
    if (btn) await busy(btn, () => postDecision(item, kind));
    else await postDecision(item, kind);
  } finally {
    state.review.deciding = false;
    renderDecide();
  }
}

async function postDecision(item, kind) {
  const note = $("note").value;
  // Capture the run before the await: the panel may switch runs while the
  // request is in flight, and nothing from this reply may land on another.
  const runId = state.review.runId;
  if (!runId) return;
  let resp;
  try {
    resp = await fetch("/api/runs/" + encodeURIComponent(runId)
      + "/decisions", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ shot_id: item.shot_id, kind: kind, note: note }),
    });
  } catch (e) {
    if (state.review.runId === runId)
      setStatus("status", "decision failed: " + e.message, "err");
    return;
  }
  const body = await resp.text();
  if (state.review.runId !== runId) return;   // another run owns the panel
  if (!resp.ok) {
    setStatus("status", body, "err");
    return;
  }
  item.decision = { kind: kind, note: note };
  // The decision is Queue material (a confirm) or a Proposals flag; sync the
  // app quietly so the Queue and the rail badge reflect it without a click.
  const app = ((state.review.runs || []).find((r) => r.run_id === runId)
               || {}).app || state.app;
  if (app) queueSyncSoon(app);
  // Advance from the decided shot's own place, and only while it is still
  // the selected one: a thumbnail click or the toggle mid-POST must not
  // make the panel skip a shot, nor a filtered list overshoot.
  const list = visible();
  const decided = list.findIndex((it) => it.shot_id === item.shot_id);
  if (decided >= 0 && decided === state.review.pos
      && decided < list.length - 1) state.review.pos = decided + 1;
  render();
  refreshItems();              // background reconcile; never wipes the view
}

/* The decision landed; refetch the run so the item carries the stored
   record. A failed read is ignored: the local answer is already on screen. */
async function refreshItems() {
  const runId = state.review.runId;
  let d = null;
  try { d = await fetchJSON("/api/runs/" + encodeURIComponent(runId)); }
  catch (e) { return; }
  if (state.review.runId !== runId) return;
  d = d || {};
  state.review.items = d.items || [];
  state.review.prevRunId = d.prev_run_id || null;
  state.review.loaded = runId;
}

/* ---- the probe action -------------------------------------------------- */

/* Probe device is Review's capture trigger: it starts a handset probe for
   the selected app and names the record; a refusal lands verbatim on the
   page action line. */
async function probeDevice() {
  const app = state.app === "All" ? "" : state.app;
  if (!app || state.review.probing) return;
  requestNotify();
  const btn = $("review-probe");
  state.review.probing = true;
  try {
    await busy(btn, async () => {
      setStatus("review-status", "starting a probe of " + app + "…");
      let d;
      try {
        d = await fetchJSON("/api/probes/start", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ repo: app }),
        });
      } catch (err) {
        setStatus("review-status", "probe refused: " + err.message, "err");
        return;
      }
      const via = d && d.fallback && d.serial
        ? " (on " + d.serial + " — handset unavailable)"
        : (d && d.serial ? " on " + d.serial : "");
      setStatus("review-status", "probe started — " + (d && d.probe) + via, "ok");
      await loadReview();
    });
  } finally {
    state.review.probing = false;
    renderProbe();
  }
}

/* Probe all: iterate through every registered app and probe them one at a
   time, waiting for each to reach a terminal state before starting the next.
   A refusal on one app does not stop the sweep — it moves to the next. */
async function probeAll() {
  if (state.review.probingAll) return;
  requestNotify();
  const btn = $("review-probe-all");
  state.review.probingAll = true;
  try {
    const apps = state.review.repos.slice();
    if (!apps.length) {
      setStatus("review-status", "no apps to probe", "err");
      return;
    }
    for (let i = 0; i < apps.length; i++) {
      const app = apps[i];
      setStatus("review-status", "probing " + app + " (" + (i + 1) + "/"
        + apps.length + ")…");
      try {
        await busy(btn, async () => {
          let d;
          try {
            d = await fetchJSON("/api/probes/start", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ repo: app }),
            });
          } catch (err) {
            setStatus("review-status", app + " probe refused: " + err.message,
                      "err");
            return;
          }
          if (!d || !d.probe) {
            setStatus("review-status", app + " probe failed to start", "err");
            return;
          }
          await waitForProbe(d.probe);
        });
      } catch (err) {
        setStatus("review-status", app + " probe error: " + err.message, "err");
      }
    }
    setStatus("review-status", "probed " + apps.length + " app(s)", "ok");
    await loadReview();
  } finally {
    state.review.probingAll = false;
    renderProbe();
  }
}

/* Wait for a probe to reach a terminal state (done or failed). */
function waitForProbe(pid) {
  return new Promise((resolve) => {
    const check = async () => {
      try {
        const d = await fetchJSON("/api/probes");
        const probes = (d && d.probes) || [];
        const p = probes.find((x) => x.id === pid);
        if (!p || p.status === "done" || p.status === "failed") {
          resolve();
        } else {
          setTimeout(check, 2000);
        }
      } catch (err) {
        setTimeout(check, 2000);
      }
    };
    check();
  });
}

/* ---- inline probe answers ---------------------------------------------- */

/* The host sits at the top of the page body, under the action line. */
function inlineHost() {
  let host = $("review-inline");
  if (!host) {
    host = el("div", "review-inline");
    host.id = "review-inline";
    const status = $("review-status");
    status.parentNode.insertBefore(host, status.nextSibling);
  }
  return host;
}

function mountInline(p) {
  const key = "probe:" + p.id;
  let refs = state.review.inline[key];
  if (!refs) {
    const section = el("section", "card inline-entry");
    section.dataset.key = key;
    const meta = el("p", "muted");
    const transcript = el("pre", "transcript");
    const controls = el("div", "inline-controls");
    const status = statusEl();
    section.appendChild(meta);
    section.appendChild(transcript);
    section.appendChild(controls);
    section.appendChild(status);
    refs = state.review.inline[key] = {
      section: section, meta: meta, transcript: transcript,
      controls: controls, status: status,
    };
  }
  const host = inlineHost();
  if (refs.section.parentNode !== host) host.appendChild(refs.section);
  return refs;
}

function removeInline(key) {
  const refs = state.review.inline[key];
  if (refs) refs.section.remove();
  delete state.review.inline[key];
  delete state.review.inlineId[key];
}

/* Only a parked probe is answerable here; any other card is dropped. The
   refs survive a tick, so the node (and any typed text) is not rebuilt. */
function mountProbe() {
  const p = state.review.probe;
  const key = p && p.status === "parked" && p.id ? "probe:" + p.id : "";
  Object.keys(state.review.inline).forEach((k) => {
    if (k !== key) removeInline(k);
  });
  if (key) mountInline(p);
}

/* True while the human is typing in the inline card; the tick skips its
   remount then, so a poll cannot blur the field mid-answer. */
function inlineBusy() {
  const node = document.activeElement;
  return !!(node && node.closest && node.closest(".inline-entry"));
}

function inlineLine(m) {
  const tools = (m.tools || []).length ? "  [" + m.tools.join(", ") + "]" : "";
  if (m.role === "you") return "you: " + m.text;
  if (m.role === "idle") return "idle: " + m.text;
  return "agent: " + m.text + tools;
}

function inlineFields(w) {
  return (w.fields || []).map((f) => {
    const opts = f.options || [];
    const fid = "review-field-" + (++inlineFieldSeq);
    const input = opts.length
      ? '<select class="select" id="' + fid + '" data-key="' + esc(f.key) + '">'
        + opts.map((o) => '<option value="' + esc(o.value) + '">'
            + esc(o.label || o.value) + "</option>").join("") + "</select>"
      : '<input type="text" id="' + fid + '" data-key="' + esc(f.key)
        + '" placeholder="answer">';
    return '<p><label class="field" for="' + fid + '">' + esc(f.title || f.key)
      + "</label> " + input
      + (f.description
        ? ' <span class="muted">' + esc(f.description) + "</span>" : "")
      + "</p>";
  }).join("");
}

function inlineSubmit(w, cls, who) {
  return '<p><button class="btn primary ' + cls + '" data-form="'
    + esc(w.form_id || "") + '" ' + who + ">Submit</button></p>";
}

function inlinePermission(w, who) {
  const resources = (w.resources || [])
    .map((r) => "<code>" + esc(r) + "</code>").join(" ");
  const labels = { once: "Allow once", always: "Always allow",
                   reject: "Deny" };
  const styles = { once: "primary", always: "secondary", reject: "danger" };
  return "<p>permission: <strong>" + esc(w.action) + "</strong> "
    + resources + "</p><p>" + ["once", "always", "reject"].map((d) =>
      '<button class="btn ' + styles[d] + " answer-inline-perm"
      + '" data-decision="' + esc(d) + '" data-request="'
      + esc(w.request_id || "") + '" ' + who + ">" + labels[d]
      + "</button>").join(" ") + "</p>";
}

/* The waiting controls are identical for a form and a permission; only the
   click class differs from the live pane's. */
function inlineControls(w, pid) {
  if (!w) return "";
  const who = 'data-probe="' + esc(pid) + '"';
  if (w.kind === "question") {
    return '<div class="ask"><p class="muted">'
      + esc(w.title || "needs an answer") + "</p>" + inlineFields(w)
      + inlineSubmit(w, "answer-inline-form", who) + "</div>";
  }
  return '<div class="ask">' + inlinePermission(w, who) + "</div>";
}

function inlineStatus(key, text, bad, kind) {
  const refs = state.review.inline[key];
  if (!refs) return;
  refs.status.textContent = text || "";
  refs.status.className = "status-line" + (bad ? " err" : "");
  refs.status.dataset.kind = kind || "";
}

/* Reconcile the card in place. The transcript, status chip and cost are
   repainted on every poll; the controls are NOT. Rebuilding them would wipe
   typed text, reset a select and steal focus, and the click handler would
   then submit the repainted DOM (a silent wrong answer). Controls are
   rebuilt only when the waiting identity changes. */
function updateInlineEntry(pid, live) {
  const key = "probe:" + pid;
  const refs = state.review.inline[key];
  if (!refs) return key;
  // A failed read keeps the last rendered transcript, chip and controls --
  // the block may be brand new and empty; its status carries the error.
  if (!live) return key;
  // A successful read clears a live-read error the poll reported. An
  // answer-stage refusal is not the poll's to clear: the reply did not land,
  // and a read success must not wipe the evidence that it did not.
  if (refs.status.dataset.kind !== "answer")
    inlineStatus(key, "", false);
  const status = live.status || "parked";
  const cost = typeof live.cost === "number" ? live.cost : 0;
  refs.meta.innerHTML = '<span class="chip ' + probeChipClass(status) + '">'
    + esc(status) + '</span> <span class="muted">$'
    + Number(cost || 0).toFixed(2) + "</span>";
  refs.transcript.textContent =
    (live.messages || []).map(inlineLine).join("\n") || "(no messages yet)";
  const waiting = live.waiting || null;
  // The kind is part of the identity: a question and a permission whose id
  // fields are both missing must not collapse into the same key.
  const identity = waiting
    ? waiting.kind + ":" + (waiting.form_id || waiting.request_id || "")
    : "";
  if (state.review.inlineId[key] !== identity) {
    state.review.inlineId[key] = identity;
    // A refusal named the identity on screen; a new one has moved on.
    inlineStatus(key, "", false);
    refs.controls.innerHTML = inlineControls(waiting, pid);
  }
  return key;
}

async function loadInlineLive() {
  clearTimeout(state.review.inlineTimer);
  state.review.inlineTimer = null;
  if (state.page !== "review") return;
  const keys = Object.keys(state.review.inline);
  for (const key of keys) {
    const pid = key.slice("probe:".length);
    let live = null;
    try {
      const resp = await fetch("/api/probes/" + encodeURIComponent(pid)
        + "/live");
      const text = await resp.text();
      if (resp.ok) live = JSON.parse(text);
      else inlineStatus(key, "live fetch failed: " + text, true);
    } catch (err) {
      inlineStatus(key, "live unreachable: " + err.message, true);
    }
    updateInlineEntry(pid, live);
  }
  if (state.page === "review" && Object.keys(state.review.inline).length)
    state.review.inlineTimer = setTimeout(loadInlineLive, 2000);
}

function onInlineAction(e) {
  const btn = e.target.closest("button[data-probe]");
  if (!btn) return;
  const pid = btn.dataset.probe;
  const key = "probe:" + pid;
  if (btn.classList.contains("answer-inline-form")) {
    const box = btn.closest(".inline-entry");
    const answer = {};
    let empty = false;
    if (box) box.querySelectorAll("[data-key]").forEach((field) => {
      if (!field.value.trim()) empty = true;
      answer[field.dataset.key] = field.value;
    });
    if (empty) {
      inlineStatus(key, "answer every field before submitting", true);
      return;
    }
    // Send the identity that was displayed; the server refuses a stale one.
    postInlineAnswer(pid, { answer: answer,
                            form_id: btn.dataset.form || "" });
    return;
  }
  if (btn.classList.contains("answer-inline-perm"))
    postInlineAnswer(pid, { decision: btn.dataset.decision,
                            request_id: btn.dataset.request || "" });
}

/* One reply at a time: a double click must not send a second POST, whose
   409 would paint "answer refused" over the first's success. */
async function postInlineAnswer(pid, body) {
  const key = "probe:" + pid;
  if (state.review.inlinePending[key]) return;
  state.review.inlinePending[key] = true;
  // A fresh submit owns the entry's status: it clears the refusal the last
  // successful read deliberately left standing.
  inlineStatus(key, "", false);
  const refs = state.review.inline[key];
  const buttons = refs
    ? Array.from(refs.controls.querySelectorAll("button")) : [];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    let resp;
    try {
      resp = await fetch("/api/probes/" + encodeURIComponent(pid) + "/answer", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (err) {
      inlineStatus(key, "answer failed: " + err.message, true, "answer");
      return;
    }
    const text = await resp.text();
    if (!resp.ok) {
      inlineStatus(key, "answer refused: " + text, true, "answer");
      // A 409 means this form/request is no longer the pending one; repaint
      // now instead of waiting out the 2 s poll. The controls stay, so the
      // typed values survive for a look or a retry.
      if (resp.status === 409) loadInlineLive();
      return;
    }
    // The answer landed: drop the rendered controls at once so a double
    // click cannot submit a stale identity, then refresh the card and list.
    inlineStatus(key, "", false);
    const fresh = state.review.inline[key];
    if (fresh) {
      fresh.controls.innerHTML = "";
      state.review.inlineId[key] = "";
    }
    loadInlineLive();
    loadReview();
  } finally {
    delete state.review.inlinePending[key];
    // A failed reply leaves the controls in place: re-enable them so the
    // human can retry. After a success they are detached, harmlessly.
    buttons.forEach((b) => { b.disabled = false; });
  }
}

/* ---- bindings ---------------------------------------------------------- */

/* Choosing an app starts its newest capture; the shared selection follows
   to Queue and Runs. */
function onAppClick(e) {
  const btn = e.target.closest("button[data-app]");
  if (!btn) return;
  const app = btn.dataset.app || "";
  if (!app || app === state.app) return;
  state.review.pos = 0;
  state.review.runId = null;
  state.review.prevRunId = null;
  state.review.loaded = null;
  state.review.items = [];
  setApp(app);
  // Start the app's newest capture at once; with none, paint the app's
  // empty state now instead of waiting out the loadReview fetch.
  const captures = appCaptures();
  if (captures.length) selectRun(captures[0].run_id);
  renderChrome();
  if (!captures.length) renderPanel();
}

$("review-apps").addEventListener("click", onAppClick);
$("show-unchanged").addEventListener("change", () => {
  state.review.showUnchanged = $("show-unchanged").checked;
  state.review.pos = 0;
  render();
});
$("screens-only").addEventListener("change", () => {
  state.review.screensOnly = $("screens-only").checked;
  state.review.pos = 0;
  render();
});
$("rev-prev").addEventListener("click", () => movePos(-1));
$("rev-next").addEventListener("click", () => movePos(1));
$("review-latest").addEventListener("click", () => {
  const latest = appCaptures()[0];
  if (latest && latest.run_id !== state.review.runId) {
    state.review.pos = 0;
    selectRun(latest.run_id);
  }
});
$("review-earlier-list").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-run]");
  if (!btn || btn.dataset.run === state.review.runId) return;
  state.review.pos = 0;
  selectRun(btn.dataset.run);
});
$("gallery").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-i]");
  if (!btn) return;
  state.review.pos = Number(btn.dataset.i) || 0;
  render();
});
$("mode-toggle").addEventListener("click", () => {
  setMode(state.review.mode === "light" ? "dark" : "light");
});
$("panel-mode-toggle").addEventListener("click", () => {
  setMode(state.review.mode === "light" ? "dark" : "light");
});
$("shot-mode-toggle").addEventListener("click", toggleShotMode);
$("side-by-side").addEventListener("click", showSideBySide);
$("review-probe").addEventListener("click", probeDevice);
$("review-probe-all").addEventListener("click", probeAll);
$("page-review").addEventListener("click", onInlineAction);
$("panel").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-kind]");
  if (btn) decide(btn.dataset.kind);
});

PAGES.review = { onShow: loadReview, onTick: loadReview, keys: {
  j: () => movePos(1), k: () => movePos(-1),
  x: () => decide("confirm"), d: () => decide("dismiss"),
  f: () => decide("feature"), g: () => decide("clean"),
  m: toggleShotMode, M: () => setMode(state.review.mode === "light" ? "dark" : "light"),
  p: probeDevice, P: probeAll } };
})();
