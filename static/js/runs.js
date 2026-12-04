(function () {
/* foreman Runs page: one row per dispatch, app chips as the context, and a
   single proof / diff / live pane expanded inline directly after the row it
   was opened from. The pane is opened only by a row action and removed only
   by Close (b) or another row action: no poll, re-render or chip click loses
   it — the list rebuild re-inserts the cached node after its row (the
   Landing page's attachPane pattern). The live pane is the ported Activity
   panel — the 2 s poll repaints the transcript but rebuilds the waiting
   controls only when the waiting identity changes, so typed answers survive
   polls, and only an explicit click ever replies. */
"use strict";

state.runs.all = [];
state.runs.rows = [];
state.runs.repos = [];
state.runs.tasks = {};
state.runs.tainted = new Set();
state.runs.sig = "";
state.runs.chipsSig = "";
state.runs.liveNodes = {};
state.runs.liveIdentity = {};
state.runs.pendingReq = {};
state.runs.liveTimer = null;
state.runs.liveBox = null;
state.runs.liveStatusEl = null;
/* The one pane node: cached across closePane's removal, so the same ids and
   listeners come back on the next open. */
state.runs.paneEl = $("runs-pane");

/* Unique ids for the generated answer fields: two live entries may render
   the same field key, and ids must not collide across their blocks. */
let liveFieldSeq = 0;

/* ---- helpers ----------------------------------------------------------- */

/* A guarded fetch: one dead endpoint degrades one value, never the tick. */
async function runsFetch(url) {
  try { return await fetchJSON(url); } catch (e) { return null; }
}

/* The selected row index: always a number inside the rendered rows, even
   before the first load or after the list shrinks. */
function clampRow(n, len) {
  n = Number(n) || 0;
  return Math.min(Math.max(0, n), Math.max(0, len - 1));
}

/* Runs' actions take one app; the shared All selection reports as no app so
   rows are still listable while actions stay per-app. */
function selectedApp() {
  return state.app === "All" ? "" : state.app;
}

function startedShort(iso) {
  return localTime(iso);
}

/* An entry is active while it can still be stopped or is still owned by a
   session: the Live enablement and the Abort render must agree, so both read
   this one predicate. */
function isActive(status) {
  return ["queued", "starting", "running", "parked", "proving"]
    .indexOf(status) >= 0;
}

/* A terminal run has no entry that can still be live: Live is disabled. */
function terminal(r) {
  return !(r.entries || []).some((e) => isActive(e.status));
}

/* The row's status, derived from the entries so a mixed batch names the one
   state that matters: a park is the human's move, then a live entry, then
   the terminal outcomes. */
function batchState(r) {
  const states = (r.entries || []).map((e) => e.status);
  if (r.needs_answer || states.indexOf("parked") >= 0) return "needs you";
  if (states.indexOf("running") >= 0 || states.indexOf("starting") >= 0
      || states.indexOf("proving") >= 0) return "running";
  if (states.indexOf("failed") >= 0) return "failed";
  if (states.indexOf("rejected") >= 0) return "rejected";
  if (states.indexOf("aborted") >= 0) return "aborted";
  if (states.indexOf("queued") >= 0) return "queued";
  return "done ✓";
}

/* The Active view's predicate: a batch is live work while it is running,
   parked on a human or queued for a session slot. Everything else is
   history -- the filter never removes a record, it only hides the row. */
function activeOnlyRow(r) {
  const s = batchState(r);
  return s === "running" || s === "needs you" || s === "queued";
}

function chipClass(status) {
  if (status === "needs you") return "warn";
  if (status === "parked") return "warn";
  if (status === "running" || status === "starting" || status === "proving")
    return "run";
  if (status === "failed" || status === "rejected") return "bad";
  if (status.indexOf("done") === 0) return "ok";
  return "dim";
}

/* A cheap signature of what the rows show. An unchanged tick keeps the
   current DOM instead of repainting it every 2 s. The Active flag is part of
   the view: toggling between two empty lists must still repaint the copy. */
function runsSig(rows) {
  return JSON.stringify([state.app, state.runs.activeOnly,
    rows.map((r) => [r.id, r.repo, r.started, r.done, r.failed, r.total,
                     r.gate_passed, r.running, r.parked, r.needs_answer,
                     (r.entries || []).map((e) => e.status),
                     state.runs.tainted.has(r.repo)]),
    state.runs.tasks]);
}

/* ---- the list ---------------------------------------------------------- */

function renderChips() {
  const repos = state.runs.repos || [];
  const sig = state.app + "|" + repos.join(",");
  if (sig === state.runs.chipsSig) return;
  state.runs.chipsSig = sig;
  const box = $("runs-apps");
  box.textContent = "";
  ["All"].concat(repos).forEach((repo) => {
    const cls = state.app === repo ? "app on" : "app";
    const b = el("button", cls, repo);
    b.type = "button";
    b.setAttribute("data-app", repo);
    box.appendChild(b);
  });
}

function renderRows(rows) {
  const box = $("batch-list");
  if (!rows.length) {
    box.innerHTML = "";
    box.appendChild(el("div", "empty", state.runs.activeOnly
      ? "No active runs — click 'Show all' to see history."
      : state.app === "All"
        ? "No runs yet — choose an app and run its pending tasks from Queue."
        : "No runs for " + state.app + " yet — run its pending tasks from "
          + "the Queue page."));
    attachPane();
    return;
  }
  box.innerHTML = rows.map((r) => {
    const status = batchState(r);
    const need = status === "needs you";
    const gate = r.gate_passed === true ? " · gate ✓"
      : r.gate_passed === false ? " · gate ✕" : "";
    const entries = (r.entries || []).map((e) => {
      const task = state.runs.tasks[r.repo + ":" + e.task_id];
      const abort = isActive(e.status)
        ? ' <button class="btn danger" type="button" data-action="abort" '
          + 'data-batch="' + esc(r.id) + '" data-task="' + esc(e.task_id)
          + '">Abort</button>'
        : "";
      return '<div><span class="mono">' + esc(e.task_id) + "</span>"
        + (task ? " · " + esc(task.summary) : "") + abort + "</div>";
    }).join("");
    return '<div class="row' + (need ? " need" : "")
      + '" data-batch="' + esc(r.id) + '">'
      + '<div class="id"><b>' + esc(r.repo) + "</b> "
      + '<span class="mono muted">' + esc(startedShort(r.started))
      + "</span>" + entries + "</div>"
      + '<span class="chip ' + chipClass(status) + '">'
      + esc(status) + "</span>"
      + (state.runs.tainted.has(r.repo)
        ? '<span class="chip warn">tainted</span>' : "")
      + '<span class="progress">' + r.done + "/" + r.total + " tasks"
      + gate + "</span>"
      + '<button class="btn secondary" type="button" data-action="proof" '
      + 'data-batch="' + esc(r.id) + '">Proof</button>'
      + '<button class="btn secondary" type="button" data-action="diff" '
      + 'data-batch="' + esc(r.id) + '">Diff</button>'
      + '<button class="btn primary" type="button" data-action="live" '
      + 'data-batch="' + esc(r.id) + '"'
      + (terminal(r) ? ' disabled title="run has ended"' : "")
      + ">Live</button>"
      + "</div>";
  }).join("");
  markRow();
  // The innerHTML rebuild just dropped the open pane if it was inline; put
  // it back after its row before the tick can be seen.
  attachPane();
}

function markRow() {
  document.querySelectorAll("#batch-list .row").forEach((row, i) => {
    row.classList.toggle("on", i === state.runs.pos);
  });
}

function renderRuns() {
  renderChips();
  const rows = state.app === "All"
    ? state.runs.all.slice()
    : state.runs.all.filter((r) => r.repo === state.app);
  // The Active view is only a filter over the full, untouched list; the
  // selected row follows whatever the filtered list now shows.
  const shown = state.runs.activeOnly ? rows.filter(activeOnlyRow) : rows;
  state.runs.rows = shown;
  state.runs.pos = clampRow(state.runs.pos, shown.length);
  renderActiveToggle();
  const sig = runsSig(shown);
  if (sig !== state.runs.sig) {
    // A rebuild detaches the pane; never do it under a half-typed answer.
    // The signature is not committed, so the next tick rebuilds once focus
    // leaves (the Queue inline card's inlineBusy precedent).
    if (paneBusy()) return;
    state.runs.sig = sig;
    renderRows(shown);
  } else {
    markRow();
  }
}

/* The toggle reflects whether all runs are shown; the rows renderer owns the
   list, so each path that changes the flag repaints through renderRuns(). */
function renderActiveToggle() {
  const btn = $("runs-active");
  if (!btn) return;
  btn.setAttribute("aria-pressed",
                   state.runs.activeOnly ? "false" : "true");
  btn.classList.toggle("on", !state.runs.activeOnly);
}

function toggleActive() {
  state.runs.activeOnly = !state.runs.activeOnly;
  renderRuns();
}

/* True while the human is typing inside the open pane: the row renderer
   skips its rebuild then, so focus is not torn from a half-typed answer and
   its later keystrokes cannot reach the page accelerators. */
function paneBusy() {
  const node = document.activeElement;
  return !!(node && node.closest && node.closest("#runs-pane"));
}

function selectApp(app) {
  if (!app || app === state.app) return;
  state.runs.pos = 0;
  state.runs.sig = "";           // the filter changed: repaint the rows
  setApp(app);
  renderRuns();
}

function onAppClick(e) {
  const btn = e.target.closest("button[data-app]");
  if (!btn) return;
  selectApp(btn.dataset.app || "");
}

async function loadRuns() {
  const [batches, queue, pending, probes] = await Promise.all([
    runsFetch("/api/batches"), runsFetch("/api/queue"),
    runsFetch("/api/pending"), runsFetch("/api/probes"),
  ]);
  if (!Array.isArray(batches)) return;   // a failed tick keeps the list
  state.runs.all = batches;
  // /api/queue is the rows list today; the payload may also carry `repos`.
  // /api/probes carries every registered app, so a chip exists for an app
  // with no queue rows at all.
  const qrows = Array.isArray(queue) ? queue : (queue && queue.rows) || [];
  const repos = (queue && queue.repos) || (probes && probes.repos) || [];
  state.runs.repos = repos.length ? repos
    : Array.from(new Set(batches.map((r) => r.repo)
        .concat(qrows.map((q) => q.repo)).filter(Boolean)));
  state.runs.tasks = {};
  qrows.forEach((q) => {
    state.runs.tasks[q.repo + ":" + q.id] = q;
  });
  state.runs.tainted = new Set(
    ((pending && pending.repos) || []).filter((p) => p.tainted)
      .map((p) => p.repo));
  renderRuns();
  // A live pane open when Runs was left resumes as soon as the page is back;
  // its own 2 s timer picks up from there.
  if (state.runs.pane && state.runs.pane.kind === "live"
      && state.page === "runs" && !state.runs.liveTimer)
    loadLive();
}

/* ---- the one pane ------------------------------------------------------ */

function currentRow() {
  const rows = state.runs.rows || [];
  return rows[clampRow(state.runs.pos, rows.length)] || null;
}

function moveRow(delta) {
  const rows = state.runs.rows || [];
  if (!rows.length) return;
  state.runs.pos = clampRow(state.runs.pos + delta, rows.length);
  markRow();
}

function runsTitle(which, row) {
  const what = which.charAt(0).toUpperCase() + which.slice(1);
  return what + " — " + row.repo + " / " + row.id;
}

function resetLive() {
  clearTimeout(state.runs.liveTimer);
  state.runs.liveTimer = null;
  state.runs.liveNodes = {};
  state.runs.liveIdentity = {};
  state.runs.liveBox = null;
  state.runs.liveStatusEl = null;
}

function isPane(kind, bid) {
  const p = state.runs.pane;
  return !!(p && p.kind === kind && p.batch === bid);
}

/* Re-insert the cached pane directly after its row. renderRows() calls this
   after every innerHTML rebuild, so a tick cannot lose an open pane; a batch
   a filter no longer shows parks the pane at the list's end rather than
   losing it. Only the Close action removes it (the Landing attachPane
   pattern). */
function attachPane() {
  const pane = state.runs.paneEl;
  if (!state.runs.pane || !pane) return;
  const list = $("batch-list");
  const row = Array.from(list.querySelectorAll(".row"))
    .find((r) => r.dataset.batch === state.runs.pane.batch);
  if (row) {
    if (pane.parentNode !== list || pane.previousElementSibling !== row)
      list.insertBefore(pane, row.nextSibling);
  } else if (pane.parentNode !== list) {
    list.appendChild(pane);
  }
}

/* Open the one pane as an inline expansion directly after the selected row.
   It is unhidden here and removed only by the Close action: no tick, no
   re-render and no app-chip change loses it. The proof/diff/live loaders are
   returned so the row action can hold its button disabled through the fetch.
   Live is refused here, not only on the disabled button: the `t` key reaches
   this function too. */
function openPane(which) {
  const row = currentRow();
  if (!row) return;
  if (which === "live" && terminal(row)) return;
  resetLive();
  state.runs.pane = { kind: which, batch: row.id, repo: row.repo };
  state.runs.liveBatch = which === "live" ? row.id : null;
  const pane = state.runs.paneEl;
  pane.hidden = false;
  attachPane();
  pane.scrollIntoView({ block: "nearest" });
  $("runs-pane-title").textContent = runsTitle(which, row);
  const body = $("runs-pane-body");
  body.textContent = "";
  if (which === "proof") return loadProof(row.id);
  if (which === "diff") return loadDiff(row.id);
  return openLivePane(body, row.id);
}

function closePane() {
  if (!state.runs.pane) return;      // `b` twice is a no-op, not a throw
  resetLive();
  state.runs.pane = null;
  state.runs.liveBatch = null;
  const pane = state.runs.paneEl;
  pane.hidden = true;
  $("runs-pane-title").textContent = "";
  $("runs-pane-body").textContent = "";
  pane.remove();
}

/* ---- proof ------------------------------------------------------------- */

function proofLines(d) {
  const lines = [];
  (d.entries || []).forEach((e, i) => {
    lines.push("[" + (i + 1) + "] " + e.task_id + "  " + e.status
      + (e.note ? "  " + e.note : ""));
    if (e.question) {
      lines.push("      question: " + (e.question.title || "waiting"));
      (e.question.fields || []).forEach((f) =>
        lines.push("      field: " + f.key
          + (f.title ? " — " + f.title : "")));
    }
    if (e.last_activity) lines.push("      activity: " + e.last_activity);
    (e.signals || []).forEach((s) =>
      lines.push("      " + s.level + ": " + s.text));
    if (e.proof) {
      lines.push("      red:   exit " + e.proof.red.exit_code
        + " tests=" + e.proof.red.test_count
        + " failures=" + e.proof.red.failures);
      lines.push("      green: exit " + e.proof.green.exit_code
        + " tests=" + e.proof.green.test_count
        + " failures=" + e.proof.green.failures);
      lines.push("      mutation: count=" + e.proof.mutation.count
        + " landed=" + e.proof.mutation.landed
        + "   commit " + e.proof.commit + "   tree "
        + (e.proof.clean_tree ? "clean" : "DIRTY"));
    }
  });
  if (d.gate)
    lines.push("", "gate: " + (d.gate.passed ? "passed" : "FAILED")
      + " — " + d.gate.reason);
  return lines;
}

async function loadProof(bid) {
  let d = null;
  try { d = await fetchJSON("/api/batches/" + encodeURIComponent(bid)); }
  catch (err) { d = null; }
  if (!isPane("proof", bid)) return;
  const body = $("runs-pane-body");
  body.textContent = "";
  if (!d) {
    body.appendChild(el("div", "empty",
      "proof unavailable — the batch record could not be read"));
    return;
  }
  body.appendChild(el("pre", "transcript", proofLines(d).join("\n")));
}

/* ---- diff -------------------------------------------------------------- */

/* Each diff line is a div classed from its first character, text set with
   textContent (never innerHTML): a diff is not trusted as markup. */
function appendDiffLines(node, text) {
  const raw = String(text == null ? "" : text);
  const body = raw.trim() ? raw : "(no diff recorded for this batch)";
  body.split("\n").forEach((line) => {
    const cls = line.charAt(0) === "+" ? "add"
      : line.charAt(0) === "-" ? "del" : "ctx";
    node.appendChild(el("div", "l " + cls, line));
  });
}

async function loadDiff(bid) {
  let d = null;
  try { d = await fetchJSON("/api/batches/" + encodeURIComponent(bid)); }
  catch (err) { d = null; }
  if (!isPane("diff", bid)) return;
  const commits = d ? (d.entries || [])
    .map((e) => e.proof && e.proof.commit).filter(Boolean) : [];
  let text = "";
  try {
    const r = await fetch("/api/batches/" + encodeURIComponent(bid)
      + "/diff?commits=" + commits.map(encodeURIComponent).join(","));
    const t = await r.text();
    text = r.ok ? t : "diff failed: " + t;
  } catch (err) {
    text = "diff unreachable: " + err.message;
  }
  if (!isPane("diff", bid)) return;
  const body = $("runs-pane-body");
  body.textContent = "";
  const box = el("div", "diff");
  box.appendChild(el("div", "f", "batch " + bid + " · "
    + (commits.length ? commits.length + " commit(s)" : "no commits")));
  body.appendChild(box);
  appendDiffLines(box, text);
}

/* ---- live -------------------------------------------------------------- */

function liveLine(m) {
  const tools = (m.tools || []).length ? "  [" + m.tools.join(", ") + "]" : "";
  if (m.role === "you") return "you: " + m.text;
  if (m.role === "idle") return "idle: " + m.text;
  return "agent: " + m.text + tools;
}

function setLiveStatus(node, text, bad, kind) {
  node.textContent = text || "";
  node.className = "status-line" + (bad ? " err" : "");
  node.dataset.kind = kind || "";
}

function statusFor(key, text, bad, kind) {
  const refs = state.runs.liveNodes[key];
  if (!refs) return;
  setLiveStatus(refs.status, text, bad, kind);
}

function waitingFields(w) {
  return (w.fields || []).map((f) => {
    const opts = f.options || [];
    const fid = "live-field-" + (++liveFieldSeq);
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

function waitingSubmit(w, cls, who) {
  return '<p><button class="btn primary ' + cls + '" data-form="'
    + esc(w.form_id || "") + '" ' + who + ">Submit</button></p>";
}

function permissionBlock(w, cls, who) {
  const resources = (w.resources || [])
    .map((r) => "<code>" + esc(r) + "</code>").join(" ");
  const labels = { once: "Allow once", always: "Always allow",
                   reject: "Deny" };
  const styles = { once: "primary", always: "secondary", reject: "danger" };
  return "<p>permission: <strong>" + esc(w.action) + "</strong> "
    + resources + "</p><p>" + ["once", "always", "reject"].map((d) =>
      '<button class="btn ' + styles[d] + " " + cls + '" data-decision="'
      + esc(d) + '" data-request="' + esc(w.request_id || "") + '" ' + who
      + ">" + labels[d] + "</button>").join(" ") + "</p>";
}

/* The waiting controls are identical for a form and a permission; only the
   click class differs. */
function liveControls(w, bid, task) {
  if (!w) return "";
  const who = 'data-batch="' + esc(bid) + '" data-task="' + esc(task) + '"';
  if (w.kind === "question") {
    return '<div class="ask"><p class="muted">'
      + esc(w.title || "needs an answer") + "</p>" + waitingFields(w)
      + waitingSubmit(w, "answer-form", who) + "</div>";
  }
  return '<div class="ask">'
    + permissionBlock(w, "answer-perm", who) + "</div>";
}

/* A finished session has no answer surface; the pane points at Proof. */
function finishedHint(status) {
  return '<p class="hint">The session has finished'
    + (status === "proving" ? " and the proof/gate is running" : "")
    + " — open Proof for the outcome.</p>";
}

/* Reconcile one entry in place. The transcript, status chip and cost are
   repainted on every poll; the controls are NOT. Rebuilding them would wipe
   typed text, reset a select and steal focus, and the click handler would
   then submit the repainted DOM (a silent wrong answer). Controls are
   rebuilt only when the waiting identity changes -- a new form_id/request_id,
   a different kind, or nothing waiting -- never while the same
   question/request is rendered. A `finished` entry (session ended, proof
   running) shows its transcript read-only. */
function updateLiveEntry(bid, entry, live, finished) {
  const key = bid + ":" + entry.task_id;
  let refs = state.runs.liveNodes[key];
  if (!refs) {
    const section = el("section", "live-entry");
    section.dataset.key = key;
    const meta = el("p", "live-meta");
    const transcript = el("pre", "transcript");
    const controls = el("div", "live-controls");
    const status = statusEl();
    section.appendChild(meta);
    section.appendChild(transcript);
    section.appendChild(controls);
    section.appendChild(status);
    state.runs.liveBox.appendChild(section);
    refs = state.runs.liveNodes[key] = {
      section: section, meta: meta, transcript: transcript,
      controls: controls, status: status,
    };
  }
  // A failed read keeps the last rendered transcript, chip and controls --
  // the block may be brand new and empty; its status carries the error.
  if (!live) return key;
  // A successful read clears a live-read error the poll reported. An
  // answer-stage refusal is not the poll's to clear: the reply did not land,
  // and a read success must not wipe the evidence that it did not.
  if (refs.status.dataset.kind !== "answer")
    setLiveStatus(refs.status, "", false);
  const status = live.status || entry.status;
  const cost = typeof live.cost === "number" ? live.cost : entry.cost;
  refs.meta.innerHTML = "<strong>" + esc(entry.task_id) + "</strong> "
    + '<span class="chip ' + chipClass(status) + '">' + esc(status)
    + "</span>"
    + (finished ? ' <span class="chip dim">session finished</span>' : "")
    + ' <span class="muted">$' + Number(cost || 0).toFixed(2) + "</span>";
  refs.transcript.textContent =
    (live.messages || []).map(liveLine).join("\n") || "(no messages yet)";
  const waiting = finished ? null : (live.waiting || null);
  // The kind is part of the identity: a question and a permission whose id
  // fields are both missing must not collapse into the same key. `finished`
  // joins it so the switch from an answer surface to the read-only hint
  // repaints exactly once.
  const identity = finished ? "finished"
    : waiting
      ? waiting.kind + ":" + (waiting.form_id || waiting.request_id || "")
      : "";
  if (state.runs.liveIdentity[key] !== identity) {
    state.runs.liveIdentity[key] = identity;
    // A refusal named the identity on screen; a new one has moved on.
    setLiveStatus(refs.status, "", false);
    refs.controls.innerHTML = finished
      ? finishedHint(status)
      : liveControls(waiting, bid, entry.task_id);
  }
  return key;
}

function openLivePane(body, bid) {
  state.runs.liveStatusEl = statusEl();
  state.runs.liveBox = el("div", "live-entries");
  body.appendChild(state.runs.liveStatusEl);
  body.appendChild(state.runs.liveBox);
  return loadLive();
}

async function loadLive() {
  clearTimeout(state.runs.liveTimer);
  state.runs.liveTimer = null;
  if (!isPane("live", state.runs.liveBatch) || !state.runs.liveBox) return;
  const bid = state.runs.liveBatch;
  let batch = null;
  try { batch = await fetchJSON("/api/batches/" + encodeURIComponent(bid)); }
  catch (err) {
    // Keep the pane and anything typed: a transient batch fetch must not
    // wipe an answer. The next poll retries.
    if (!isPane("live", bid)) return;
    if (state.runs.liveStatusEl)
      setLiveStatus(state.runs.liveStatusEl,
                    "live refresh failed: " + err.message, true);
    state.runs.liveTimer = setTimeout(loadLive, 2000);
    return;
  }
  if (!isPane("live", bid)) return;
  if (state.runs.liveStatusEl)
    setLiveStatus(state.runs.liveStatusEl, "", false);
  const LIVE = ["running", "parked"];
  const eligible = (batch.entries || []).filter((e) =>
    e.session_id && (LIVE.indexOf(e.status) >= 0 || e.status === "proving"));
  const seen = {};
  for (const e of eligible) {
    let live = null;
    let err = "";
    try {
      const resp = await fetch("/api/batches/" + encodeURIComponent(bid)
        + "/entries/" + encodeURIComponent(e.task_id) + "/live");
      const text = await resp.text();
      if (resp.ok) live = JSON.parse(text);
      else err = "live fetch failed: " + text;
    } catch (exc) {
      err = "live unreachable: " + exc.message;
    }
    if (!isPane("live", bid)) return;
    const finished = LIVE.indexOf(e.status) < 0;
    seen[updateLiveEntry(bid, e, live, finished)] = true;
    // The block exists now (updateLiveEntry mounts it), so a failed read's
    // error lands on it and a later success clears it on recovery.
    if (err) statusFor(bid + ":" + e.task_id, err, true);
  }
  // An entry that leaves the live/proving window drops its block.
  for (const key of Object.keys(state.runs.liveNodes)) {
    if (!seen[key]) {
      state.runs.liveNodes[key].section.remove();
      delete state.runs.liveNodes[key];
      delete state.runs.liveIdentity[key];
    }
  }
  const empty = state.runs.liveBox.querySelector(".live-empty");
  if (!eligible.length && !empty) {
    const entries = batch.entries || [];
    const wait = entries.some(
      (e) => e.status === "queued" || e.status === "starting");
    state.runs.liveBox.appendChild(el("div", "empty live-empty", wait
      ? "No live session yet — it starts when the dispatcher picks it up."
      : "No live session for this run — open Proof for the outcome."));
  } else if (eligible.length && empty) {
    empty.remove();
  }
  if (state.runs.pane && state.runs.pane.kind === "live"
      && state.runs.liveBatch === bid && state.page === "runs")
    state.runs.liveTimer = setTimeout(loadLive, 2000);
}

/* ---- answers ----------------------------------------------------------- */

function onPaneAction(e) {
  const btn = e.target.closest("button");
  if (!btn) return;
  if (btn.classList.contains("answer-form")) {
    const section = btn.closest(".live-entry");
    const answer = {};
    let empty = false;
    if (section)
      section.querySelectorAll("[data-key]").forEach((field) => {
        if (!field.value.trim()) empty = true;
        answer[field.dataset.key] = field.value;
      });
    if (empty) {
      statusFor(section ? section.dataset.key : "",
                "answer every field before submitting", true);
      return;
    }
    // Send the identity that was displayed; the server refuses a stale one.
    postAnswer(btn.dataset.batch, btn.dataset.task,
               { answer: answer, form_id: btn.dataset.form || "" });
    return;
  }
  if (btn.classList.contains("answer-perm")) {
    postAnswer(btn.dataset.batch, btn.dataset.task,
               { decision: btn.dataset.decision,
                 request_id: btn.dataset.request || "" });
  }
}

/* One reply at a time: a double click must not send a second POST, whose
   409 would paint "answer refused" over the first's success. */
async function postAnswer(bid, task, body) {
  const key = bid + ":" + task;
  if (state.runs.pendingReq[key]) return;
  state.runs.pendingReq[key] = true;
  // A fresh submit owns the entry's status: it clears the refusal the last
  // successful read deliberately left standing.
  statusFor(key, "", false);
  const refs = state.runs.liveNodes[key];
  const buttons = refs
    ? Array.from(refs.controls.querySelectorAll("button")) : [];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    let resp;
    try {
      resp = await fetch("/api/batches/" + encodeURIComponent(bid)
        + "/entries/" + encodeURIComponent(task) + "/answer", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (err) {
      statusFor(key, "answer failed: " + err.message, true, "answer");
      return;
    }
    const text = await resp.text();
    if (!resp.ok) {
      statusFor(key, "answer refused: " + text, true, "answer");
      // A 409 means this form/request is no longer the pending one; repaint
      // now instead of waiting out the 2 s poll. The controls stay, so the
      // typed values survive for a look or a retry.
      if (resp.status === 409) loadLive();
      return;
    }
    // The answer landed: drop the rendered controls at once so a double
    // click cannot submit a stale identity, then refresh the live view.
    statusFor(key, "", false);
    const fresh = state.runs.liveNodes[key];
    if (fresh) {
      fresh.controls.innerHTML = "";
      state.runs.liveIdentity[key] = "";
    }
    loadLive();
  } finally {
    delete state.runs.pendingReq[key];
    // A failed reply leaves the controls in place: re-enable them so the
    // human can retry. After a success they are detached, harmlessly.
    buttons.forEach((b) => { b.disabled = false; });
  }
}

/* Abort one active entry. Two-step like Land/Discard: the first click only
   arms the button. The server's abort route owns the semantics -- interrupt
   the session, restore the tree, CAS the entry, discard an in-flight proof's
   result -- so this only wires it. A refusal or a named result lands on the
   runs action line, and every path refreshes the list. */
function abortEntry(btn) {
  twoStep(btn, "Confirm abort", () => busy(btn, async () => {
    const bid = btn.dataset.batch;
    const task = btn.dataset.task;
    setStatus("runs-status", "");
    let text = "aborted " + task;
    let kind = "ok";
    try {
      const resp = await fetch("/api/batches/" + encodeURIComponent(bid)
        + "/entries/" + encodeURIComponent(task) + "/abort",
        { method: "POST" });
      const body = await resp.text();
      if (!resp.ok) {
        text = "abort refused: " + body;
        kind = "err";
      }
    } catch (err) {
      text = "abort failed: " + err.message;
      kind = "err";
    }
    setStatus("runs-status", text, kind);
    loadRuns();
  }));
}

function onRunAction(e) {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const rows = state.runs.rows || [];
  const i = rows.findIndex((r) => r.id === btn.dataset.batch);
  if (i >= 0) {
    state.runs.pos = i;
    markRow();
  }
  // The button stays disabled until its pane's fetch settles (bug fix 6);
  // a disabled Live button cannot be clicked for a terminal run.
  if (btn.dataset.action === "proof") busy(btn, () => openPane("proof"));
  else if (btn.dataset.action === "diff") busy(btn, () => openPane("diff"));
  else if (btn.dataset.action === "live") busy(btn, () => openPane("live"));
  // Abort owns its own two-step and busy guard, so it is not wrapped here.
  else if (btn.dataset.action === "abort") abortEntry(btn);
}

$("runs-apps").addEventListener("click", onAppClick);
$("runs-active").addEventListener("click", toggleActive);
$("batch-list").addEventListener("click", onRunAction);
$("runs-pane").addEventListener("click", onPaneAction);
$("runs-pane-close").addEventListener("click", closePane);

PAGES.runs = { onShow: loadRuns, onTick: loadRuns, keys: {
  j: () => moveRow(1), k: () => moveRow(-1),
  Enter: () => openPane("proof"), d: () => openPane("diff"),
  t: () => openPane("live"), b: closePane } };
})();
