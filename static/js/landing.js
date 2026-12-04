(function () {
/* foreman Landing page: unlanded fixes per repo, one expanded review pane
   with the generated summary and the raw diff, and inline two-step land and
   discard. The pane is a single DOM node owned by state.landing.pane: a tick
   re-renders the cards and moves that node back into the open card, so a
   poll never wipes a summary, a diff or the review itself. */
"use strict";

state.landing.rows = [];
state.landing.pane = null;
state.landing.poll = null;
state.landing.sig = "";
state.landing.notesSig = "";
state.landing.regenerating = null;

/* ---- cards ------------------------------------------------------------ */

/* The card's provenance chip: the newest recorded gate for the repo, never
   a guess. No gate yet is a dash; the summary pane carries the annotations. */
function gateChip(r) {
  const g = r.last_gate;
  if (!g) return '<span class="chip dim" title="not re-gated since the run">' +
    "gate —</span>";
  if (g.passed)
    return '<span class="chip ok" title="' + esc(g.reason) + '">gate ✓</span>';
  return '<span class="chip bad" title="' + esc(g.reason) + '">gate ✕</span>';
}

/* A cheap signature of what the cards show. An unchanged tick keeps the
   current DOM, so an armed two-step button is not wiped mid-confirm. */
function signature(rows) {
  return JSON.stringify([state.app || "All", rows.map((r) => [r.repo, r.base,
    (r.commits || []).map((c) => c.sha), r.reverted, r.dirty, r.note, r.busy,
    r.landing && r.landing.status, r.landing && r.landing.tier,
    r.landing && r.landing.note,
    r.repair && r.repair.status, r.repairable,
    r.last_gate && r.last_gate.passed])]);
}

/* The selected card index: always a number inside the rendered rows, even
   before the first load or after the list shrinks. NaN (an uninitialised
   position) coerces to 0 rather than poisoning j/k or Enter. */
function clampPos(n, len) {
  n = Number(n) || 0;
  return Math.min(Math.max(0, n), Math.max(0, len - 1));
}

/* The header's context line: how much is waiting on foreman/work. */
function renderCount(rows) {
  const n = rows.reduce((sum, r) => sum + (r.commits || []).length, 0);
  $("landing-ctx").textContent =
    n + " fix" + (n === 1 ? "" : "es") + " on foreman/work";
}

async function loadLanding() {
  let data;
  try { data = await fetchJSON("/api/pending"); }
  catch (e) { return; }              // a failed tick never clears the cards
  const appFilter = state.app && state.app !== "All" ? state.app : "";
  const repos = ((data && data.repos) || []).filter((r) =>
    !appFilter || r.repo === appFilter);
  // A passed landing deletes foreman/work, so keep a running or failed
  // landing visible; attention states stay visible while commits or reverts
  // remain on foreman/work.
  const rows = repos.filter((r) => (r.commits || []).length
    || (r.reverted && r.landing && ["held", "exhausted", "infra_failed"]
                                     .includes(r.landing.status))
    || (r.landing && (r.landing.status === "running"
                      || r.landing.status === "failed")));
  state.landing.rows = rows;
  state.landing.pos = clampPos(state.landing.pos, rows.length);
  renderCount(rows);
  const sig = signature(rows);
  if (sig !== state.landing.sig) {
    state.landing.sig = sig;
    renderCards(rows);
  } else if (state.landing.open && state.landing.pane
             && !state.landing.pane.parentNode) {
    attachPane();
  }
  loadFieldNotes();
  loadLanded();
}

function renderCards(rows) {
  const box = $("to-land");
  if (!rows.length) {
    box.textContent = "";
    box.appendChild(el("div", "empty",
      "Nothing to land — no unlanded fix is waiting."));
    closeReview();
    return;
  }
  const html = rows.map((r) => {
    const commits = r.commits || [];
    const tip = commits[0] || {};
    const lstatus = (r.landing && r.landing.status) || "";
    const running = !!(r.landing && r.landing.status === "running");
    const attention = lstatus === "held" || lstatus === "exhausted"
      || lstatus === "infra_failed";
    const repair = r.repair || null;
    const repairing = !!(repair && (repair.status === "running"
                                    || repair.status === "parked"));
    const count = commits.length + " commit"
      + (commits.length === 1 ? "" : "s");
    const lines = commits.map((c) => '<div class="commit">' +
      '<span class="mono">' + esc(c.sha) + "</span>" +
      "<span>" + esc(c.subject) + "</span>" +
      '<span class="muted">' + esc(localTime(c.when)) + "</span></div>").join("");
    const notes = [];
    if (r.landing && r.landing.status === "failed")
      notes.push("landing failed"
        + (r.landing.note ? ": " + r.landing.note : ""));
    else if (lstatus === "held")
      notes.push("held (" + (r.landing.tier || "significance") + ")"
        + (r.landing.note ? ": " + r.landing.note : ""));
    else if (lstatus === "exhausted")
      notes.push("exhausted"
        + (r.landing.tier ? " (" + r.landing.tier + ")" : "")
        + (r.landing.note ? ": " + r.landing.note : ""));
    else if (lstatus === "infra_failed")
      notes.push("infra failed"
        + (r.landing.note ? ": " + r.landing.note : ""));
    if (repair && repair.status === "failed")
      notes.push("fix failed" + (repair.note ? ": " + repair.note : ""));
    if (r.note) notes.push(r.note);
    const note = notes.length
      ? '<div class="commit muted">' + esc(notes.join(" · ")) + "</div>" : "";
    let stateChip = "";
    if (running)
      stateChip = '<span class="chip run">landing…</span>';
    else if (lstatus === "held")
      stateChip = '<span class="chip warn" title="significant change held for '
        + 'your call">held</span>';
    else if (lstatus === "exhausted")
      stateChip = '<span class="chip bad" title="auto-repair budget '
        + 'exhausted">exhausted</span>';
    else if (lstatus === "infra_failed")
      stateChip = '<span class="chip warn" title="infrastructure unavailable; '
        + 'repair budget untouched">infra failed</span>';
    let fixChip = "";
    if (repair && repair.status === "running")
      fixChip = '<span class="chip run" title="a repair session is '
        + 'working">fixing…</span>';
    else if (repair && repair.status === "parked")
      fixChip = '<span class="chip warn" title="the repair session is '
        + 'waiting on an answer">fix waiting</span>';
    else if (r.auto_land && r.repairable && lstatus === "failed")
      fixChip = '<span class="chip warn" title="auto-repair will start '
        + 'automatically when a session slot opens">repair queued</span>';
    else if (repair && repair.status === "done")
      fixChip = '<span class="chip ok" title="the repair session '
        + 'finished; review and land">fix ready</span>';
    // A passed landing deleted the work branch: a card kept only to show a
    // running or failed landing has nothing to review, land or discard.
    let actions = "";
    if (commits.length || (attention && r.reverted)) {
      if (commits.length) {
        actions = '<button class="btn secondary" type="button" ' +
          'data-action="review" data-repo="' + esc(r.repo) + '">' +
          (state.landing.open === r.repo ? "Hide review" : "Review") +
          "</button>";
      }
      if (!running) {
        const disAttr = r.busy
          ? ' disabled title="' + esc(r.busy_reason || "a run is active for this repo") + '"'
          : "";
        if (!commits.length && attention) {
          actions += '<button class="btn danger" type="button" ' +
            'data-action="discard-branch" data-repo="' + esc(r.repo) + '"' +
            disAttr + ">Discard branch</button>";
        } else {
          if (lstatus === "held") {
            actions += '<button class="btn primary" type="button" ' +
              'data-action="approve-land" data-repo="' + esc(r.repo) + '"' +
              disAttr + ">Approve & Land</button>";
          } else if (lstatus === "exhausted" || lstatus === "infra_failed") {
            actions += '<button class="btn primary" type="button" ' +
              'data-action="retry-autoland" data-repo="' + esc(r.repo) + '"' +
              disAttr + ">Retry auto-land</button>";
          }
          if (attention) {
            actions += '<button class="btn secondary" type="button" ' +
              'data-action="land" data-repo="' + esc(r.repo) + '"' +
              disAttr + ">Force land</button>" +
              '<button class="btn danger" type="button" ' +
              'data-action="discard-branch" data-repo="' + esc(r.repo) + '"' +
              disAttr + ">Discard branch</button>";
          } else {
            actions += '<button class="btn primary" type="button" ' +
              'data-action="land" data-repo="' + esc(r.repo) + '"' +
              disAttr + ">Land</button>" +
              '<button class="btn danger" type="button" ' +
              'data-action="discard" data-repo="' + esc(r.repo) + '" ' +
              'data-sha="' + esc(tip.sha) + '">Discard</button>';
          }
        }
      }
    }
    return '<article class="card land-card" data-repo="' + esc(r.repo) +
      '" data-base="' + esc(r.base) + '">' +
      '<div class="card-h">' +
      '<b class="who">' + esc(r.repo) + "</b>" +
      stateChip +
      fixChip +
      (r.tainted
        ? '<span class="chip warn" title="annotated commit">tainted</span>'
        : "") + gateChip(r) +
      '<span class="meta muted">' + count + " → " + esc(r.base) +
      "</span>" +
      '<span class="spacer"></span>' + actions +
      "</div>" + lines + note + "</article>";
  }).join("");
  box.innerHTML = html;
  markPos();
  attachPane();
}

/* Bring the cached pane back into its card after a re-render. The repo can
   be gone (landed or discarded): then the pane closes with it. */
function attachPane() {
  const pane = state.landing.pane;
  if (!pane) return;
  const card = Array.from($("to-land").querySelectorAll(".land-card"))
    .find((c) => c.dataset.repo === state.landing.open);
  if (card) card.appendChild(state.landing.pane);
  else closeReview();
}

function markPos() {
  document.querySelectorAll("#to-land .land-card").forEach((card, i) => {
    const head = card.querySelector(".card-h");
    if (head) head.classList.toggle("on", i === state.landing.pos);
  });
}

function syncReviewButtons() {
  document.querySelectorAll('#to-land button[data-action="review"]')
    .forEach((b) => {
      b.textContent = state.landing.open === b.dataset.repo
        ? "Hide review" : "Review";
    });
}

/* ---- review pane ------------------------------------------------------- */

function openReview(repo) {
  if (state.landing.open === repo) { closeReview(); return; }
  closeReview();
  // A regeneration that outlived its pane leaves its line behind; the next
  // review load clears it rather than carrying it to another repo.
  if (state.landing.regenerating) {
    state.landing.regenerating = null;
    setStatus("land-status", "", "");
  }
  state.landing.open = repo;
  state.landing.pane = buildPane();
  attachPane();
  syncReviewButtons();
  renderSummaryWait(repo);
  loadReview(repo);
}

function closeReview() {
  clearTimeout(state.landing.poll);
  state.landing.poll = null;
  state.landing.open = null;
  if (state.landing.pane && state.landing.pane.parentNode)
    state.landing.pane.parentNode.removeChild(state.landing.pane);
  state.landing.pane = null;
  syncReviewButtons();
}

function buildPane() {
  const pane = el("section", "pane");
  pane.appendChild(el("div", "summary"));
  pane.appendChild(el("div", "diff"));
  return pane;
}

function toggleReview() {
  const rows = state.landing.rows || [];
  const row = rows[clampPos(state.landing.pos, rows.length)];
  if (!row) return;
  if (state.landing.open === row.repo) closeReview();
  else openReview(row.repo);
}

function movePos(delta) {
  const rows = state.landing.rows || [];
  if (!rows.length) return;
  state.landing.pos = clampPos(state.landing.pos + delta, rows.length);
  markPos();
}

async function loadReview(repo) {
  const pane = state.landing.pane;
  if (!pane) return;
  const diffBox = pane.querySelector(".diff");
  diffBox.textContent = "";
  diffBox.appendChild(el("div", "f", "diff · " + repo +
    " · base..foreman/work"));
  let diffText = "";
  try {
    const r = await fetch("/api/repos/" + repo + "/diff");
    const body = await r.text();
    diffText = r.ok ? body : "diff failed: " + body;
  } catch (e) {
    diffText = "diff unreachable: " + e.message;
  }
  if (state.landing.open !== repo) return;
  renderDiff(diffBox, diffText);
  refreshSummary(repo, false);
}

/* Each diff line is a div classed from its first character, text set with
   textContent (never innerHTML): a diff is not trusted as markup. */
function renderDiff(node, text) {
  node.textContent = "";
  const raw = String(text == null ? "" : text);
  const body = raw.trim() ? raw : "(nothing to land)";
  body.split("\n").forEach((line) => {
    const cls = line.charAt(0) === "+" ? "add"
      : line.charAt(0) === "-" ? "del" : "ctx";
    node.appendChild(el("div", "l " + cls, line));
  });
}

/* ---- summary states ---------------------------------------------------- */

function summaryBlock() {
  return state.landing.pane
    ? state.landing.pane.querySelector(".summary") : null;
}

function summaryHead(when) {
  return '<div class="h">✦ Changes summary' +
    '<span class="when">' + esc(when) + "</span></div>";
}

function renderSummaryWait(repo) {
  const box = summaryBlock();
  if (!box || state.landing.open !== repo) return;
  box.innerHTML = summaryHead("reading…") +
    '<p class="muted">fetching a summary of this diff…</p>';
}

function renderGenerating(repo) {
  const box = summaryBlock();
  if (!box || state.landing.open !== repo) return;
  box.innerHTML = summaryHead("generating…") +
    '<p class="muted">Writing the changes summary; the diff below is ' +
    "complete. This pane updates every 2 s.</p>";
}

function renderSummary(rec) {
  const box = summaryBlock();
  if (!box || state.landing.open !== rec.repo) return;
  const text = rec.text || {};
  const meta = rec.meta || {};
  const checks = Array.isArray(text.check) ? text.check : [];
  const when = (meta.generated_at
      ? "generated " + age(meta.generated_at) : "generated")
    + (meta.model ? " · " + meta.model : "")
    + (meta.truncated ? " · diff truncated" : "");
  box.innerHTML =
    '<div class="h">✦ Changes summary' +
    '<span class="when">' + esc(when) + "</span>" +
    '<button class="btn link" type="button" data-action="regenerate" ' +
    'data-repo="' + esc(rec.repo) + '">Regenerate</button></div>' +
    "<p><b>What it does:</b> " + esc(text.what || "") + "</p>" +
    (checks.length
      ? "<p><b>What to check:</b></p><ul>" +
        checks.map((c) => "<li>" + esc(c) + "</li>").join("") + "</ul>"
      : "") +
    provenanceHtml(rec.provenance);
}

/* The provenance is assembled server-side from foreman's records; the notes
   are the human annotations and render as warnings. */
function provenanceHtml(prov) {
  prov = prov || {};
  const gate = prov.gate === "passed" ? "gate ✓"
    : prov.gate === "failed" ? "gate ✕" : "gate —";
  const bits = [gate];
  if (prov.source) bits.push("source: " + prov.source);
  const notes = (prov.notes || [])
    .map((n) => "<div>⚠ " + esc(n) + "</div>").join("");
  return '<div class="prov"><b>Provenance:</b> ' + esc(bits.join(" · ")) +
    (notes || '<div class="muted">no annotations for these commits</div>') +
    "</div>";
}

function renderSummaryFail(repo, msg) {
  const box = summaryBlock();
  if (!box || state.landing.open !== repo) return;
  box.innerHTML = summaryHead("failed") +
    '<p class="err">' + esc(msg || "the summary failed") + "</p>" +
    '<p><button class="btn secondary" type="button" data-action="retry" ' +
    'data-repo="' + esc(repo) + '">Retry</button></p>';
}

/* A refusal or an empty diff: the server's own words, no Retry loop. */
function renderSummaryNotice(repo, msg, kind) {
  const box = summaryBlock();
  if (!box || state.landing.open !== repo) return;
  box.innerHTML = summaryHead(kind === "empty"
      ? "nothing to summarise" : "unavailable") +
    '<div class="' + (kind === "empty" ? "empty" : "muted") + '">' +
    esc(msg) + "</div>";
}

async function summaryGet(repo) {
  const r = await fetch("/api/repos/" + repo + "/summary");
  return { ok: r.ok, status: r.status, text: await r.text() };
}

async function refreshSummary(repo, force) {
  let r;
  try { r = await summaryGet(repo); }
  catch (e) {
    if (state.landing.open === repo)
      renderSummaryFail(repo, "summary request failed: " + e.message);
    return;
  }
  if (state.landing.open !== repo) return;
  if (r.status === 404) {
    if (r.text.indexOf("nothing to summarise") >= 0) {
      renderSummaryNotice(repo,
        "Nothing to summarise — the work branch has no commits.", "empty");
      return;                          // never POST on an empty branch
    }
    startSummary(repo, force);
    return;
  }
  if (!r.ok) {
    renderSummaryFail(repo, r.text || ("summary failed (" + r.status + ")"));
    return;
  }
  let rec;
  try { rec = JSON.parse(r.text); }
  catch (e) {
    renderSummaryFail(repo, "unreadable summary record");
    return;
  }
  applySummary(repo, rec);
}

async function startSummary(repo, force) {
  let r;
  try {
    r = await fetch("/api/repos/" + repo + "/summary", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(force ? { force: true } : {}),
    });
  } catch (e) {
    if (state.landing.open === repo)
      renderSummaryFail(repo, "summary request failed: " + e.message);
    return;
  }
  const text = await r.text();
  if (state.landing.open !== repo) return;
  if (r.status === 409) {
    renderSummaryNotice(repo, text);   // no key: the hint, and no Retry loop
    return;
  }
  if (r.status === 404) {
    renderSummaryNotice(repo,
      "Nothing to summarise — the work branch has no commits.", "empty");
    return;
  }
  if (!r.ok) {
    renderSummaryFail(repo, text
      || ("could not start the summary (" + r.status + ")"));
    return;
  }
  let rec = null;
  try { rec = JSON.parse(text); } catch (e) { rec = null; }
  if (!rec) {
    renderSummaryFail(repo, "unreadable summary record");
    return;
  }
  applySummary(repo, rec);
}

function applySummary(repo, rec) {
  if (state.landing.open !== rec.repo) return;
  if (rec.status === "generating") {
    renderGenerating(rec.repo);
    scheduleSummaryPoll(rec.repo);
    return;
  }
  if (rec.status === "failed") {
    renderSummaryFail(rec.repo, rec.error || "generation failed");
    return;
  }
  renderSummary(rec);                  // ready
}

function scheduleSummaryPoll(repo) {
  clearTimeout(state.landing.poll);
  state.landing.poll = setTimeout(() => pollSummary(repo), 2000);
}

/* One 2 s poll step. A thrown request is a failed tick, not a failed
   generation: keep the generating state, touch nothing, re-arm. */
async function pollSummary(repo) {
  if (state.landing.open !== repo) return;
  let r;
  try { r = await summaryGet(repo); }
  catch (e) { scheduleSummaryPoll(repo); return; }
  if (state.landing.open !== repo) return;
  if (r.status !== 200) { scheduleSummaryPoll(repo); return; }
  let rec;
  try { rec = JSON.parse(r.text); }
  catch (e) { scheduleSummaryPoll(repo); return; }
  if (rec.status === "generating") { scheduleSummaryPoll(repo); return; }
  applySummary(repo, rec);
}

/* ---- actions ----------------------------------------------------------- */

function onLandAction(e) {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const repo = btn.dataset.repo;
  const card = btn.closest(".land-card");
  const base = card ? card.dataset.base : "base";
  if (btn.dataset.action === "review") openReview(repo);
  else if (btn.dataset.action === "land") land(repo, base, btn);
  else if (btn.dataset.action === "approve-land") approveLand(repo, btn);
  else if (btn.dataset.action === "retry-autoland") retryAutoland(repo, btn);
  else if (btn.dataset.action === "discard-branch") discardBranch(repo, btn);
  else if (btn.dataset.action === "discard")
    discard(repo, btn.dataset.sha, btn);
  else if (btn.dataset.action === "regenerate") regenerate(repo, btn);
  else if (btn.dataset.action === "retry") retry(repo, btn);
  else if (btn.dataset.action === "fix") fix(repo, btn);
}
$("to-land").addEventListener("click", onLandAction);

async function land(repo, base, btn) {
  twoStep(btn, "Confirm land", async () => busy(btn, async () => {
    setStatus("land-status", "landing " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/land",
        { method: "POST" });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "land request failed: " + e.message, "err");
    }
    loadLanding();
    loadLanded();
  }));
}

async function approveLand(repo, btn) {
  busy(btn, async () => {
    setStatus("land-status", "approving & auto-landing " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/land",
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ approve_significant: true }) });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "approve request failed: " + e.message, "err");
    }
    loadLanding();
  });
}

async function retryAutoland(repo, btn) {
  busy(btn, async () => {
    setStatus("land-status", "retrying auto-land for " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/land",
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ retry_autoland: true }) });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "retry request failed: " + e.message, "err");
    }
    loadLanding();
  });
}

async function discardBranch(repo, btn) {
  twoStep(btn, "Confirm discard", async () => busy(btn, async () => {
    setStatus("land-status", "discarding branch for " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/discard-branch",
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: "{}" });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "discard failed: " + e.message, "err");
    }
    loadLanding();
    loadLanded();
  }));
}

/* Fix landing: dispatch one repair session for the latest failed landing.
   The session commits on foreman/work; landing stays the human's click, and
   the landing re-gates the branch as it always did. */
async function fix(repo, btn) {
  busy(btn, async () => {
    setStatus("land-status", "starting a repair for " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/repair",
        { method: "POST" });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "repair request failed: " + e.message, "err");
    }
    loadLanding();
  });
}

async function discard(repo, sha, btn) {
  twoStep(btn, "Confirm discard", async () => busy(btn, async () => {
    setStatus("land-status", "discarding " + sha + "…", "");
    try {
      const r = await fetch(
        "/api/repos/" + encodeURIComponent(repo) + "/revert",
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ sha: sha }) });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "discard request failed: " + e.message, "err");
    }
    loadLanding();
    loadLanded();
  }));
}

/* Regenerate disables its button while the request runs. The
   `regenerating…` line belongs to the pane: when the pane is still open it is
   cleared in place, and when generation outlives the pane the flag lets the
   next review load clear it instead of leaving it to age. */
async function regenerate(repo, btn) {
  state.landing.regenerating = repo;
  setStatus("land-status", "regenerating the summary for " + repo + "…", "");
  renderGenerating(repo);
  if (btn) await busy(btn, () => startSummary(repo, true));
  else await startSummary(repo, true);
  // Pane open or closed by now, this request owns the line: clear it when it
  // finishes. (Closing the pane mid-flight used to consume the flag here and
  // skip the clear, leaving "regenerating…" forever.)
  if (state.landing.regenerating !== repo) return;   // a newer action owns it
  state.landing.regenerating = null;
  setStatus("land-status", "", "");
}

async function retry(repo, btn) {
  busy(btn, async () => {
    renderGenerating(repo);
    await startSummary(repo, true);
  });
}

/* ---- field notes (new for handset & undo) ------------------------------ */

function noteCardHtml(n, isSynced) {
  const checks = Array.isArray(n.look_for_on_device)
    ? n.look_for_on_device : [];
  const commits = Array.isArray(n.commits) ? n.commits : [];
  const decisions = Array.isArray(n.decisions) ? n.decisions : [];
  const undone = !!n.undone_sha;
  const chip = undone
    ? '<span class="chip bad">undone · ' + esc(n.undone_sha) + "</span>"
    : isSynced
      ? '<span class="chip dim">synced</span>'
      : '<span class="chip ok">new for handset</span>';
  let acts = "";
  if (!undone && !isSynced) {
    acts += '<button class="btn secondary" type="button" ' +
      'data-fn-action="sync-note" data-repo="' + esc(n.repo) +
      '">Mark synced</button>';
  }
  if (!undone && n.id) {
    acts += '<button class="btn danger" type="button" ' +
      'data-fn-action="undo-landing" data-landing="' + esc(n.id) +
      '" data-repo="' + esc(n.repo) + '">Undo landing</button>';
  }
  const commitLines = commits.map((c) => '<div class="mono muted">' +
    esc(c.sha || "") + " " + esc(c.subject || "") + "</div>").join("");
  const decisionLines = decisions.map((d) => {
    const sum = typeof d === "string" ? d : (d.summary || JSON.stringify(d));
    const why = typeof d === "object" && d && d.reasoning ? d.reasoning : "";
    return '<div class="muted"' + (why ? ' title="' + esc(why) + '"' : "") +
      ">• Decided: " + esc(sum) + "</div>";
  }).join("");
  return '<article class="card fn-card' + (undone ? " fn-undone" : "") + '">' +
    '<div class="card-h">' +
    '<b class="who">' + esc(n.repo) + "</b>" +
    chip +
    '<span class="meta muted">' + esc(n.headline || "") +
    (n.landed_at ? " · " + esc(localTime(n.landed_at)) : "") + "</span>" +
    '<span class="spacer"></span>' + acts +
    "</div>" +
    '<div class="fn-body">' +
    "<p>" + esc(n.what_changed || "") + "</p>" +
    (checks.length
      ? '<p class="fn-label"><b>Look for on device:</b></p><ul class="fn-checks">' +
        checks.map((c) => "<li>" + esc(c) + "</li>").join("") + "</ul>"
      : "") +
    decisionLines +
    ((commits.length || n.bundle_id)
      ? '<details class="why"><summary>Details (' + commits.length +
        " commit" + (commits.length === 1 ? "" : "s") +
        (n.bundle_id ? " · " + esc(n.bundle_id) : "") + ")</summary>" +
        commitLines + "</details>"
      : "") +
    "</div></article>";
}

async function loadFieldNotes() {
  const box = $("field-notes");
  if (!box) return;
  let data;
  try { data = await fetchJSON("/api/field-notes"); }
  catch (e) { return; }
  const appFilter = state.app && state.app !== "All" ? state.app : "";
  const unsynced = ((data && data.unsynced) || []).filter((n) =>
    !appFilter || n.repo === appFilter);
  const synced = ((data && data.synced) || []).filter((n) =>
    !appFilter || n.repo === appFilter);
  const sig = JSON.stringify([appFilter, unsynced, synced]);
  if (sig === state.landing.notesSig) return;
  state.landing.notesSig = sig;
  renderFieldNotes({ unsynced: unsynced, synced: synced });
}

function renderFieldNotes(data) {
  const box = $("field-notes");
  if (!box) return;
  const unsynced = data.unsynced || [];
  const synced = data.synced || [];
  if (!unsynced.length && !synced.length) {
    box.innerHTML = "";
    return;
  }
  let html = "";
  if (unsynced.length) {
    html += '<div class="fn-head"><h3>New for Handset (' +
      unsynced.length + ')</h3><span class="spacer"></span>' +
      '<button class="btn secondary" type="button" ' +
      'data-fn-action="sync-all">Mark all synced</button></div>' +
      '<div class="fn-list">' +
      unsynced.map((n) => noteCardHtml(n, false)).join("") + "</div>";
  }
  if (synced.length) {
    html += '<details class="synced-notes"><summary>Synced to handset (' +
      synced.length + ")</summary>" +
      '<div class="fn-list">' +
      synced.slice(0, 20).map((n) => noteCardHtml(n, true)).join("") +
      "</div></details>";
  }
  box.innerHTML = html;
}

function onFieldNoteAction(e) {
  const btn = e.target.closest("button[data-fn-action]");
  if (!btn) return;
  const act = btn.dataset.fnAction;
  if (act === "sync-note") syncFieldNote(btn.dataset.repo, btn);
  else if (act === "sync-all") syncAllFieldNotes(btn);
  else if (act === "undo-landing")
    undoLanding(btn.dataset.landing, btn.dataset.repo, btn);
}
const fnBox = $("field-notes");
if (fnBox) fnBox.addEventListener("click", onFieldNoteAction);

async function syncFieldNote(repo, btn) {
  busy(btn, async () => {
    setStatus("land-status", "marking " + repo + " synced…", "");
    try {
      const r = await fetch("/api/field-notes/sync", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo: repo }),
      });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "sync failed: " + e.message, "err");
    }
    loadFieldNotes();
    if (typeof RAIL !== "undefined" && RAIL.refresh)
      RAIL.refresh().catch(() => {});
  });
}

async function syncAllFieldNotes(btn) {
  busy(btn, async () => {
    setStatus("land-status", "marking all notes synced…", "");
    try {
      const r = await fetch("/api/field-notes/sync", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ all: true }),
      });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "sync failed: " + e.message, "err");
    }
    loadFieldNotes();
    if (typeof RAIL !== "undefined" && RAIL.refresh)
      RAIL.refresh().catch(() => {});
  });
}

async function undoLanding(landingId, repo, btn) {
  twoStep(btn, "Confirm undo", async () => busy(btn, async () => {
    setStatus("land-status", "reverting landing on " + repo + "…", "");
    try {
      const r = await fetch(
        "/api/landings/" + encodeURIComponent(landingId) + "/undo",
        { method: "POST", headers: { "Content-Type": "application/json" },
          body: "{}" });
      setStatus("land-status", r.ok ? "" : await r.text(), r.ok ? "" : "err");
    } catch (e) {
      setStatus("land-status", "undo failed: " + e.message, "err");
    }
    loadLanding();
    if (typeof RAIL !== "undefined" && RAIL.refresh)
      RAIL.refresh().catch(() => {});
  }));
}

/* ---- landed history ---------------------------------------------------- */

async function loadLanded() {
  let data;
  try { data = await fetchJSON("/api/landings"); }
  catch (e) { return; }
  const box = $("landed");
  box.textContent = "";
  const appFilter = state.app && state.app !== "All" ? state.app : "";
  const landings = ((data && data.landings) || []).filter((l) =>
    !appFilter || l.repo === appFilter);
  if (!landings.length) return;
  box.appendChild(el("h3", "", "Landed"));
  landings.slice(0, 10).forEach((l) => {
    const gate = l.gate ? (l.gate.passed ? "gate ✓" : "gate ✕") : "gate —";
    box.appendChild(el("div", "line", l.repo + " " + l.status + " — "
      + (l.post || l.pre || "(no sha)") + " · " + gate
      + (l.finished || l.started
        ? " · " + localTime(l.finished || l.started) : "")
      + (l.note ? " — " + l.note : "")));
  });
}

PAGES.landing = { onShow: loadLanding, onTick: loadLanding, keys: {
  j: () => movePos(1), k: () => movePos(-1),
  Enter: toggleReview, b: closeReview } };
})();
