(function () {
/* foreman Proposals page: approval is the gate. Cards group by app in a
   responsive grid; Approve turns one into a Queue task, Deny reveals a
   labelled reason field whose text feeds the next critique, and decided
   cards stay in place, faded, with their decision. A parked critique keeps
   its inline answer card under its group; an answered or watched critique
   keeps a read-only block that keeps polling while the session is live.
   Page actions write only #proposal-status; the grid reconciles on a
   signature so a poll cannot wipe a typed denial, and the inline card
   rebuilds its controls only when the waiting identity changes, so answers
   survive polls. */
"use strict";

state.proposals.rows = [];
state.proposals.repos = [];
state.proposals.critiques = {};
/* Apps with at least one run bundle (the payload's capture_repos); null
   until the server has said, so nothing is greyed out on a guess. */
state.proposals.captureRepos = null;
state.proposals.visible = [];
state.proposals.pos = 0;
state.proposals.sig = "";
state.proposals.chipsSig = "";
state.proposals.syncing = false;
state.proposals.starting = false;
state.proposals.pending = {};
state.proposals.inline = {};
state.proposals.inlineId = {};
state.proposals.inlineStatus = {};
state.proposals.inlineTimer = null;
state.proposals.liveBusy = false;
state.proposals.liveAgain = false;
state.proposals.inlinePending = {};

/* Unique ids for the generated answer fields: two parked critiques may render
   the same field key, and ids must not collide across their cards. */
let critiqueFieldSeq = 0;

/* ---- helpers ----------------------------------------------------------- */

/* A guarded fetch: one dead endpoint degrades one value, never the tick. */
async function proposalsFetch(url) {
  try { return await fetchJSON(url); } catch (e) { return null; }
}

/* The selected card index: always a number inside the rendered open cards,
   even before the first load or after the grid shrinks. */
function clampProposalPos(n, len) {
  n = Number(n) || 0;
  return Math.min(Math.max(0, n), Math.max(0, len - 1));
}

/* The chip colour for a proposal's severity. */
function priorityChipClass(priority) {
  if (priority === "S1") return "bad";
  if (priority === "S2") return "warn";
  return "dim";
}

/* The chip colour for a critique status. */
function critiqueChipClass(status) {
  if (status === "done") return "ok";
  if (status === "failed") return "bad";
  if (status === "parked") return "warn";
  if (status === "running") return "run";
  return "dim";
}

/* The live toggle's label for one critique, or "" when it gets no button:
   a running critique offers Watch live and a finished one View output;
   either reads Hide while its block is mounted. A parked one already has
   its answer card. */
function critiqueWatchLabel(crit, mounted) {
  if (!crit || !crit.id) return "";
  if (crit.status === "running") return mounted ? "Hide" : "Watch live";
  if (crit.status === "done" || crit.status === "failed")
    return mounted ? "Hide" : "View output";
  return "";
}

/* The latest critique record with this id, across the repo-keyed map. */
function critiqueById(cid) {
  const crits = state.proposals.critiques || {};
  return Object.keys(crits).map((repo) => crits[repo])
    .find((c) => c && c.id === cid) || null;
}

/* A cheap signature of what the grid shows. An unchanged tick keeps the
   current DOM instead of repainting it every 2 s -- which is also what
   keeps a typed denial alive across polls. */
function proposalSig(cards, repos, critiques) {
  return JSON.stringify([
    state.app,
    state.proposals.openOnly,
    state.proposals.showDecided,
    state.proposals.showAll,
    state.proposals.showFinished,
    state.proposals.activeOnly,
    repos,
    cards.map((p) => [p.id, p.status, p.task_status, p.title, p.argument,
                      p.benefit, p.priority, p.source, p.deny_reason,
                      (p.refs || []).map((r) => [r.run_id, r.shot])]),
    Object.keys(critiques || {}).sort().map((repo) => {
      const c = critiques[repo] || {};
      return [repo, c.id, c.status, c.note];
    }),
  ]);
}

/* ---- the grid ---------------------------------------------------------- */

/* Every registered repo gets a group -- including one with no cards, so its
   parked critique stays reachable -- then any repo that still has a card or
   a critique but has left the registry. */
function proposalGroupOrder(cards) {
  const repos = (state.proposals.repos || []).slice();
  cards.forEach((p) => {
    if (repos.indexOf(p.repo) < 0) repos.push(p.repo);
  });
  Object.keys(state.proposals.critiques || {}).forEach((repo) => {
    if (repos.indexOf(repo) < 0) repos.push(repo);
  });
  return repos;
}

/* A ref renders as its real screenshot, addressed by the same route Review
   uses; both path components are encoded, never interpolated raw. */
function proposalRefThumbs(p) {
  return (p.refs || []).map((r) =>
    '<img class="thumb" alt="" loading="lazy" title="'
    + esc(r.run_id + ":" + r.shot) + '" src="/api/runs/'
    + encodeURIComponent(r.run_id) + "/shots/"
    + encodeURIComponent(r.shot) + '">').join("");
}

/* The card's one line: the stored benefit, else the argument's first
   sentence, cut to a readable length. The badge row already carries the
   grading; the full argument lives behind the Why disclosure so the card
   reads as a decision rather than an essay. */
function proposalSummary(p) {
  const text = String((p && (p.benefit || p.argument)) || "").trim();
  if (!text) return "";
  const first = (text.match(/^[^.!?]*[.!?]/) || [text])[0].trim();
  return first.length > 140
    ? first.slice(0, 137).trimEnd() + "…" : first;
}

function proposalBadges(p, extra) {
  return '<div class="badges">'
    + '<span class="chip ' + priorityChipClass(p.priority) + '">'
    + esc(p.priority) + "</span>"
    + '<span class="chip run">' + esc(p.source) + "</span>"
    + '<span class="chip dim">' + esc(p.repo) + "</span>"
    + (p.benefit_tier ? '<span class="chip dim">benefit:' + esc(p.benefit_tier) + "</span>" : "")
    + (p.effort ? '<span class="chip dim">effort:' + esc(p.effort) + "</span>" : "")
    + (p.confidence === "low"
        ? '<span class="chip warn">vague — needs detail</span>'
        : (p.confidence
           ? '<span class="chip dim">confidence:' + esc(p.confidence) + "</span>"
           : ""))
    + (p.value_score != null ? '<span class="chip dim">value:' + Number(p.value_score).toFixed(2) + "</span>" : "")
    + (extra || "")
    + "</div>";
}

function proposalOpenCard(p) {
  const who = 'data-id="' + esc(p.id) + '"';
  const summary = proposalSummary(p);
  const detail = String(p.argument || "").trim();
  return '<article class="pcard" data-id="' + esc(p.id) + '">'
    + proposalBadges(p)
    + "<h3>" + esc(p.title) + "</h3>"
    + (summary ? '<p class="why-line">' + esc(summary) + "</p>" : "")
    + (detail && detail !== summary
        ? '<details class="why"><summary>Why</summary><p>'
          + esc(p.argument) + "</p></details>"
        : "")
    + '<p class="thumbs">' + proposalRefThumbs(p) + "</p>"
    + '<p class="actions">'
    + '<button class="btn primary" type="button" data-action="approve" '
    + who + ">Approve</button>"
    + '<button class="btn danger" type="button" data-action="deny" '
    + who + ">Deny…</button></p>"
    + '<div class="deny-row" hidden>'
    + '<label class="field" for="deny-' + esc(p.id) + '">Reason</label>'
    + '<input id="deny-' + esc(p.id) + '" type="text" '
    + 'placeholder="reason (required)">'
    + '<button class="btn danger" type="button" data-action="deny-send" '
    + who + ">Send denial</button></div>"
    + "</article>";
}

/* A parked-low-value card stays in its app's grid, faded, with a Promote
   action that lifts it back into the queue (reason optional). */
function proposalParkedCard(p) {
  const summary = proposalSummary(p);
  const detail = String(p.argument || "").trim();
  return '<article class="pcard decided" data-id="' + esc(p.id) + '">'
    + proposalBadges(p, '<span class="chip dim">parked: low value</span>')
    + "<h3>" + esc(p.title) + "</h3>"
    + (summary ? '<p class="why-line">' + esc(summary) + "</p>" : "")
    + (detail && detail !== summary
        ? '<details class="why"><summary>Why</summary><p>'
          + esc(p.argument) + "</p></details>"
        : "")
    + '<p class="actions">'
    + '<button class="btn" type="button" data-action="promote" '
    + 'data-id="' + esc(p.id) + '">Promote…</button></p>'
    + "</article>";
}

/* A decided card stays in its app's grid and fades, showing the decision
   (with the queue state once the server has one) and the denial's reason. */
function proposalDecidedCard(p) {
  const approved = p.status === "approved";
  const extra = approved
    ? '<span class="chip ok">approved</span>'
      + (p.task_status
        ? ' <span class="chip dim">' + esc(p.task_status) + "</span>" : "")
    : '<span class="chip bad">denied</span>';
  const reason = !approved && p.deny_reason
    ? '<p class="muted">reason: ' + esc(p.deny_reason) + "</p>" : "";
  return '<article class="pcard decided" data-id="' + esc(p.id) + '">'
    + proposalBadges(p, extra)
    + "<h3>" + esc(p.title) + "</h3>"
    + "<p>" + esc(p.argument) + "</p>"
    + reason
    + "</article>";
}

/* The group head names the app and its open count, and chips the latest
   critique state with its live toggle; the inline host is where a parked,
   watched or finished critique's block mounts. */
function proposalGroupHtml(repo, cards) {
  const crit = (state.proposals.critiques || {})[repo];
  const open = cards.filter((p) => p.status === "open").length;
  const chip = crit && crit.status
    ? ' <span class="chip ' + critiqueChipClass(crit.status) + '" title="'
      + esc(crit.note || "") + '">critique: ' + esc(crit.status) + "</span>"
    : "";
  const watch = crit
    ? critiqueWatchLabel(crit, !!state.proposals.inline["critique:" + crit.id])
    : "";
  const watchBtn = watch
    ? ' <button class="btn link" type="button" data-watch="' + esc(crit.id)
      + '">' + watch + "</button>"
    : "";
  return '<section class="proposal-group" data-repo="' + esc(repo) + '">'
    + '<p class="group-head"><strong>' + esc(repo) + "</strong> "
    + '<span class="muted">' + open + " open</span>" + chip + watchBtn + "</p>"
    + '<div class="inline-host"></div>'
    + '<div class="cards">' + cards.map((p) =>
      p.status === "open" ? proposalOpenCard(p)
        : (p.status === "parked-low-value" ? proposalParkedCard(p)
           : proposalDecidedCard(p))
    ).join("") + "</div></section>";
}

function proposalOpenOnlyRow(p) {
  return !p || p.status === "open";
}

function openOnlyRow(p) { return proposalOpenOnlyRow(p); }
function activeOnlyRow(p) { return proposalOpenOnlyRow(p); }

/* The open view's predicate: an open proposal is actionable; decided cards
   are history that the toggle reveals. */
function proposalVisibleRows() {
  const scope = (state.proposals.rows || []).slice();
  if (state.proposals.openOnly) return scope.filter(proposalOpenOnlyRow);
  return scope;
}

function visibleProposals() { return proposalVisibleRows(); }
function visibleRows() { return proposalVisibleRows(); }

function proposalRenderGroups() {
  const container = $("proposal-cards");
  let cards = state.proposals.rows || [];
  // The open view hides decided cards; the toggle reveals them all.
  if (state.proposals.openOnly)
    cards = cards.filter(proposalOpenOnlyRow);
  let order = proposalGroupOrder(cards);
  // The app chips share one selection with Review, Queue and Runs: All keeps
  // every group and card, a specific app keeps only its own group and cards.
  if (state.app !== "All") {
    cards = cards.filter((p) => p.repo === state.app);
    order = order.filter((repo) => repo === state.app);
  }
  // A group also stays for an app with no cards while it has a critique: its
  // chip carries the live toggle and its block holds the transcript.
  const anyCritique = order.some((repo) => {
    const c = (state.proposals.critiques || {})[repo];
    return c && c.id;
  });
  if (!cards.length && !anyCritique) {
    container.innerHTML = "";
    const decidedHidden = (state.proposals.rows || []).some((p) =>
      (state.app === "All" || p.repo === state.app)
      && p.status !== "open");
    container.appendChild(el("div", "empty", decidedHidden && state.proposals.openOnly
      ? "No open proposals — click 'Show all' to see decided."
      : (state.app === "All"
        ? "No proposals yet — Start critique… to generate some."
        : "No proposals for " + state.app
          + " yet — Start critique… to generate some.")));
    state.proposals.visible = [];
    return;
  }
  container.innerHTML = order.map((repo) => proposalGroupHtml(
    repo, cards.filter((p) => p.repo === repo))).join("");
  state.proposals.visible = cards.filter((p) => p.status === "open");
}

/* The open count is a live counter chip in the header (the rail badge
   carries the global one); status lines belong to the human's actions. */
function proposalRenderCount(open) {
  let chip = $("proposal-count");
  if (!chip) {
    chip = el("span", "chip dim");
    chip.id = "proposal-count";
    const ctx = $("proposals-ctx");
    ctx.insertBefore(chip, ctx.firstChild);
  }
  chip.textContent = open + " open";
  chip.title = open + " proposal" + (open === 1 ? "" : "s")
    + " awaiting a decision";
}

/* ---- the header -------------------------------------------------------- */

/* Whether the app is known to own a run bundle. Until the payload has said,
   every app answers true: a failed or absent capture_repos must not grey out
   the header on a guess. */
function proposalHasCapture(app) {
  if (!(state.proposals.captureRepos instanceof Set)) return true;
  return state.proposals.captureRepos.has(app);
}

/* The app chips share core's selection with Review, Queue and Runs: a choice
   made here follows the other pages, and one made there filters this grid. */
function renderChips() {
  const repos = state.proposals.repos || [];
  const known = state.proposals.captureRepos instanceof Set;
  const captures = known
    ? Array.from(state.proposals.captureRepos).sort().join(",") : "?";
  const sig = state.app + "|" + repos.join(",") + "|" + captures;
  if (sig === state.proposals.chipsSig) return;
  state.proposals.chipsSig = sig;
  const box = $("proposal-apps");
  box.textContent = "";
  ["All"].concat(repos).forEach((repo) => {
    const cls = state.app === repo ? "app on" : "app";
    const b = el("button", cls, repo);
    b.type = "button";
    b.setAttribute("data-app", repo);
    // The pre-click signal the old select carried: an app with no bundle
    // cannot be critiqued, and Review now owns the probe button.
    if (repo !== "All" && !proposalHasCapture(repo))
      b.title = "no capture yet — probe it on Review";
    box.appendChild(b);
  });
}

function selectApp(app) {
  if (!app || app === state.app) return;
  state.proposals.pos = 0;
  state.proposals.sig = "";       // the filter changed: repaint the grid
  setApp(app);
  proposalRender();
}

function onAppClick(e) {
  const btn = e.target.closest("button[data-app]");
  if (!btn) return;
  selectApp(btn.dataset.app || "");
}

/* The newest critique for the selected app, or none while All is on. */
function proposalSelectedCritique() {
  if (state.app === "All") return null;
  return (state.proposals.critiques || {})[state.app] || null;
}

/* The header chip names the selected app's newest critique state, token
   styled like the group chips, and hides for All or an app with none. */
function proposalRenderCritiqueStatus() {
  const chip = $("critique-status");
  const crit = proposalSelectedCritique();
  if (!crit || !crit.status) {
    chip.hidden = true;
    chip.textContent = "";
    return;
  }
  chip.textContent = "critique: " + crit.status;
  chip.className = "chip " + critiqueChipClass(crit.status);
  chip.title = crit.note || "";
  chip.hidden = false;
}

/* Start takes the shared selection: it is off while All is on, off while the
   selected app already owns a running or parked critique, and off while the
   app has no capture to critique -- with the Review probe as its next step. */
function proposalRenderStart() {
  const btn = $("critique-start");
  if (state.proposals.starting) return;   // an in-flight request owns it
  const app = state.app === "All" ? "" : state.app;
  const crit = app ? (state.proposals.critiques || {})[app] : null;
  const live = !!crit && (crit.status === "running"
                          || crit.status === "parked");
  const missing = !!app && !proposalHasCapture(app);
  btn.disabled = !app || live || missing;
  btn.title = !app ? "choose an app"
    : (live ? "a critique is already running for this app"
       : (missing
          ? "no capture to critique yet — run Probe device on Review first"
          : ""));
}

function proposalRender() {
  renderChips();
  renderProposalToggle();
  proposalRenderStart();
  proposalRenderCritiqueStatus();
  const cards = state.proposals.rows || [];
  proposalRenderCount(cards.filter((p) => p.status === "open").length);
  const sig = proposalSig(cards, state.proposals.repos,
                          state.proposals.critiques);
  if (sig !== state.proposals.sig && !proposalCardsBusy()) {
    state.proposals.sig = sig;
    proposalRenderGroups();
  }
  // A repaint can shrink the open cards (an approval); the highlight must
  // match the position a/d will consume, which proposalSelectedCard clamps.
  state.proposals.pos = clampProposalPos(state.proposals.pos,
                                         (state.proposals.visible || []).length);
  proposalMarkSelected();
  // Never mount or drop a card under a focused field either: the inline
  // poll keeps its own timer, so only the grid's structure is skipped.
  if (proposalCardsBusy()) return;
  mountParkedCritiques();
  loadCritiqueLive();
}

/* ---- open/decided toggle ---------------------------------------------- */

function syncProposalToggleState() {
  state.proposals.activeOnly = !!state.proposals.openOnly;
  state.proposals.showDecided = !state.proposals.openOnly;
  state.proposals.showAll = !state.proposals.openOnly;
  state.proposals.showFinished = !state.proposals.openOnly;
}

function renderProposalToggle() {
  const btns = ["proposals-active", "proposals-finished", "proposals-decided",
                 "proposals-show-all", "proposal-show-all"];
  btns.forEach((id) => {
    const btn = $(id);
    if (!btn) return;
    btn.setAttribute("aria-pressed",
                     state.proposals.openOnly ? "false" : "true");
    btn.classList.toggle("on", !state.proposals.openOnly);
    btn.textContent = state.proposals.openOnly ? "Show all" : "Showing all";
  });
}
function renderActiveToggle() { renderProposalToggle(); }
function renderOpenToggle() { renderProposalToggle(); }
function renderFinished() { renderProposalToggle(); }

function toggleProposalVisibility() {
  state.proposals.openOnly = !state.proposals.openOnly;
  syncProposalToggleState();
  state.proposals.pos = 0;
  state.proposals.sig = "";
  proposalRender();
}
function toggleOpen() { toggleProposalVisibility(); }
function toggleAll() { toggleProposalVisibility(); }
function toggleDecided() { toggleProposalVisibility(); }
function toggleFinished() { toggleProposalVisibility(); }
function toggleActive() { toggleProposalVisibility(); }

function proposalApply(data, probes) {
  state.proposals.rows = data.proposals || [];
  state.proposals.critiques = data.critiques || {};
  // A payload without the list (an older server, a partial read) keeps the
  // last known capture state instead of disabling every critique control.
  if (Array.isArray(data.capture_repos))
    state.proposals.captureRepos = new Set(data.capture_repos);
  const repos = data.repos && data.repos.length ? data.repos
    : (probes && probes.repos) || state.proposals.repos || [];
  state.proposals.repos = repos;
  proposalRender();
}

async function loadPatterns() {
  const data = await proposalsFetch("/api/patterns");
  if (!data || !Array.isArray(data.patterns)) return;
  renderPatterns(data.patterns);
}

function renderPatterns(list) {
  const count = $("patterns-count");
  const box = $("patterns-list");
  if (count) count.textContent = String(list.length);
  if (!box) return;
  if (!list.length) {
    box.innerHTML = '<div class="muted">No propagated patterns yet.</div>';
    return;
  }
  box.innerHTML = list.map((p) => {
    const denials = Object.keys(p.denials || {});
    const chip = p.retired
      ? '<span class="chip dim">retired</span>'
      : '<span class="chip ok">active</span>';
    const retireBtn = p.retired
      ? ""
      : ' <button class="btn secondary" type="button" data-retire="'
        + esc(p.key) + '">Retire</button>';
    const deniedText = denials.length
      ? ' · denied in: ' + esc(denials.join(", "))
      : "";
    return '<div class="pattern-row">'
      + '<div><strong>' + esc(p.title || p.key) + "</strong> " + chip
      + '<div class="muted">' + esc(p.contract_clause || p.key)
      + " · from " + esc(p.source_app || "") + deniedText + "</div></div>"
      + '<div>' + retireBtn + "</div></div>";
  }).join("");
}

async function retirePattern(key, btn) {
  if (!key) return;
  try {
    await busy(btn, async () => {
      await fetchJSON("/api/patterns/" + encodeURIComponent(key) + "/retire", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: "{}",
      });
      setStatus("proposal-status", "retired pattern " + key, "ok");
      await loadPatterns();
    });
  } catch (e) {
    setStatus("proposal-status", "retire failed: "
      + (e && e.message ? e.message : e), "err");
  }
}

async function loadProposals() {
  const [data, probes] = await Promise.all([
    proposalsFetch("/api/proposals"), proposalsFetch("/api/probes"),
  ]);
  loadPatterns();
  if (!data || !Array.isArray(data.proposals)) return;  // keep the grid
  proposalApply(data, probes);
}

/* True while the human is typing in the grid -- a denial reason or an
   inline answer: the renderer skips its rebuild then, so a tick cannot wipe
   it. A focused button does not hold a repaint back. */
function proposalCardsBusy() {
  const node = document.activeElement;
  if (!node || !node.closest) return false;
  return !!(node.closest("#proposal-cards .deny-row")
    || node.closest("#proposal-cards .inline-entry"));
}

/* ---- actions ----------------------------------------------------------- */

/* Merge review flags into the store. Opening the page runs this quietly: a
   show is not a button press, so success writes no action line. A refusal
   always does. */
async function syncProposals(quiet) {
  if (state.proposals.syncing) return;
  state.proposals.syncing = true;
  const btn = $("proposal-sync");
  try {
    await busy(btn, async () => {
      if (!quiet) setStatus("proposal-status", "syncing flags…");
      let d = null;
      try {
        d = await fetchJSON("/api/proposals/sync", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({}),
        });
      } catch (err) {
        setStatus("proposal-status", "sync refused: " + err.message, "err");
        return;
      }
      if (d && Array.isArray(d.proposals)) proposalApply(d, null);
      if (!quiet)
        setStatus("proposal-status", "synced flags — "
          + ((d && d.new) || 0) + " new proposal(s)", "ok");
    });
  } finally {
    state.proposals.syncing = false;
  }
}

/* Opening the page: merge new flags first (the old tab's measured
   behaviour), then paint from a fresh read. A page change drops every
   watched block; the next render mounts the parked ones again. */
async function syncThenLoad() {
  clearCritiqueEntries();
  await syncProposals(true);
  await loadProposals();
}

/* Starting a critique is the generator's explicit trigger; the server
   refuses a second one for the app and the refusal is shown. */
async function startCritique() {
  const app = state.app === "All" ? "" : state.app;
  if (!app || state.proposals.starting) return;
  const btn = $("critique-start");
  state.proposals.starting = true;
  try {
    await busy(btn, async () => {
      setStatus("proposal-status", "starting a critique of " + app + "…");
      let d = null;
      try {
        d = await fetchJSON("/api/critiques/start", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ repo: app }),
        });
      } catch (err) {
        const msg = (err && err.message) || String(err);
        if (msg.indexOf("no run bundle") >= 0) {
          setStatus("proposal-status", app + " has no capture yet — run "
            + "Probe device from Review, then critique it.", "err");
        } else {
          setStatus("proposal-status", "critique refused: " + msg, "err");
        }
        return;
      }
      setStatus("proposal-status", "started a critique of " + app
        + " — " + ((d && d.critique) || ""), "ok");
      await loadProposals();
    });
  } finally {
    state.proposals.starting = false;
    proposalRenderStart();
  }
}

/* Approving is the human gate: the server queues the task, the page names
   it. One request at a time per proposal. */
async function approveProposal(id, btn) {
  const key = "approve:" + id;
  if (state.proposals.pending[key]) return;
  state.proposals.pending[key] = true;
  try {
    await busy(btn, async () => {
      setStatus("proposal-status", "approving…");
      let d = null;
      try {
        d = await fetchJSON("/api/proposals/" + encodeURIComponent(id)
          + "/approve", { method: "POST" });
      } catch (err) {
        setStatus("proposal-status", "approve refused: " + err.message, "err");
        return;
      }
      setStatus("proposal-status",
                "approved — queued as " + ((d && d.task) || id), "ok");
      await loadProposals();
    });
  } finally {
    delete state.proposals.pending[key];
  }
}

function revealDeny(btn) {
  const node = btn.closest(".pcard");
  const row = node && node.querySelector(".deny-row");
  if (!row) return;
  row.hidden = false;
  const input = row.querySelector("input");
  if (input) input.focus();
}

/* Deny needs a reason -- here and server-side -- and the reason is what the
   next critique is told. */
async function denyProposal(id, btn) {
  const key = "deny:" + id;
  if (state.proposals.pending[key]) return;
  const node = proposalCardNode(id);
  const input = node && node.querySelector(".deny-row input");
  const reason = input ? input.value.trim() : "";
  if (!reason) {
    setStatus("proposal-status", "deny requires a reason", "err");
    if (input) input.focus();
    return;
  }
  state.proposals.pending[key] = true;
  try {
    await busy(btn, async () => {
      setStatus("proposal-status", "denying…");
      let d = null;
      try {
        d = await fetchJSON("/api/proposals/" + encodeURIComponent(id)
          + "/deny", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reason: reason }),
        });
      } catch (err) {
        setStatus("proposal-status", "deny refused: " + err.message, "err");
        return;
      }
      setStatus("proposal-status",
                "denied — the reason feeds the next critique", "ok");
      await loadProposals();
    });
  } finally {
    delete state.proposals.pending[key];
  }
}

/* Promote a parked-low-value proposal back into the open queue. */
async function promoteProposal(id, btn) {
  const key = "promote:" + id;
  if (state.proposals.pending[key]) return;
  state.proposals.pending[key] = true;
  try {
    await busy(btn, async () => {
      setStatus("proposal-status", "promoting…");
      try {
        await fetchJSON("/api/proposals/" + encodeURIComponent(id)
          + "/promote", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reason: "" }),
        });
      } catch (err) {
        setStatus("proposal-status", "promote refused: " + err.message, "err");
        return;
      }
      setStatus("proposal-status", "promoted", "ok");
      await loadProposals();
    });
  } finally {
    delete state.proposals.pending[key];
  }
}

/* ---- selection and the card click -------------------------------------- */

function proposalCardNode(id) {
  return Array.from(document.querySelectorAll("#proposal-cards .pcard"))
    .find((n) => n.dataset.id === id) || null;
}

function proposalSelectCard(id) {
  const i = (state.proposals.visible || []).findIndex((p) => p.id === id);
  if (i >= 0) {
    state.proposals.pos = i;
    proposalMarkSelected();
  }
}

/* The keyboard's a/d mirror the card's own buttons: selecting first so the
   deny field is the one revealed and focused. */
function proposalClickCard(id, action) {
  const node = proposalCardNode(id);
  const btn = node && node.querySelector(
    'button[data-action="' + action + '"]');
  if (btn) btn.click();
}

function proposalSelectedCard() {
  const cards = state.proposals.visible || [];
  return cards[clampProposalPos(state.proposals.pos, cards.length)] || null;
}

function proposalMovePos(delta) {
  const cards = state.proposals.visible || [];
  if (!cards.length) return;
  state.proposals.pos = clampProposalPos(
    state.proposals.pos + delta, cards.length);
  proposalMarkSelected();
}

/* A decided card is not selectable: j/k and a/d stay on what can be acted on. */
function proposalMarkSelected() {
  document.querySelectorAll("#proposal-cards .pcard:not(.decided)")
    .forEach((node, i) => {
      node.classList.toggle("on", i === state.proposals.pos);
    });
}

function approveSelected() {
  const p = proposalSelectedCard();
  if (p) proposalClickCard(p.id, "approve");
}

function denySelected() {
  const p = proposalSelectedCard();
  if (p) proposalClickCard(p.id, "deny");
}

function onProposalAction(e) {
  const watch = e.target.closest("button[data-watch]");
  if (watch) {
    toggleCritiqueWatch(watch);
    return;
  }
  const inline = e.target.closest("button[data-critique]");
  if (inline) {
    onCritiqueAnswer(inline);
    return;
  }
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  proposalSelectCard(btn.dataset.id);
  if (btn.dataset.action === "approve")
    approveProposal(btn.dataset.id, btn);
  else if (btn.dataset.action === "deny")
    revealDeny(btn);
  else if (btn.dataset.action === "deny-send")
    denyProposal(btn.dataset.id, btn);
  else if (btn.dataset.action === "promote")
    promoteProposal(btn.dataset.id, btn);
}

/* ---- the parked critique's inline answer card -------------------------- */

/* A parked critique renders its transcript and waiting controls under its
   group, in place of a trip to OpenCode. The node is created once per
   critique and moved into the fresh host, so typed answers survive polls;
   the controls rebuild only when the waiting identity changes. */

function critiqueInlineLine(m) {
  const tools = (m.tools || []).length ? "  [" + m.tools.join(", ") + "]" : "";
  if (m.role === "you") return "you: " + m.text;
  if (m.role === "idle") return "idle: " + m.text;
  return "agent: " + m.text + tools;
}

function critiqueInlineFields(w) {
  return (w.fields || []).map((f) => {
    const opts = f.options || [];
    const fid = "critique-field-" + (++critiqueFieldSeq);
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

function critiqueInlineSubmit(w, cls, who) {
  return '<p><button class="btn primary ' + cls + '" data-form="'
    + esc(w.form_id || "") + '" ' + who + ">Submit</button></p>";
}

function critiqueInlinePermission(w, who) {
  const resources = (w.resources || [])
    .map((r) => "<code>" + esc(r) + "</code>").join(" ");
  const labels = { once: "Allow once", always: "Always allow",
                   reject: "Deny" };
  const styles = { once: "primary", always: "secondary", reject: "danger" };
  return "<p>permission: <strong>" + esc(w.action) + "</strong> "
    + resources + "</p><p>" + ["once", "always", "reject"].map((d) =>
      '<button class="btn ' + styles[d] + " answer-critique-perm"
      + '" data-decision="' + esc(d) + '" data-request="'
      + esc(w.request_id || "") + '" ' + who + ">" + labels[d]
      + "</button>").join(" ") + "</p>";
}

/* The waiting controls are identical for a form and a permission; only the
   click class differs from the live pane's. */
function critiqueInlineControls(w, cid) {
  if (!w) return "";
  const who = 'data-critique="' + esc(cid) + '"';
  if (w.kind === "question") {
    return '<div class="ask"><p class="muted">'
      + esc(w.title || "needs an answer") + "</p>" + critiqueInlineFields(w)
      + critiqueInlineSubmit(w, "answer-critique-form", who) + "</div>";
  }
  return '<div class="ask">' + critiqueInlinePermission(w, who) + "</div>";
}

function critiqueInlineStatus(key, text, bad, kind) {
  const refs = state.proposals.inline[key];
  if (!refs) return;
  refs.status.textContent = text || "";
  refs.status.className = "status-line" + (bad ? " err" : "");
  refs.status.dataset.kind = kind || "";
}

function mountCritiqueEntry(c) {
  const key = "critique:" + c.id;
  let refs = state.proposals.inline[key];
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
    refs = state.proposals.inline[key] = {
      section: section, meta: meta, transcript: transcript,
      controls: controls, status: status, tried: false,
    };
  }
  return refs;
}

function removeCritiqueEntry(key) {
  const refs = state.proposals.inline[key];
  if (refs) refs.section.remove();
  delete state.proposals.inline[key];
  delete state.proposals.inlineId[key];
  delete state.proposals.inlineStatus[key];
}

/* A page change drops every watched block; the next render mounts the
   parked ones again. The signature resets so the chip labels are recomputed
   from the empty mount map instead of keeping a stale Hide text. */
function clearCritiqueEntries() {
  Object.keys(state.proposals.inline).forEach(removeCritiqueEntry);
  state.proposals.sig = "";
}

/* A parked critique mounts its inline answer card on its own; a block that
   already exists stays mounted -- an answer left it running, a watch opened
   it, a view keeps the output -- until Hide or a page change drops it. The
   refs survive a tick, so the node (and any typed text) is not rebuilt. */
function mountParkedCritiques() {
  const crits = state.proposals.critiques || {};
  const seen = {};
  Object.keys(crits).forEach((repo) => {
    const c = crits[repo];
    if (!c || !c.id) return;
    const key = "critique:" + c.id;
    if (c.status !== "parked" && !state.proposals.inline[key]) return;
    seen[key] = true;
    const refs = mountCritiqueEntry(c);
    if (state.proposals.inlineStatus[key] === undefined)
      state.proposals.inlineStatus[key] = c.status;
    const group = Array.from(
      document.querySelectorAll("#proposal-cards .proposal-group"))
      .find((s) => s.dataset.repo === repo);
    const host = group && group.querySelector(".inline-host");
    if (host && refs.section.parentNode !== host)
      host.appendChild(refs.section);
  });
  Object.keys(state.proposals.inline).forEach((key) => {
    if (!seen[key]) removeCritiqueEntry(key);
  });
}

/* The block's status chip and cost: painted from a live read, or from the
   record status while a fresh mount waits for its first fetch. */
function paintCritiqueMeta(key, status, cost) {
  const refs = state.proposals.inline[key];
  if (!refs) return;
  refs.meta.innerHTML = '<span class="chip ' + critiqueChipClass(status)
    + '">' + esc(status) + '</span> <span class="muted">$'
    + Number(cost || 0).toFixed(2) + "</span>";
}

/* Reconcile the card in place. The transcript, status chip and cost are
   repainted on every poll; the controls are NOT. Rebuilding them would wipe
   typed text, reset a select and steal focus, and the click handler would
   then submit the repainted DOM (a silent wrong answer). Controls are
   rebuilt only when the waiting identity changes. Only a parked critique
   renders waiting controls: a running or finished block is read-only,
   whatever a transient read carries. */
function updateCritiqueInline(cid, live) {
  const key = "critique:" + cid;
  const refs = state.proposals.inline[key];
  if (!refs) return key;
  // A failed read keeps the last render; its status carries the error.
  if (!live) return key;
  // A successful read clears a live-read error the poll reported. An
  // answer-stage refusal is not the poll's to clear: the reply did not land,
  // and a read success must not wipe the evidence that it did not.
  if (refs.status.dataset.kind !== "answer")
    critiqueInlineStatus(key, "", false);
  const status = live.status || state.proposals.inlineStatus[key] || "running";
  state.proposals.inlineStatus[key] = status;
  const cost = typeof live.cost === "number" ? live.cost : 0;
  paintCritiqueMeta(key, status, cost);
  refs.transcript.textContent =
    (live.messages || []).map(critiqueInlineLine).join("\n")
    || "(no messages yet)";
  const waiting = status === "parked" ? (live.waiting || null) : null;
  // The kind is part of the identity: a question and a permission whose id
  // fields are both missing must not collapse into the same key.
  const identity = waiting
    ? waiting.kind + ":" + (waiting.form_id || waiting.request_id || "")
    : "";
  if (state.proposals.inlineId[key] !== identity) {
    state.proposals.inlineId[key] = identity;
    // A refusal named the identity on screen; a new one has moved on.
    critiqueInlineStatus(key, "", false);
    refs.controls.innerHTML = critiqueInlineControls(waiting, cid);
  }
  return key;
}

async function loadCritiqueLive() {
  clearTimeout(state.proposals.inlineTimer);
  state.proposals.inlineTimer = null;
  if (state.page !== "proposals") return;
  // One pass at a time. A call arriving mid-pass (the tick, the toggle, the
  // post-answer refresh) leaves a note instead of starting a second chain:
  // the single owner re-runs so a block mounted by that call still gets its
  // first read, and only it arms the one timer.
  if (state.proposals.liveBusy) {
    state.proposals.liveAgain = true;
    return;
  }
  state.proposals.liveBusy = true;
  state.proposals.liveAgain = false;
  try {
    const keys = Object.keys(state.proposals.inline);
    for (const key of keys) {
      const refs = state.proposals.inline[key];
      // A Hide, the seen sweep or a page change can drop the entry while an
      // earlier key's fetch is outstanding: skip it before its check and
      // its fetch (an unguarded attempt would throw and abort the pass).
      if (!refs) continue;
      // A terminal block is read once: a transcript that landed or a read
      // that failed both settle it; running/parked keep polling.
      if (refs && refs.tried
          && (state.proposals.inlineStatus[key] === "done"
              || state.proposals.inlineStatus[key] === "failed")) continue;
      const cid = key.slice("critique:".length);
      let live = null;
      try {
        const resp = await fetch("/api/critiques/" + encodeURIComponent(cid)
          + "/live");
        const text = await resp.text();
        if (resp.ok) live = JSON.parse(text);
        else critiqueInlineStatus(key, "live fetch failed: " + text, true);
      } catch (err) {
        critiqueInlineStatus(key, "live unreachable: " + err.message, true);
      }
      refs.tried = true;
      updateCritiqueInline(cid, live);
    }
    const again = state.proposals.liveAgain;
    state.proposals.liveAgain = false;
    // The 2 s cadence lives only while a mounted block is live or parked; a
    // terminal block read once stops it (a failed terminal read keeps the
    // error on its status line and stops too).
    const polling = keys.some((key) => {
      const refs = state.proposals.inline[key];
      if (!refs) return false;
      const status = state.proposals.inlineStatus[key];
      return status === "running" || status === "parked";
    });
    if (state.page !== "proposals") return;
    if (again) state.proposals.inlineTimer = setTimeout(loadCritiqueLive, 0);
    else if (polling)
      state.proposals.inlineTimer = setTimeout(loadCritiqueLive, 2000);
  } finally {
    state.proposals.liveBusy = false;
  }
}

/* Watch live / Hide / View output: mount a read-only block for a critique
   that has no answer card, or drop the block this button names. Mounting
   paints the record's state at once, then fetches; the block polls only
   while it stays live. */
async function toggleCritiqueWatch(btn) {
  const cid = btn.dataset.watch;
  const key = "critique:" + cid;
  const crit = critiqueById(cid);
  if (!crit) return;
  if (state.proposals.inline[key]) {
    removeCritiqueEntry(key);
    btn.textContent = critiqueWatchLabel(crit, false);
  } else {
    const refs = mountCritiqueEntry(crit);
    const group = btn.closest(".proposal-group");
    const host = group && group.querySelector(".inline-host");
    if (host) host.appendChild(refs.section);
    state.proposals.inlineStatus[key] = crit.status;
    paintCritiqueMeta(key, crit.status, 0);
    btn.textContent = "Hide";
  }
  await busy(btn, () => loadCritiqueLive());
}

function onCritiqueAnswer(btn) {
  const cid = btn.dataset.critique;
  const key = "critique:" + cid;
  if (btn.classList.contains("answer-critique-form")) {
    const box = btn.closest(".inline-entry");
    const answer = {};
    let empty = false;
    if (box) box.querySelectorAll("[data-key]").forEach((field) => {
      if (!field.value.trim()) empty = true;
      answer[field.dataset.key] = field.value;
    });
    if (empty) {
      critiqueInlineStatus(key, "answer every field before submitting", true);
      return;
    }
    // Send the identity that was displayed; the server refuses a stale one.
    postCritiqueAnswer(cid, { answer: answer,
                              form_id: btn.dataset.form || "" });
    return;
  }
  if (btn.classList.contains("answer-critique-perm"))
    postCritiqueAnswer(cid, { decision: btn.dataset.decision,
                              request_id: btn.dataset.request || "" });
}

/* One reply at a time: a double click must not send a second POST, whose
   409 would paint "answer refused" over the first's success. */
async function postCritiqueAnswer(cid, body) {
  const key = "critique:" + cid;
  if (state.proposals.inlinePending[key]) return;
  state.proposals.inlinePending[key] = true;
  // A fresh submit owns the entry's status: it clears the refusal the last
  // successful read deliberately left standing.
  critiqueInlineStatus(key, "", false);
  const refs = state.proposals.inline[key];
  const buttons = refs
    ? Array.from(refs.controls.querySelectorAll("button")) : [];
  buttons.forEach((b) => { b.disabled = true; });
  try {
    let resp;
    try {
      resp = await fetch("/api/critiques/" + encodeURIComponent(cid)
        + "/answer", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
    } catch (err) {
      critiqueInlineStatus(key, "answer failed: " + err.message, true, "answer");
      return;
    }
    const text = await resp.text();
    if (!resp.ok) {
      critiqueInlineStatus(key, "answer refused: " + text, true, "answer");
      // A 409 means this form/request is no longer the pending one; repaint
      // now instead of waiting out the 2 s poll. The controls stay, so the
      // typed values survive for a look or a retry.
      if (resp.status === 409) loadCritiqueLive();
      return;
    }
    // The answer landed: drop the rendered controls at once so a double
    // click cannot submit a stale identity. The recorded identity stays:
    // an in-flight poll that read the answered question carries the same
    // id, finds the same identity and cannot rebuild the controls; a
    // genuinely new question carries a new id and rebuilds normally.
    critiqueInlineStatus(key, "", false);
    const fresh = state.proposals.inline[key];
    if (fresh) fresh.controls.innerHTML = "";
    loadCritiqueLive();
    loadProposals();
  } finally {
    delete state.proposals.inlinePending[key];
    // A failed reply leaves the controls in place: re-enable them so the
    // human can retry. After a success they are detached, harmlessly.
    buttons.forEach((b) => { b.disabled = false; });
  }
}

$("proposal-sync").addEventListener("click", () => syncProposals(false));
$("critique-start").addEventListener("click", startCritique);
$("proposal-apps").addEventListener("click", onAppClick);
$("proposal-cards").addEventListener("click", onProposalAction);
if ($("proposals-active"))
  $("proposals-active").addEventListener("click", toggleActive);
if ($("proposals-finished"))
  $("proposals-finished").addEventListener("click", toggleFinished);
if ($("proposals-decided"))
  $("proposals-decided").addEventListener("click", toggleDecided);
if ($("proposals-show-all"))
  $("proposals-show-all").addEventListener("click", toggleAll);
if ($("proposal-show-all"))
  $("proposal-show-all").addEventListener("click", toggleOpen);
if ($("patterns-list"))
  $("patterns-list").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-retire]");
    if (btn) retirePattern(btn.dataset.retire || "", btn);
  });

PAGES.proposals = { onShow: syncThenLoad, onTick: loadProposals, keys: {
  j: () => proposalMovePos(1), k: () => proposalMovePos(-1),
  a: approveSelected, d: denySelected, s: () => syncProposals(false) } };
})();
