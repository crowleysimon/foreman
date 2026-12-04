(function () {
/* foreman Plans page: read-only visibility into the leftovers superpowers
   leaves in each app's markdown, plus three actions: dispatch a plan task,
   triage a handover leftover, and mark a checklist (or stale item) done.
   The server owns the scan and the queue/proposal joins; this page only
   renders them and keeps its selection across polls. */
"use strict";

state.plans.items = state.plans.items || {};
state.plans.repos = state.plans.repos || [];
state.plans.visible = state.plans.visible || [];
state.plans.pos = state.plans.pos || 0;
state.plans.sig = state.plans.sig || "";
state.plans.chipsSig = state.plans.chipsSig || "";
state.plans.showDone = !!state.plans.showDone;
state.plans.app = state.plans.app || "All";
state.plans.busy = false;
state.plans.lastLoad = 0;

const PLAN_TERMINAL = ["done", "rejected"];

function plansStatusClass(status) {
  if (status === "done") return "ok";
  if (status === "rejected" || status === "blocked") return "bad";
  if (status === "pending" || status === "in_progress") return "run";
  return "dim";
}

function plansKindLabel(kind) {
  if (kind === "plan_task") return "plan task";
  if (kind === "handover_leftover") return "handover";
  return "checklist";
}

function plansChip(it) {
  if (it.done) return '<span class="chip ok">done</span>';
  if (it.task_status) {
    return '<span class="chip ' + plansStatusClass(it.task_status) + '">'
      + esc(it.task_status) + "</span>";
  }
  if (it.proposal_status) {
    const cls = it.proposal_status === "denied" ? "bad"
      : it.proposal_status === "approved" ? "ok" : "run";
    return '<span class="chip ' + cls + '">proposal '
      + esc(it.proposal_status) + "</span>";
  }
  return "";
}

function plansCanDispatch(it) {
  return !!it.dispatchable && !it.done
    && PLAN_TERMINAL.indexOf(it.task_status) < 0
    && it.task_status !== "pending" && it.task_status !== "in_progress";
}

function plansCanTriage(it) {
  return !!it.triageable && !it.done && !it.proposal_status;
}

function plansButtons(it) {
  const id = ' data-id="' + esc(it.id) + '"';
  const out = [];
  if (it.kind === "plan_task") {
    if (plansCanDispatch(it))
      out.push('<button class="btn primary" type="button" data-action="dispatch"'
        + id + ">" + (it.task_status === "blocked" ? "Retry" : "Dispatch")
        + "</button>");
    else if (it.task_status === "pending" || it.task_status === "in_progress")
      out.push('<button class="btn secondary" type="button" disabled'
        + ' title="already queued">Queued</button>');
  }
  if (it.kind === "handover_leftover" && plansCanTriage(it))
    out.push('<button class="btn secondary" type="button" data-action="triage"'
      + id + ">Triage</button>");
  if (it.done)
    out.push('<button class="btn secondary" type="button" data-action="reopen"'
      + id + ">Reopen</button>");
  else
    out.push('<button class="btn secondary" type="button" data-action="done"'
      + id + ' title="mark this leftover done without editing the app repo"'
      + ">Done</button>");
  out.push('<button class="btn link" type="button" data-action="open"'
    + id + ">Open</button>");
  return out.join("");
}

function plansScope() {
  const app = state.plans.app === "All" ? null : state.plans.app;
  const out = [];
  const repos = app ? [app] : state.plans.repos;
  for (const repo of repos) {
    for (const it of (state.plans.items[repo] || [])) {
      if (!state.plans.showDone && it.done) continue;
      out.push(it);
    }
  }
  return out;
}

function plansSig(items) {
  return JSON.stringify([
    state.plans.app, state.plans.showDone,
    items.map((it) => [it.id, it.done, it.task_status, it.proposal_status,
                       it.title, it.source_path, it.line_no]),
  ]);
}

function renderPlansChips() {
  const box = $("plans-apps");
  if (!box) return;
  const sig = state.plans.app + "|" + state.plans.repos.join(",");
  if (sig === state.plans.chipsSig) return;
  state.plans.chipsSig = sig;
  box.textContent = "";
  ["All"].concat(state.plans.repos).forEach((repo) => {
    const cls = state.plans.app === repo ? "app on" : "app";
    const b = el("button", cls, repo);
    b.type = "button";
    b.setAttribute("data-app", repo);
    box.append(b);
  });
}

function renderPlansRows(items) {
  const box = $("plans-list");
  if (!box) return;
  if (!items.length) {
    box.innerHTML = '<div class="empty">'
      + esc(state.plans.showDone ? "No leftovers in this view."
        : "Nothing open. Nice.") + "</div>";
    return;
  }
  let html = "";
  let lastRepo = null;
  items.forEach((it, index) => {
    if (it.repo !== lastRepo) {
      lastRepo = it.repo;
      html += '<div class="plans-repo">' + esc(it.repo) + "</div>";
    }
    html += '<div class="plans-row row' + (index === state.plans.pos ? " on" : "")
      + '" data-id="' + esc(it.id) + '">'
      + '<div class="plans-main"><div class="plans-title-line">'
      + '<span class="chip dim">' + esc(plansKindLabel(it.kind)) + "</span>"
      + '<b class="plans-title">' + esc(it.title) + "</b>"
      + plansChip(it) + "</div>"
      + '<div class="plans-meta muted">' + esc(it.source_path) + ":"
      + esc(it.line_no) + "</div></div>"
      + '<div class="plans-actions">' + plansButtons(it) + "</div></div>";
  });
  box.innerHTML = html;
}

function renderPlansPane(items) {
  const pane = $("plans-pane");
  if (!pane) return;
  const it = items[state.plans.pos];
  if (!it) {
    pane.hidden = true;
    return;
  }
  pane.hidden = false;
  $("plans-pane-title").textContent = it.title;
  $("plans-pane-meta").textContent = it.repo + " · "
    + plansKindLabel(it.kind) + " · " + it.source_path + ":" + it.line_no;
  $("plans-pane-detail").textContent = it.detail || it.title;
  $("plans-pane-actions").innerHTML = plansButtons(it);
}

function renderPlans() {
  renderPlansChips();
  const items = plansScope();
  state.plans.visible = items;
  state.plans.pos = Math.max(0, Math.min(state.plans.pos,
    Math.max(0, items.length - 1)));
  const showDone = $("plans-show-done");
  if (showDone) {
    showDone.textContent = state.plans.showDone ? "Hide done" : "Show done";
    showDone.setAttribute("aria-pressed", state.plans.showDone ? "true" : "false");
  }
  const sig = plansSig(items);
  if (sig !== state.plans.sig) {
    state.plans.sig = sig;
    renderPlansRows(items);
  } else {
    document.querySelectorAll("#plans-list .plans-row").forEach((row, i) => {
      row.classList.toggle("on", i === state.plans.pos);
    });
  }
  renderPlansPane(items);
}

async function loadFactory() {
  try {
    const [fData, qData] = await Promise.all([
      fetchJSON("/api/factory"),
      fetchJSON("/api/probes"),
    ]);
    const repos = (qData && Array.isArray(qData.repos)) ? qData.repos : state.plans.repos;
    renderFactory(fData || {}, repos || []);
  } catch (e) {
    /* keep existing bar state on transient poll errors */
  }
}

function renderFactory(data, repos) {
  const sel = $("factory-repo");
  if (sel) {
    const prev = sel.value;
    const list = (repos || []).slice().sort();
    sel.textContent = "";
    list.forEach((name) => {
      const opt = document.createElement("option");
      opt.value = name;
      opt.textContent = name;
      sel.appendChild(opt);
    });
    if (state.app && state.app !== "All" && list.indexOf(state.app) >= 0)
      sel.value = state.app;
    else if (prev && list.indexOf(prev) >= 0)
      sel.value = prev;
  }
  const inp = $("factory-prompt");
  if (inp) {
    inp.placeholder = state.app && state.app !== "All"
      ? "Plan a feature or fix for " + state.app + "…"
      : "Describe a feature or milestone to plan and queue…";
  }
  const box = $("factory-unreg");
  if (!box) return;
  const unreg = Array.isArray(data.unregistered) ? data.unregistered : [];
  if (!unreg.length) {
    box.textContent = "";
    return;
  }
  box.innerHTML = '<span class="muted">Planned apps:</span> ' + unreg.map((u) =>
    '<button class="btn secondary" type="button" data-bootstrap="'
    + esc(u.name) + '">Bootstrap ' + esc(u.name) + "</button>"
  ).join(" ");
}

async function runFactoryPlan() {
  const sel = $("factory-repo");
  const inp = $("factory-prompt");
  const btn = $("factory-plan-btn");
  const repo = sel ? sel.value : "";
  const prompt = inp ? inp.value.trim() : "";
  if (!repo || !prompt) {
    setStatus("plans-status", "choose an app and enter a feature prompt", "warn");
    return;
  }
  try {
    await busy(btn, async () => {
      setStatus("plans-status", "planning feature for " + repo + "…");
      const d = await fetchJSON("/api/factory/plan", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ repo: repo, prompt: prompt, queue_tasks: true }),
      });
      const job = d && d.job;
      if (job && job.status === "done") {
        if (inp) inp.value = "";
        setStatus("plans-status", "planned " + (job.plan_path || "")
          + " (" + ((job.queued_tasks || []).length) + " task(s) queued)", "ok");
      } else {
        setStatus("plans-status", "plan failed: "
          + ((job && job.note) || "unknown error"), "err");
      }
      await loadPlans();
    });
  } catch (e) {
    setStatus("plans-status", "plan failed: "
      + (e && e.message ? e.message : e), "err");
  }
}

async function runFactoryBootstrap(name, btn) {
  if (!name) return;
  try {
    await busy(btn, async () => {
      setStatus("plans-status", "bootstrapping " + name + "…");
      await fetchJSON("/api/factory/bootstrap", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name: name }),
      });
      setStatus("plans-status", "bootstrapped " + name + " and registered in foreman.json", "ok");
      await loadPlans();
    });
  } catch (e) {
    setStatus("plans-status", "bootstrap failed: "
      + (e && e.message ? e.message : e), "err");
  }
}

async function loadPlans() {
  state.plans.lastLoad = Date.now();
  try {
    const d = await fetchJSON("/api/plans");
    state.plans.items = (d && typeof d === "object") ? d : {};
    state.plans.repos = Object.keys(state.plans.items).sort();
    if (state.app && state.app !== "All" && state.plans.repos.indexOf(state.app) >= 0)
      state.plans.app = state.app;
    else if (state.app === "All")
      state.plans.app = "All";
    else if (state.plans.app !== "All"
        && state.plans.repos.indexOf(state.plans.app) < 0)
      state.plans.app = "All";
    renderPlans();
  } catch (e) {
    setStatus("plans-status", "Failed to load plans: "
      + (e && e.message ? e.message : e), "err");
  }
  loadFactory();
}

async function refreshPlans() {
  const btn = $("plans-refresh");
  try {
    await busy(btn, async () => {
      setStatus("plans-status", "re-reading the documents…");
      await fetchJSON("/api/plans/refresh", { method: "POST" });
      await loadPlans();
      setStatus("plans-status", "refreshed", "ok");
    });
  } catch (e) {
    setStatus("plans-status", "refresh failed: "
      + (e && e.message ? e.message : e), "err");
  }
}

function findPlanItem(id) {
  return (state.plans.visible || []).find((it) => it.id === id) || null;
}

function selectPlan(id) {
  const i = (state.plans.visible || []).findIndex((it) => it.id === id);
  if (i >= 0) {
    state.plans.pos = i;
    renderPlans();
  }
}

function moveSel(delta) {
  const items = state.plans.visible || [];
  if (!items.length) return;
  state.plans.pos = Math.max(0, Math.min(items.length - 1,
    state.plans.pos + delta));
  renderPlans();
}

async function openDoc(it) {
  // Open synchronously from the click, before the fetch: a popup opened after
  // an await is blocked by every current browser.
  const w = window.open("", "_blank");
  if (!w) {
    setStatus("plans-status", "popup blocked — allow popups for this page", "warn");
    return;
  }
  try {
    const d = await fetchJSON("/api/file?repo=" + encodeURIComponent(it.repo)
      + "&path=" + encodeURIComponent(it.source_path));
    w.document.title = it.repo + " · " + it.source_path;
    w.document.body.textContent = "";
    const pre = w.document.createElement("pre");
    pre.style.whiteSpace = "pre-wrap";
    pre.style.font = "13px/1.5 ui-monospace, Menlo, monospace";
    pre.style.padding = "16px";
    pre.textContent = (d && d.content) || "";
    w.document.body.append(pre);
  } catch (e) {
    try { w.close(); } catch (ignored) { /* already closed */ }
    setStatus("plans-status", "could not open " + it.source_path + ": "
      + (e && e.message ? e.message : e), "err");
  }
}

async function runPlansAction(it, action, btn) {
  if (!it || state.plans.busy) return;
  if (action === "open") {
    await openDoc(it);
    return;
  }
  state.plans.busy = true;
  try {
    const go = async () => {
      let d = null;
      try {
        if (action === "dispatch") {
          requestNotify();
          setStatus("plans-status", "dispatching " + it.title + "…");
          d = await fetchJSON("/api/plans/dispatch", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ repo: it.repo, item_id: it.id }),
          });
          setStatus("plans-status", "dispatched — "
            + ((d && d.batch) || "batch queued"), "ok");
        } else if (action === "triage") {
          setStatus("plans-status", "creating a proposal…");
          d = await fetchJSON("/api/plans/triage", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ repo: it.repo, item_id: it.id }),
          });
          setStatus("plans-status", "proposal "
            + ((d && d.proposal_id) || "created") + " — review it on Proposals",
            "ok");
        } else {
          const done = action === "done";
          d = await fetchJSON("/api/plans/checklist", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ repo: it.repo, item_id: it.id, done: done }),
          });
          setStatus("plans-status", done ? "marked done" : "reopened", "ok");
        }
      } catch (e) {
        setStatus("plans-status", action + " failed: "
          + (e && e.message ? e.message : e), "err");
        return;
      }
      await loadPlans();
    };
    if (btn) await busy(btn, go);
    else await go();
  } finally {
    state.plans.busy = false;
  }
}

function primaryPlanAction() {
  const it = state.plans.visible[state.plans.pos];
  if (!it) return;
  if (it.kind === "plan_task" && plansCanDispatch(it))
    return runPlansAction(it, "dispatch");
  if (it.kind === "handover_leftover" && plansCanTriage(it))
    return runPlansAction(it, "triage");
  // A queued/terminal plan task or a handover already turned into a proposal
  // has no implicit action. Marking it done is the explicit `d` key or button,
  // never the side effect of pressing Enter on a row.
  if (it.kind === "checklist")
    return runPlansAction(it, it.done ? "reopen" : "done");
}

function onPlansAction(e) {
  const btn = e.target.closest("button[data-action]");
  if (!btn) {
    const row = e.target.closest(".plans-row[data-id]");
    if (row) selectPlan(row.dataset.id);
    return;
  }
  const it = findPlanItem(btn.dataset.id);
  if (it) runPlansAction(it, btn.dataset.action, btn);
}

function togglePlansDone() {
  state.plans.showDone = !state.plans.showDone;
  state.plans.pos = 0;
  state.plans.sig = "";
  renderPlans();
}

function onPlansAppClick(e) {
  const btn = e.target.closest("button[data-app]");
  if (!btn) return;
  state.plans.pos = 0;
  state.plans.sig = "";
  state.plans.chipsSig = "";
  state.plans.app = btn.dataset.app || "All";
  renderPlans();
}

PAGES.plans = {
  onShow: loadPlans,
  onTick: async () => {
    if (Date.now() - state.plans.lastLoad < 15000) return;
    await loadPlans();
  },
  keys: {
    j: () => moveSel(1),
    k: () => moveSel(-1),
    Enter: primaryPlanAction,
    o: () => {
      const it = state.plans.visible[state.plans.pos];
      if (it) openDoc(it);
    },
    d: () => {
      const it = state.plans.visible[state.plans.pos];
      if (it) runPlansAction(it, it.done ? "reopen" : "done");
    },
  },
};

$("plans-apps").addEventListener("click", onPlansAppClick);
$("plans-list").addEventListener("click", onPlansAction);
$("plans-pane-actions").addEventListener("click", onPlansAction);
$("plans-show-done").addEventListener("click", togglePlansDone);
$("plans-refresh").addEventListener("click", refreshPlans);
if ($("factory-plan-btn"))
  $("factory-plan-btn").addEventListener("click", runFactoryPlan);
if ($("factory-unreg"))
  $("factory-unreg").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-bootstrap]");
    if (btn) runFactoryBootstrap(btn.dataset.bootstrap || "", btn);
  });
})();
