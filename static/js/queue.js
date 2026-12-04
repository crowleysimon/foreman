(function () {
/* foreman Queue page: app chips as the context and one table of tasks with
   run/prove actions. Probe output is consumed on Review, which owns the
   probe controls and the inline answer card a parked probe mounts. */
"use strict";

state.queue.rows = [];
state.queue.batches = [];
state.queue.repos = [];
state.queue.visible = [];
state.queue.showFinished = false;
state.queue.pos = 0;
state.queue.sig = "";
state.queue.chipsSig = "";
state.queue.running = {};
state.queue.syncing = false;
state.queue.dispatching = false;

/* The states a task cannot leave. A terminal task is not dispatched again:
   the server refuses "cannot re-run terminal task(s)", so the Queue does not
   offer the run the refusal would answer. */
const QUEUE_TERMINAL = ["done", "rejected", "blocked"];

/* The task's final word: done or rejected. Blocked is not a verdict -- it
   is a start that kept being refused -- so a blocked row keeps an enabled
   Run again: the server revives the task and resets its attempt counter. */
const QUEUE_VERDICT = ["done", "rejected"];

/* Findings that end in a human decision rather than a fix, from the queue
   triage: s1-lists-wrap documents a deliberate opt-out and s9-backup-decided
   asks for a policy. GET /api/queue carries only the rule id, so the set is
   explicit here; a decision task keeps its Run/prove actions but says "your
   call" instead of reading as a runnable fix. */
const DECISION_RULES = ["s1-lists-wrap", "s9-backup-decided"];

/* ---- helpers ----------------------------------------------------------- */

/* A guarded fetch: one dead endpoint degrades one value, never the tick. */
async function queueFetch(url) {
  try { return await fetchJSON(url); } catch (e) { return null; }
}

/* The selected row index: always a number inside the rendered rows, even
   before the first load or after the list shrinks. */
function clampQueue(n, len) {
  n = Number(n) || 0;
  return Math.min(Math.max(0, n), Math.max(0, len - 1));
}

function isDecision(r) {
  return DECISION_RULES.indexOf(r.rule_id) >= 0;
}

/* Queue's actions take one app; the shared All selection reports as no app
   so they stay disabled with that reason. */
function selectedApp() {
  return state.app === "All" ? "" : state.app;
}

/* The chip colour for a task status. */
function stateChipClass(status) {
  if (status === "done") return "ok";
  if (status === "rejected" || status === "blocked") return "bad";
  if (status === "pending" || status === "in_progress") return "run";
  return "dim";
}

/* ---- the header -------------------------------------------------------- */

function renderChips() {
  const repos = state.queue.repos || [];
  const sig = state.app + "|" + repos.join(",");
  if (sig === state.queue.chipsSig) return;
  state.queue.chipsSig = sig;
  const box = $("queue-apps");
  box.textContent = "";
  ["All"].concat(repos).forEach((repo) => {
    const cls = state.app === repo ? "app on" : "app";
    const b = el("button", cls, repo);
    b.type = "button";
    b.setAttribute("data-app", repo);
    box.appendChild(b);
  });
}

/* Sync needs one app: while All is selected it is disabled with the reason,
   and an in-flight request owns its button. */
function renderSync() {
  const app = selectedApp();
  const sync = $("queue-sync");
  if (!state.queue.syncing) {
    sync.disabled = !app;
    sync.title = app ? "Sync this app's findings (s)" : "choose an app";
  }
}

function renderFinished() {
  const n = finishedCount();
  const b = $("queue-finished");
  b.textContent = state.queue.showFinished
    ? "Showing all · hide finished (" + n + ")"
    : "Showing pending · show finished (" + n + ")";
}

/* ---- the table --------------------------------------------------------- */

/* The rows in scope: the selected app's, or every app's while All is on. */
function queueScope() {
  const rows = state.queue.rows || [];
  return state.app === "All" ? rows.slice()
    : rows.filter((r) => r.repo === state.app);
}

/* The default view is pending only; the toggle reveals the finished. */
function visibleRows() {
  const scope = queueScope();
  if (state.queue.showFinished) return scope;
  return scope.filter((r) => r.status === "pending");
}

function finishedCount() {
  return queueScope().filter((r) => QUEUE_TERMINAL.indexOf(r.status) >= 0).length;
}

/* A cheap signature of what the rows show. An unchanged tick keeps the
   current DOM instead of repainting it every 2 s. */
function queueSig(rows) {
  return JSON.stringify([state.app, state.queue.showFinished,
    rows.map((r) => [r.id, r.repo, r.status, r.attempts, r.severity,
                     r.summary, r.source, r.last_error, queueAppBusy(r.repo)])]);
}

function renderRows(rows) {
  const tbody = document.querySelector("#queue-rows tbody");
  if (!rows.length) {
    const msg = state.app === "All"
      ? "No pending tasks — choose an app to Sync."
      : "No pending tasks for " + state.app
        + " — Sync findings.";
    tbody.innerHTML = '<tr><td colspan="5"><div class="empty">'
      + esc(msg) + "</div></td></tr>";
    return;
  }
  tbody.innerHTML = rows.map((r) => {
    const dec = isDecision(r);
    const stateText = dec ? "your call" : r.status;
    const stateCls = dec ? "chip warn" : "chip " + stateChipClass(r.status);
    const done = QUEUE_TERMINAL.indexOf(r.status) >= 0;
    const verdict = QUEUE_VERDICT.indexOf(r.status) >= 0;
    const busy = queueAppBusy(r.repo);
    const who = 'data-task="' + esc(r.id) + '" data-repo="' + esc(r.repo) + '"';
    // A busy repo refuses any dispatch, so the buttons say why before the
    // click instead of surfacing the raw 409. Still labelled, never hidden.
    const stop = busy
      ? ' disabled title="a batch is already active for this app"'
      : (verdict ? ' disabled title="task is finished"' : "");
    // Why the row stopped, when the latest batch entry for it failed: the
    // refusal note that used to live only on the Runs page. One clamped
    // line; the full text is the title.
    const why = r.last_error
      ? '<div class="task-error" title="' + esc(r.last_error) + '">'
        + esc(r.last_error) + "</div>"
      : "";
    const actions = '<button class="btn secondary" type="button" '
      + 'data-action="run" ' + who + stop + ">"
      + (done || r.attempts > 0 ? "Run again" : "Run") + "</button>"
      + (done ? ""
              : '<button class="btn secondary" type="button" '
                + 'data-action="prove" ' + who + stop + ">prove</button>");
    return '<tr data-task="' + esc(r.id) + '" data-repo="' + esc(r.repo) + '">'
      + '<td><div class="task-summary" title="' + esc(r.summary) + '">'
      + esc(r.summary) + '</div><div class="sub mono">' + esc(r.id)
      + "</div>" + why + "</td>"
      + '<td><span class="chip dim">' + esc(r.severity) + "</span></td>"
      + '<td><span class="chip dim">' + esc(r.source) + "</span></td>"
      + '<td><span class="' + stateCls + '">' + esc(stateText)
      + "</span></td>"
      + "<td>" + actions + "</td></tr>";
  }).join("");
  markPos();
}

function markPos() {
  document.querySelectorAll("#queue-rows tbody tr[data-task]")
    .forEach((tr, i) => {
      tr.classList.toggle("on", i === state.queue.pos);
    });
}

/* ---- rendering --------------------------------------------------------- */

function renderQueue() {
  renderChips();
  renderSync();
  renderQueueDispatch();
  renderQueueDispatchAll();
  renderFinished();
  const rows = visibleRows();
  state.queue.visible = rows;
  state.queue.pos = clampQueue(state.queue.pos, rows.length);
  const sig = queueSig(rows);
  if (sig !== state.queue.sig) {
    state.queue.sig = sig;
    renderRows(rows);
  } else {
    markPos();
  }
}

function selectApp(app) {
  if (!app || app === state.app) return;
  state.queue.pos = 0;
  state.queue.sig = "";
  setApp(app);
  renderQueue();
}

function onAppClick(e) {
  const btn = e.target.closest("button[data-app]");
  if (!btn) return;
  selectApp(btn.dataset.app || "");
}

function toggleFinished() {
  state.queue.showFinished = !state.queue.showFinished;
  state.queue.pos = 0;
  state.queue.sig = "";
  renderQueue();
}

function movePos(delta) {
  const rows = state.queue.visible || [];
  if (!rows.length) return;
  state.queue.pos = clampQueue(state.queue.pos + delta, rows.length);
  markPos();
}

/* ---- loading ----------------------------------------------------------- */

async function loadQueue() {
  const [queue, probes, batches] = await Promise.all([
    queueFetch("/api/queue"), queueFetch("/api/probes"),
    queueFetch("/api/batches"),
  ]);
  if (!Array.isArray(queue)) return;   // a failed tick keeps the list
  state.queue.rows = queue;
  if (Array.isArray(batches)) state.queue.batches = batches;
  if (probes) {
    state.queue.repos = (probes && probes.repos) || state.queue.repos || [];
  }
  renderQueue();
}

/* ---- actions ----------------------------------------------------------- */

/* Dispatch-all is the task list's primary action: it starts every pending
   task of the selected app as one batch, run one after another on Runs.
   The count and the busy state are computed from the same rows the table
   shows, so the button can say why it is not ready before the click. */
function queuePendingCount(app) {
  return (state.queue.rows || []).filter(
    (r) => r.repo === app && r.status === "pending").length;
}

/* The server's guard is one batch per repo, not one session: a queued-only
   batch refuses a second dispatch with "a batch is already active" exactly
   like a running one, so the busy model counts the waiting state too. */
function queueAppBusy(app) {
  return (state.queue.batches || []).some((b) => b.repo === app
    && (b.running || b.parked || b.needs_answer
        || (b.entries || []).some((e) => e.status === "queued")));
}

function renderQueueDispatch() {
  const btn = $("queue-dispatch");
  if (!btn || state.queue.dispatching) return;
  const app = selectedApp();
  if (!app) {
    btn.textContent = "Dispatch — choose an app";
    btn.title = "choose an app";
    btn.disabled = true;
    return;
  }
  const n = queuePendingCount(app);
  const busy = queueAppBusy(app);
  btn.textContent = n
    ? "Dispatch " + n + " pending task" + (n === 1 ? "" : "s")
    : "Dispatch pending tasks";
  btn.title = busy
    ? "a batch is already active (running or waiting for a slot)"
    : (n ? "start every pending task as one sequential batch"
         : "nothing pending");
  btn.disabled = busy || n === 0;
}

/* The all-apps action needs no chip: it is enabled by any app's pending
   tasks, and the shared dispatching guard keeps one dispatch at a time. */
function queueAnyPending() {
  return (state.queue.rows || []).some((r) => r.status === "pending");
}

function renderQueueDispatchAll() {
  const btn = $("queue-dispatch-all");
  if (!btn || state.queue.dispatching) return;
  const any = queueAnyPending();
  btn.title = any ? "queue every app's pending tasks as one batch each"
                  : "nothing pending";
  btn.disabled = !any;
}

async function dispatchAll() {
  const app = selectedApp();
  if (!app || !queuePendingCount(app) || state.queue.dispatching) return;
  if (queueAppBusy(app)) {
    setStatus("queue-status", "a batch is already active for " + app, "err");
    return;
  }
  requestNotify();
  const btn = $("queue-dispatch");
  state.queue.dispatching = true;
  try {
    await busy(btn, async () => {
      setStatus("queue-status", "dispatching " + app + "…");
      let d = null;
      try {
        d = await fetchJSON("/api/batches/dispatch", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ repo: app }),
        });
      } catch (err) {
        setStatus("queue-status", "dispatch refused: " + err.message, "err");
        return;
      }
      setStatus("queue-status", d.tasks + " task(s) dispatched — "
        + d.batch + (d.waiting ? " (waiting for a slot)"
                               : " (watch it on Runs)"), "ok");
      await loadQueue();
    });
  } finally {
    state.queue.dispatching = false;
    renderQueueDispatch();
  }
}

/* Queue every app's pending work in one POST. Nothing starts here: each new
   batch waits its turn, and the tick starts it as a session slot frees. */
async function dispatchAllApps() {
  if (!queueAnyPending() || state.queue.dispatching) return;
  requestNotify();
  const btn = $("queue-dispatch-all");
  state.queue.dispatching = true;
  try {
    await busy(btn, async () => {
      setStatus("queue-status", "dispatching every app's pending tasks…");
      let d = null;
      try {
        d = await fetchJSON("/api/batches/dispatch", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ all: true }),
        });
      } catch (err) {
        setStatus("queue-status", "dispatch all refused: " + err.message, "err");
        return;
      }
      const batches = (d && d.batches) || [];
      const skipped = (d && d.skipped) || [];
      if (!batches.length) {
        // Nothing queued must not read as a happy "queued 0 batch(es)":
        // name why each app was skipped, once per distinct reason. setStatus
        // writes textContent, so the reasons cannot inject markup.
        const reasons = [];
        skipped.forEach((s) => {
          if (reasons.indexOf(s.why) < 0) reasons.push(s.why);
        });
        setStatus("queue-status", skipped.length
          ? "nothing queued — " + skipped.length + " app(s) skipped: "
            + reasons.join("; ")
          : "nothing queued — no app has pending tasks", "err");
        await loadQueue();
        return;
      }
      const tasks = batches.reduce((n, b) => n + b.tasks, 0);
      setStatus("queue-status", "queued " + batches.length
        + " batch(es) across " + batches.length + " app(s) — "
        + tasks + " task(s)"
        + (skipped.length ? " · " + skipped.length + " skipped" : ""), "ok");
      await loadQueue();
    });
  } finally {
    state.queue.dispatching = false;
    renderQueueDispatch();
    renderQueueDispatchAll();
  }
}

async function syncFindings() {
  const app = selectedApp();
  if (!app || state.queue.syncing) return;
  const btn = $("queue-sync");
  state.queue.syncing = true;
  try {
    await busy(btn, async () => {
      setStatus("queue-status", "syncing " + app + "…");
      let rows;
      try {
        rows = await fetchJSON("/api/queue/sync", {
          method: "POST", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ repo: app }),
        });
      } catch (err) {
        setStatus("queue-status", "sync refused: " + err.message, "err");
        return;
      }
      setStatus("queue-status", "synced " + app + " — "
        + ((rows && rows.length) || 0) + " task(s) on its queue", "ok");
      await loadQueue();
    });
  } finally {
    state.queue.syncing = false;
    renderSync();
  }
}

/* One request per task at a time: a double click must not dispatch twice. */
async function runTask(repo, task, btn) {
  const key = "run:" + repo + ":" + task;
  if (state.queue.running[key]) return;
  if (queueAppBusy(repo)) {
    setStatus("queue-status", "a batch is already active for " + repo, "err");
    return;
  }
  requestNotify();
  state.queue.running[key] = true;
  const go = async () => {
    setStatus("queue-status", "dispatching " + task + "…");
    let d;
    try {
      d = await fetchJSON("/api/batches/dispatch", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo: repo, tasks: [task] }),
      });
    } catch (err) {
      setStatus("queue-status", "dispatch refused: " + err.message, "err");
      return;
    }
    setStatus("queue-status", task + " queued — " + (d && d.batch), "ok");
    await loadQueue();
  };
  try {
    if (btn) await busy(btn, go); else await go();
  } finally {
    delete state.queue.running[key];
  }
}

async function proveTask(repo, task, btn) {
  const key = "prove:" + repo + ":" + task;
  if (state.queue.running[key]) return;
  if (queueAppBusy(repo)) {
    setStatus("queue-status", "a batch is already active for " + repo, "err");
    return;
  }
  state.queue.running[key] = true;
  const go = async () => {
    setStatus("queue-status", "proving " + task + "…");
    let d;
    try {
      d = await fetchJSON("/api/queue/prove", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo: repo, task: task }),
      });
    } catch (err) {
      setStatus("queue-status", "prove refused: " + err.message, "err");
      return;
    }
    setStatus("queue-status", "proving " + (d && d.task)
      + " — the proof run starts on the next tick", "ok");
  };
  try {
    if (btn) await busy(btn, go); else await go();
  } finally {
    delete state.queue.running[key];
  }
}

function runButton(task) {
  return Array.from($("queue-rows")
    .querySelectorAll('button[data-action="run"]'))
    .find((b) => b.dataset.task === task) || null;
}

function runSelected() {
  const rows = state.queue.visible || [];
  const row = rows[clampQueue(state.queue.pos, rows.length)] || null;
  // A verdict task (done/rejected) is not dispatched again: the server
  // refuses it, and the row's Run button is disabled for the same reason.
  // A blocked row IS dispatchable: the server revives it.
  if (!row || QUEUE_VERDICT.indexOf(row.status) >= 0) return;
  runTask(row.repo, row.id, runButton(row.id));
}

function onRowAction(e) {
  const btn = e.target.closest("button[data-action]");
  if (!btn) return;
  const i = (state.queue.visible || [])
    .findIndex((r) => r.id === btn.dataset.task);
  if (i >= 0) {
    state.queue.pos = i;
    markPos();
  }
  if (btn.dataset.action === "run")
    runTask(btn.dataset.repo, btn.dataset.task, btn);
  else
    proveTask(btn.dataset.repo, btn.dataset.task, btn);
}

$("queue-apps").addEventListener("click", onAppClick);
$("queue-dispatch").addEventListener("click", dispatchAll);
$("queue-dispatch-all").addEventListener("click", dispatchAllApps);
$("queue-rows").addEventListener("click", onRowAction);
$("queue-sync").addEventListener("click", syncFindings);
$("queue-finished").addEventListener("click", toggleFinished);

/* Entering the page syncs the selected app first: confirmations made on
   Review become tasks here, and opening the page should not be the thing
   that makes them appear. Quiet -- the Sync button stays the visible retry. */
async function openQueue() {
  const app = selectedApp();
  if (app) {
    try {
      await fetchJSON("/api/queue/sync", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo: app }),
      });
    } catch (e) { /* the button's refusal stays the visible path */ }
  }
  await loadQueue();
}

PAGES.queue = { onShow: openQueue, onTick: loadQueue, keys: {
  j: () => movePos(1), k: () => movePos(-1),
  Enter: runSelected, s: syncFindings } };
})();
